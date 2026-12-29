from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import secrets
import unicodedata
import zipfile
import time
from datetime import timedelta, datetime, date, timezone
from functools import wraps
from urllib.parse import urlparse, parse_qsl, urlencode

import qrcode
import requests
from PIL import Image
from qrcode.constants import ERROR_CORRECT_H
from authlib.integrations.flask_client import OAuth
from flask import (
    Flask, Response, abort, current_app, flash, jsonify, redirect, has_request_context,
    render_template, request, send_file, session, url_for
)
from flask_wtf.csrf import CSRFProtect, CSRFError, generate_csrf
from sqlalchemy import func, text, DateTime, inspect, or_, and_, select, union_all, literal, case
from werkzeug.middleware.proxy_fix import ProxyFix
from sqlalchemy.orm import aliased

from config import Config
from models import (
    db, User, OAuthAccount, YouTubeChannel, Playlist, Video, PlaylistVideo, Course, CourseVideo, CoursePlaylist, ClassGroup,
    SchoolClass, Student, ClassEnrollment, CourseClass, Participant, QrCode, QrTargetHistory, ScanLog, WatchSession, WatchEvent,
    HubSubscription, HubEvent, ErrorLog, ExperimentRun, ResearchComparisonPair, FunctionalTestRun,
    ResearchSetting, SurveyResult, ConnectedGoogleAccount, HomeroomChange, EditHistory, CourseTransfer, CourseClassTransfer, CourseQrShare, YouTubeSyncJob, utcnow
)
from security import encrypt_json, decrypt_json
from analytics_excel import make_analytics_workbook
from lecturer_usage import lecturer_usage_rows, current_teaching_pair
from research_comparison import (
    RESEARCH_PAIR_KINDS, RESEARCH_PAIR_KIND_NAMES, validate_pair_form,
    normalize_kind, pair_metrics, video_coverage, accepted_webapp_measurement,
)
from services.error_reporting import login_failure_reason, safe_error_diagnostic
from services.google_permissions import (
    has_youtube_read_permission, explicitly_denied_by_user, historical_oauth_denial_clause,
    only_permission_failures,
)
from services.youtube import (sync_my_channel, sync_video_ids, reconcile_user, sync_all_connected_channels,
    build_sync_summary, _friendly_sync_error, start_incremental_sync, incremental_sync_state, step_incremental_sync)
from services.websub import subscribe_channel, verify_callback, parse_notification
from services.one_time_maintenance import cleanup_initial_three_error_logs_once, archive_pre_experiment_error_logs_once

csrf = CSRFProtect()
oauth = OAuth()


# Danh mục nhiệm vụ đối chứng được chuẩn hóa theo đúng thiết kế thực nghiệm:
# chỉ so sánh thủ công - Web App cho nhiệm vụ tạo QR riêng và tạo QR hàng loạt.
RESEARCH_COMPARISON_TASKS = [
    {
        "key": "TAO_QR_RIENG",
        "name": "Tạo và lưu mã QR riêng",
        "manual_task": "Tạo và lưu mã QR cho 01 video theo quy trình thủ công",
    },
    {
        "key": "TAO_QR_HANG_LOAT",
        "name": "Tạo và lưu mã QR hàng loạt",
        "manual_task": "Tạo và lưu mã QR cho một nhóm video/playlist theo quy trình thủ công",
    },
]
RESEARCH_COMPARISON_TASK_MAP = {item["key"]: item for item in RESEARCH_COMPARISON_TASKS}


STUDENT_STATUS_LABELS = {
    "dang_hoc": "Đang học",
    "bao_luu": "Bảo lưu",
    "nghi_hoc": "Nghỉ học",
    "chuyen_truong": "Chuyển trường",
    "chuyen_lop": "Chuyển lớp",
    "khac": "Khác",
}



def youtube_duration_seconds(duration_iso: str | None) -> float:
    """Độ dài video VOD theo contentDetails.duration của YouTube, không phải thời gian SV xem."""
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?", (duration_iso or "").upper())
    if not match or not any(part is not None for part in match.groups()):
        return 0.0
    days, hours, minutes, seconds = [float(part or 0) for part in match.groups()]
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def safe_watch_number(value) -> float:
    """Không chấp nhận NaN/Infinity hoặc số âm từ trình duyệt."""
    try:
        number = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) and number >= 0 else 0.0


def valid_watch_completion(watch, threshold: float) -> bool:
    """Phân biệt đã kết thúc trình phát với đã XEM đủ thời lượng thực tế."""
    duration = safe_watch_number(watch.duration_seconds)
    watched = safe_watch_number(watch.estimated_watch_seconds)
    # Dữ liệu cũ có thể chứa completed=True từ ngưỡng 90% hoặc sự kiện ended.
    # Không tin cờ lưu cũ: quyết định bằng số giây xem thực tế / độ dài video.
    return bool(duration > 0 and watched > 0 and watched >= duration * threshold)


def valid_watch_completion_expr(threshold: float):
    """Đồng nhất thống kê, lọc và danh sách chưa hoàn thành trên PostgreSQL/SQLite."""
    # Cùng quy tắc với valid_watch_completion; không lệ thuộc completed cũ.
    return and_(WatchSession.duration_seconds > 0, WatchSession.estimated_watch_seconds > 0,
                WatchSession.estimated_watch_seconds >= WatchSession.duration_seconds * threshold)


def incomplete_watch_expr(threshold: float):
    """Phiên có thời lượng xem > 00:00 nhưng chưa đạt 95%, kể cả thiếu độ dài video.

    Bộ lọc SQL phải khớp nhãn `watch_status_label` trong bảng và không
    phụ thuộc cờ completed cũ (trước v4.3.14). Giá trị xem >0,5 giây
    mới được làm tròn thành ít nhất 1 giây trong bảng báo cáo.
    """
    seconds = func.coalesce(WatchSession.estimated_watch_seconds, 0)
    duration = func.coalesce(WatchSession.duration_seconds, 0)
    return and_(WatchSession.id.isnot(None), seconds > 0.5,
                or_(duration <= 0, seconds < duration * threshold))


def watch_status_label(watch, threshold: float) -> str:
    """Trạng thái SV dựa vào thời lượng đã ghi nhận, không tin cờ completed cũ.

    00:00 -> Chưa xem; dưới 95% -> Chưa hoàn thành; từ 95% -> Hoàn thành.
    """
    if watch is None or round(safe_watch_number(watch.estimated_watch_seconds)) == 0:
        return "Chưa xem"
    return "Hoàn thành" if valid_watch_completion(watch, threshold) else "Chưa hoàn thành"


def best_watch_completed_expr(student_code, video_id, threshold: float, *, current_only=False):
    """Đã có BẤT KỲ phiên xem hợp lệ >= ngưỡng cho SV và video này.

    Sử dụng dữ liệu thực tế của các phiên cũ thay vì cờ completed cũ;
    cùng một video mở từ QR khác vẫn được công nhận. Không cộng chồng
    các lượt xem lại một đoạn thành thời lượng toàn video.
    """
    previous = aliased(WatchSession)
    return (select(previous.id).where(
        current_teaching_pair(previous) if current_only else literal(True),
        previous.role == "SV", previous.participant_code == student_code,
        previous.video_id == video_id, previous.video_id.isnot(None),
        previous.duration_seconds > 0, previous.estimated_watch_seconds > 0,
        previous.estimated_watch_seconds >= previous.duration_seconds * threshold,
    ).correlate_except(previous).exists())


def best_watch_started_expr(student_code, video_id, *, current_only=False):
    """SV đã thực sự xem >0,5 giây trong ít nhất một phiên của video."""
    previous = aliased(WatchSession)
    return (select(previous.id).where(
        current_teaching_pair(previous) if current_only else literal(True),
        previous.role == "SV", previous.participant_code == student_code,
        previous.video_id == video_id, previous.video_id.isnot(None),
        previous.estimated_watch_seconds > 0.5,
    ).correlate_except(previous).exists())


def best_video_statuses(keys, threshold: float):
    """Trả về trạng thái TỐT NHẤT cho các cặp (mã SV, ID video).

    Truy vấn theo lô để không tạo N+1 câu SQL ở màn báo cáo và CSV.
    Thang trạng thái: Chưa xem < Chưa hoàn thành < Hoàn thành.
    """
    pairs = {(code, vid) for code, vid in keys if code and vid is not None}
    if not pairs:
        return {}
    codes, video_ids = zip(*pairs)
    rows = (db.session.query(
        WatchSession.participant_code, WatchSession.video_id,
        func.max(case((valid_watch_completion_expr(threshold), 1), else_=0)),
        func.max(case((WatchSession.estimated_watch_seconds > 0.5, 1), else_=0)),
    ).filter(
        WatchSession.role == "SV",
        WatchSession.participant_code.in_(set(codes)),
        WatchSession.video_id.in_(set(video_ids)),
    ).group_by(WatchSession.participant_code, WatchSession.video_id).all())
    return {(code, vid): ("Hoàn thành" if complete else
                          "Chưa hoàn thành" if started else "Chưa xem")
            for code, vid, complete, started in rows}


def student_video_summary_query(user, course_id=None, class_code="", qr_id=None, student_code=None,
                                invalid_scope=False):
    """Một dòng/SV–video, tổng hợp lịch sử quét thực đã ghi trong CSDL.

    Với QR video: dùng video_id đã lưu trong ScanLog.
    Với QR playlist: ScanLog.video_id thường NULL. Gắn mỗi lượt quét vào
    NHỮNG video SV thật sự mở trong lần truy cập đó, dựa vào WatchSession
    của cùng SV/lớp/QR trong khoảng từ lượt quét tới lượt quét tiếp theo.
    Một ScanLog chỉ góp tối đa 1 vào mỗi cặp SV–video, bất kể video đó có
    nhiều phiên xem. Nếu chưa phát video, giữ hàng playlist riêng (ID âm).

    Quan trọng: số liệu trên *từng video* là số lần quét đã mở quyền truy cập
    video ấy; khi cùng một lần quét playlist mở nhiều video, số đếm xuất hiện
    ở mỗi video liên quan, nhưng nhật ký quét/toàn hệ thống VẪN chỉ tính
    ScanLog.id một lần. Không cộng các cột video để suy ra tổng quét QR.
    Không suy diễn lượt quét khi chỉ có WatchSession mà thiếu nhật ký ScanLog.
    """
    # Xác định cửa sổ của MỖI lượt quét trước khi lọc khóa học/lớp/QR.
    # Việc này ngăn lượt quét sau (ở một bộ lọc khác) bị bỏ sót, dẫn đến
    # gán các phiên xem sang lượt quét trước. Không giới hạn trong 24 giờ:
    # người học có thể tiếp tục xem playlist đã mở sau hơn một ngày.
    scan_windows = (select(
        ScanLog.id.label("scan_id"), ScanLog.participant_code.label("code"),
        ScanLog.class_code.label("class_code"), ScanLog.course_id.label("course_id"),
        ScanLog.qr_id.label("qr_id"), ScanLog.video_id.label("video_id"),
        ScanLog.scanned_at.label("stamp"), ScanLog.success.label("success"),
        func.lead(ScanLog.scanned_at).over(
            partition_by=(ScanLog.role, ScanLog.participant_code,
                          ScanLog.class_code, ScanLog.qr_id),
            order_by=(ScanLog.scanned_at.asc(), ScanLog.id.asc()),
        ).label("next_stamp"),
    ).where(ScanLog.role == "SV").subquery("scan_windows"))

    viewed = aliased(WatchSession)
    scan_matches = (select(
        scan_windows.c.scan_id, scan_windows.c.code,
        func.coalesce(scan_windows.c.video_id, viewed.video_id,
                      -scan_windows.c.qr_id).label("media_key"),
        scan_windows.c.class_code, scan_windows.c.course_id, scan_windows.c.qr_id,
        scan_windows.c.stamp,
        case((scan_windows.c.success.is_(True), 1), else_=0).label("successful"),
        case((scan_windows.c.success.is_(False), 1), else_=0).label("unsuccessful"),
    ).select_from(scan_windows)
     .join(QrCode, scan_windows.c.qr_id == QrCode.id)
     .outerjoin(viewed, and_(
         scan_windows.c.video_id.is_(None),
         scan_windows.c.success.is_(True),
         viewed.role == "SV",
         viewed.participant_code == scan_windows.c.code,
         viewed.qr_id == scan_windows.c.qr_id,
         or_(viewed.class_code == scan_windows.c.class_code,
             and_(viewed.class_code.is_(None), scan_windows.c.class_code.is_(None))),
         viewed.video_id.isnot(None),
         viewed.started_at >= scan_windows.c.stamp,
         or_(scan_windows.c.next_stamp.is_(None),
             viewed.started_at < scan_windows.c.next_stamp),
     )).distinct().subquery("scan_video_links"))

    # Chỉ gắn 1 lần ScanLog vào mỗi video, kể cả khi xem đi xem lại trong
    # cùng lượt quét. Không tạo bản ghi ScanLog mới và không thay đổi lịch sử.
    scan_facts = (select(
        scan_matches.c.code, scan_matches.c.media_key,
        scan_matches.c.class_code, scan_matches.c.course_id,
        scan_matches.c.qr_id, scan_matches.c.stamp,
        scan_matches.c.successful, scan_matches.c.unsuccessful,
        literal(0.0).label("watch_seconds"),
    ).select_from(scan_matches).join(QrCode, scan_matches.c.qr_id == QrCode.id))
    view_facts = (select(
        WatchSession.participant_code.label("code"),
        func.coalesce(WatchSession.video_id, -WatchSession.qr_id).label("media_key"),
        WatchSession.class_code.label("class_code"), WatchSession.course_id.label("course_id"),
        WatchSession.qr_id.label("qr_id"), WatchSession.started_at.label("stamp"),
        literal(0).label("successful"), literal(0).label("unsuccessful"),
        WatchSession.estimated_watch_seconds.label("watch_seconds"),
    ).select_from(WatchSession).join(QrCode, WatchSession.qr_id == QrCode.id)
     .where(WatchSession.role == "SV"))
    if user.role != "admin":
        scan_facts = scan_facts.where(managed_qr_scope(user.id))
        view_facts = view_facts.where(managed_qr_scope(user.id))
    if class_code:
        scan_facts = scan_facts.where(scan_matches.c.class_code == class_code)
        view_facts = view_facts.where(WatchSession.class_code == class_code)
    if course_id is not None:
        scan_facts = scan_facts.where(scan_matches.c.course_id == course_id)
        view_facts = view_facts.where(WatchSession.course_id == course_id)
    if qr_id is not None:
        scan_facts = scan_facts.where(scan_matches.c.qr_id == qr_id)
        view_facts = view_facts.where(WatchSession.qr_id == qr_id)
    if invalid_scope:
        scan_facts = scan_facts.where(literal(False))
        view_facts = view_facts.where(literal(False))
    if student_code:
        scan_facts = scan_facts.where(scan_matches.c.code == student_code)
        view_facts = view_facts.where(WatchSession.participant_code == student_code)

    facts = union_all(scan_facts, view_facts).subquery("student_media_facts")
    grouped = (select(
        facts.c.code, facts.c.media_key,
        func.max(facts.c.stamp).label("latest_at"),
        func.sum(facts.c.successful).label("successful_count"),
        func.sum(facts.c.unsuccessful).label("unsuccessful_count"),
        func.max(func.coalesce(facts.c.watch_seconds, 0)).label("best_watch_seconds"),
    ).group_by(facts.c.code, facts.c.media_key).subquery("student_media_totals"))
    latest = (select(
        facts.c.code, facts.c.media_key, facts.c.class_code, facts.c.course_id,
        facts.c.qr_id, facts.c.stamp,
        func.row_number().over(
            partition_by=(facts.c.code, facts.c.media_key),
            order_by=(facts.c.stamp.desc(), facts.c.qr_id.desc()),
        ).label("row_num"),
    ).subquery("student_media_latest"))
    return (db.session.query(
        grouped.c.code, grouped.c.media_key, grouped.c.latest_at,
        grouped.c.successful_count, grouped.c.unsuccessful_count,
        grouped.c.best_watch_seconds, latest.c.class_code, Course, QrCode, Video,
    ).join(latest, and_(latest.c.code == grouped.c.code,
                        latest.c.media_key == grouped.c.media_key, latest.c.row_num == 1))
     .outerjoin(Course, Course.id == latest.c.course_id)
     .outerjoin(QrCode, QrCode.id == latest.c.qr_id)
     .outerjoin(Video, Video.id == grouped.c.media_key))



def student_scan_metrics(user, course_id=None, class_code="", qr_id=None, student_code=None,
                         invalid_scope=False):
    """Đếm QR thực từ ScanLog (không cộng các dòng video của playlist).

    Áp dụng quyền truy cập và phạm vi môn/lớp/QR/SV của mục 2. Bộ lọc
    tình trạng xem chỉ thay đổi bảng video, không làm mất lượt quét gốc.
    """
    query = (db.session.query(
        func.count(ScanLog.id),
        func.sum(case((ScanLog.success.is_(True), 1), else_=0)),
        func.sum(case((ScanLog.success.is_(False), 1), else_=0)),
    ).select_from(ScanLog).join(QrCode, ScanLog.qr_id == QrCode.id)
     .filter(ScanLog.role == "SV", current_teaching_pair(ScanLog)))
    if user.role != "admin":
        query = query.filter(managed_qr_scope(user.id))
    if course_id is not None:
        query = query.filter(ScanLog.course_id == course_id)
    if class_code:
        query = query.filter(ScanLog.class_code == class_code)
    if qr_id is not None:
        query = query.filter(ScanLog.qr_id == qr_id)
    if student_code:
        query = query.filter(ScanLog.participant_code == student_code)
    if invalid_scope:
        query = query.filter(literal(False))
    total, success, failure = query.one()
    total, success, failure = int(total or 0), int(success or 0), int(failure or 0)
    return {"total": total, "successful": success, "unsuccessful": failure,
            "rate": round(100 * success / total, 1) if total else None}




def student_qr_breakdown_query(user, course_id=None, class_code="", qr_id=None,
                               student_code=None, invalid_scope=False):
    """Một hàng theo SV/lớp/môn/mã QR; lượt quét lấy từ ScanLog.id gốc.

    Tuyệt đối không JOIN ScanLog với playlist_videos (sẽ nhân số lượt).
    Trả về bảng có thể phân trang và đối chiếu tổng với student_scan_metrics.
    """
    query = (db.session.query(
        ScanLog.participant_code.label("code"), ScanLog.class_code.label("class_code"),
        ScanLog.course_id.label("course_id"), ScanLog.qr_id.label("qr_id"),
        func.count(ScanLog.id).label("total"),
        func.sum(case((ScanLog.success.is_(True), 1), else_=0)).label("successful"),
        func.sum(case((ScanLog.success.is_(False), 1), else_=0)).label("unsuccessful"),
    ).select_from(ScanLog).join(QrCode, QrCode.id == ScanLog.qr_id)
     .filter(ScanLog.role == "SV", current_teaching_pair(ScanLog)))
    if user.role != "admin":
        query = query.filter(managed_qr_scope(user.id))
    if course_id is not None:
        query = query.filter(ScanLog.course_id == course_id)
    if class_code:
        query = query.filter(ScanLog.class_code == class_code)
    if qr_id is not None:
        query = query.filter(ScanLog.qr_id == qr_id)
    if student_code:
        query = query.filter(ScanLog.participant_code == student_code)
    if invalid_scope:
        query = query.filter(literal(False))
    return query.group_by(ScanLog.participant_code, ScanLog.class_code,
                          ScanLog.course_id, ScanLog.qr_id)


def student_qr_ordered_query(query, dialect_name):
    """Sắp xếp QR: lớp -> môn -> tên gọi SV -> tên QR, trước phân trang."""
    grouped = query.subquery("qr_scan_breakdown")
    ordered = (db.session.query(
        grouped.c.code, grouped.c.class_code, grouped.c.course_id, grouped.c.qr_id,
        grouped.c.total, grouped.c.successful, grouped.c.unsuccessful,
        Course, QrCode)
        .outerjoin(Course, Course.id == grouped.c.course_id)
        .outerjoin(QrCode, QrCode.id == grouped.c.qr_id)
        .outerjoin(SchoolClass, SchoolClass.code == grouped.c.class_code)
        .outerjoin(ClassGroup, and_(ClassGroup.code == grouped.c.class_code,
                                     ClassGroup.course_id == grouped.c.course_id))
        .outerjoin(Student, Student.student_code == grouped.c.code))
    return ordered.order_by(
        func.lower(func.coalesce(SchoolClass.name, ClassGroup.name, grouped.c.class_code, "")),
        func.lower(func.coalesce(Course.name, "")),
        student_name_sort_expr(dialect_name),
        func.lower(func.coalesce(Student.full_name, "")),
        grouped.c.code, func.lower(func.coalesce(QrCode.title, "")), grouped.c.qr_id,
    )


def student_video_activity_query(user, threshold: float, course_id=None, class_code="",
                                 qr_id=None, student_code=None, invalid_scope=False):
    """Một hàng theo SV–video, KHÔNG quy lượt quét QR thành lượt xem.

    Phạm vi video là những video đã có WatchSession, QR video đã quét thành
    công, hoặc các video khả dụng nằm trong QR playlist từng được SV quét
    thành công. Mở video chỉ đếm phiên thực sự phát (>0,5 giây); tạo phiên
    chưa phát không tính là đã xem. Không suy ra lượt xem từ một ScanLog.
    """
    watch_facts = (select(
        WatchSession.participant_code.label("code"),
        WatchSession.video_id.label("media_key"),
        WatchSession.class_code.label("class_code"),
        WatchSession.course_id.label("course_id"),
        WatchSession.qr_id.label("qr_id"),
        WatchSession.started_at.label("stamp"),
        case((WatchSession.estimated_watch_seconds > 0.5, 1), else_=0).label("open_count"),
        func.coalesce(WatchSession.estimated_watch_seconds, 0).label("watch_seconds"),
        case((valid_watch_completion_expr(threshold), 1), else_=0).label("completed"),
    ).select_from(WatchSession).join(QrCode, QrCode.id == WatchSession.qr_id)
     .where(WatchSession.role == "SV", WatchSession.video_id.isnot(None)))

    # QR cho một video: ghi nhận học liệu dù SV chưa phát.
    direct = (select(
        ScanLog.participant_code.label("code"), ScanLog.video_id.label("media_key"),
        ScanLog.class_code.label("class_code"), ScanLog.course_id.label("course_id"),
        ScanLog.qr_id.label("qr_id"), ScanLog.scanned_at.label("stamp"),
        literal(0).label("open_count"), literal(0.0).label("watch_seconds"),
        literal(0).label("completed"),
    ).select_from(ScanLog).join(QrCode, QrCode.id == ScanLog.qr_id)
     .where(ScanLog.role == "SV", ScanLog.success.is_(True),
            ScanLog.video_id.isnot(None)))
    # QR playlist: nội dung đủ điều kiện truy cập (video hiện còn trong playlist).
    # Nhiều video từ MỘT QR xuất hiện trong bảng VIDEO nhưng không cộng thành lượt QR.
    playlists = (select(
        ScanLog.participant_code.label("code"), PlaylistVideo.video_id.label("media_key"),
        ScanLog.class_code.label("class_code"), ScanLog.course_id.label("course_id"),
        ScanLog.qr_id.label("qr_id"), ScanLog.scanned_at.label("stamp"),
        literal(0).label("open_count"), literal(0.0).label("watch_seconds"),
        literal(0).label("completed"),
    ).select_from(ScanLog).join(QrCode, QrCode.id == ScanLog.qr_id)
     .join(PlaylistVideo, PlaylistVideo.playlist_id == QrCode.playlist_id)
     .join(Video, Video.id == PlaylistVideo.video_id)
     .where(ScanLog.role == "SV", ScanLog.success.is_(True),
            ScanLog.video_id.is_(None), QrCode.playlist_id.isnot(None),
            Video.is_available.is_(True), Video.embeddable.isnot(False),
            or_(Video.privacy_status.is_(None), Video.privacy_status != "private")))
    watch_facts = watch_facts.where(current_teaching_pair(WatchSession))
    direct = direct.where(current_teaching_pair(ScanLog))
    playlists = playlists.where(current_teaching_pair(ScanLog))
    if user.role != "admin":
        ownership = managed_qr_scope(user.id)
        watch_facts = watch_facts.where(ownership)
        direct = direct.where(ownership)
        playlists = playlists.where(ownership)
    for name, value in (("course", course_id), ("class", class_code),
                        ("qr", qr_id), ("student", student_code)):
        if value is None or value == "":
            continue
        col = {"course": "course_id", "class": "class_code",
               "qr": "qr_id", "student": "participant_code"}[name]
        watch_facts = watch_facts.where(getattr(WatchSession, col) == value)
        direct = direct.where(getattr(ScanLog, col) == value)
        playlists = playlists.where(getattr(ScanLog, col) == value)
    if invalid_scope:
        watch_facts = watch_facts.where(literal(False))
        direct = direct.where(literal(False))
        playlists = playlists.where(literal(False))
    facts = union_all(watch_facts, direct, playlists).subquery("video_activity_facts")
    grouped = (select(
        facts.c.code, facts.c.media_key,
        func.max(facts.c.stamp).label("latest_at"),
        func.sum(facts.c.open_count).label("open_count"),
        func.max(func.coalesce(facts.c.watch_seconds, 0)).label("best_watch_seconds"),
        func.max(case((facts.c.watch_seconds > 0.5, 1), else_=0)).label("started"),
        func.max(facts.c.completed).label("completed"),
    ).group_by(facts.c.code, facts.c.media_key).subquery("student_video_activity"))
    newest = (select(
        facts.c.code, facts.c.media_key, facts.c.class_code,
        facts.c.course_id, facts.c.qr_id,
        func.row_number().over(
            partition_by=(facts.c.code, facts.c.media_key),
            order_by=(facts.c.stamp.desc(), facts.c.qr_id.desc()),
        ).label("rn"),
    ).subquery("student_video_latest"))
    # Số phiên phát, thời lượng và trạng thái là thành tích của SV đối với
    # CHÍNH video trên toàn hệ thống, kể cả khi cùng video mở từ QR khác.
    # Bộ lọc QR xác định các video trong phạm vi; không làm giảm thành tích cũ.
    previous_open = aliased(WatchSession)
    global_open_count = (select(func.count(previous_open.id)).where(
        current_teaching_pair(previous_open), previous_open.role == "SV", previous_open.participant_code == grouped.c.code,
        previous_open.video_id == grouped.c.media_key,
        previous_open.estimated_watch_seconds > 0.5,
    ).correlate_except(previous_open).scalar_subquery())
    previous_best = aliased(WatchSession)
    global_best_seconds = (select(func.max(previous_best.estimated_watch_seconds)).where(
        current_teaching_pair(previous_best), previous_best.role == "SV", previous_best.participant_code == grouped.c.code,
        previous_best.video_id == grouped.c.media_key,
    ).correlate_except(previous_best).scalar_subquery())
    return (db.session.query(
        grouped.c.code, grouped.c.media_key, grouped.c.latest_at,
        global_open_count.label("open_count"),
        func.coalesce(global_best_seconds, grouped.c.best_watch_seconds).label("best_watch_seconds"),
        case((best_watch_started_expr(grouped.c.code, grouped.c.media_key, current_only=True), 1),
             else_=grouped.c.started).label("started"),
        case((best_watch_completed_expr(grouped.c.code, grouped.c.media_key, threshold, current_only=True), 1),
             else_=grouped.c.completed).label("completed"),
        newest.c.class_code, Course, QrCode, Video,
    ).join(newest, and_(newest.c.code == grouped.c.code,
                        newest.c.media_key == grouped.c.media_key, newest.c.rn == 1))
     .outerjoin(Course, Course.id == newest.c.course_id)
     .outerjoin(QrCode, QrCode.id == newest.c.qr_id)
     .outerjoin(Video, Video.id == grouped.c.media_key))


def student_video_activity_metrics(query):
    """Trên TOÀN bộ phạm vi đã lọc (trước lọc tình trạng/phân trang)."""
    desc = query.column_descriptions
    totals = (query.with_entities(
        desc[0]["expr"].label("code"), desc[1]["expr"].label("video_id"),
        desc[5]["expr"].label("started"), desc[6]["expr"].label("completed"),
    )).subquery("video_metrics_scope")
    count, viewed, completed = db.session.query(
        func.count(), func.sum(totals.c.started), func.sum(totals.c.completed)
    ).select_from(totals).one()
    count, viewed, completed = int(count or 0), int(viewed or 0), int(completed or 0)
    return {"total": count, "viewed": viewed, "completed": completed,
            "rate": round(100.0 * completed / count, 1) if count else None}

def vietnamese_student_sort_key(full_name):
    """Sắp xếp SV theo tên gọi (từ cuối), rồi phần họ và tên đệm."""
    parts = (full_name or "").strip().split()
    return ((parts[-1].casefold() if parts else ""),
            (" ".join(parts[:-1]).casefold() if parts else ""))


def student_name_sort_expr(dialect_name):
    """Tên gọi SV cho ORDER BY trong PostgreSQL Production.

    SQLite (chủ yếu dùng kiểm thử) không có regexp_replace nên dùng họ tên.
    """
    normalized = func.trim(func.coalesce(Student.full_name, ""))
    if dialect_name == "postgresql":
        return func.lower(func.regexp_replace(normalized, r"^.*[[:space:]]", ""))
    return func.lower(normalized)

def student_video_ordered_query(query, dialect_name, class_index=6):
    """Xếp một lượt trên SQL trước phân trang: lớp, môn, tên gọi SV."""
    cols = query.column_descriptions
    student_code, media_id, class_code = (cols[0]["expr"], cols[1]["expr"], cols[class_index]["expr"])
    query = (query
        .outerjoin(SchoolClass, SchoolClass.code == class_code)
        .outerjoin(ClassGroup, and_(ClassGroup.code == class_code,
                                   ClassGroup.course_id == Course.id))
        .outerjoin(Student, Student.student_code == student_code))
    return query.order_by(
        func.lower(func.coalesce(SchoolClass.name, ClassGroup.name, class_code, "")).asc(),
        func.lower(func.coalesce(Course.name, "")).asc(),
        student_name_sort_expr(dialect_name).asc(),
        func.lower(func.coalesce(Student.full_name, "")).asc(),
        student_code.asc(), media_id.asc(),
    )


def apply_watch_event(ws, event_type, state, position, duration, now, heartbeat, threshold):
    """Tính thời gian xem dựa trên khoảng thời gian thực và tiến độ phát liên tục.

    Sự kiện ended KHÔNG tự đồng nghĩa với hoàn thành (SV có thể tua thẳng đến cuối).
    """
    elapsed = max(0.0, (now - ws.last_event_at).total_seconds()) if ws.last_event_at else 0.0
    position_delta = position - (ws.last_position or 0.0)
    counted = 0.0
    if ws.last_state == "playing" and elapsed <= max(15, heartbeat * 3):
        if -1.0 <= position_delta <= elapsed + 3.0:
            counted = max(0.0, min(elapsed, position_delta))
            ws.estimated_watch_seconds = safe_watch_number(ws.estimated_watch_seconds) + counted

    ws.max_position = max(safe_watch_number(ws.max_position), position)
    ws.duration_seconds = max(safe_watch_number(ws.duration_seconds), duration)
    ws.last_event_at = now
    ws.last_position = position
    ws.last_state = state
    ws.completion_percent = (min(100.0, 100.0 * ws.estimated_watch_seconds / ws.duration_seconds)
                             if ws.duration_seconds > 0 else 0.0)
    ws.completed = bool(ws.duration_seconds > 0 and ws.estimated_watch_seconds >= ws.duration_seconds * threshold)
    if event_type == "ended" or state == "ended":
        ws.ended_at = now
    return counted

def normalize_student_code(value) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", "", str(value or "").strip()).upper()[:64]


def student_code_tail(code) -> str:
    """Dùng đúng ba chữ số cuối khi trình bày, không dùng làm khóa định danh."""
    match = re.search(r"(\d{3})$", str(code or ""))
    return match.group(1) if match else "—"


def enrollment_active_on(enrollment: ClassEnrollment, on_date: date) -> bool:
    return bool(enrollment.started_on <= on_date and (enrollment.ended_on is None or enrollment.ended_on > on_date))


def class_size_at(school_class: SchoolClass, on_date: date | None = None) -> int:
    on_date = on_date or utcnow().date()
    return len({e.student_id for e in school_class.enrollments if enrollment_active_on(e, on_date)})


def student_current_status_in_class(student: Student, school_class: SchoolClass, on_date: date | None = None):
    on_date = on_date or utcnow().date()
    rows = sorted((e for e in student.enrollments if e.school_class_id == school_class.id), key=lambda e: (e.started_on, e.id), reverse=True)
    for e in rows:
        if enrollment_active_on(e, on_date):
            return "dang_hoc", e
    if rows:
        return (rows[0].end_status or "khac"), rows[0]
    return "khac", None


def audit_edit(user, kind, entity_id, field, before, after):
    previous, updated = str(before or ""), str(after or "")
    if previous != updated:
        db.session.add(EditHistory(entity_kind=kind, entity_id=entity_id, field=field,
                                   old_value=previous[:500], new_value=updated[:500],
                                   changed_by=user.id))


def shared_class_by_name(name):
    return SchoolClass.query.filter(
        func.lower(func.trim(SchoolClass.name)) == name.strip().lower(),
        SchoolClass.active.is_(True)).first()


def create_or_find_school_class(name, user, declared_size=None):
    name = re.sub(r"\s+", " ", (name or "").strip())
    if not name or len(name) > 255:
        raise ValueError("Tên lớp không hợp lệ.")
    if db.engine.dialect.name == "postgresql":
        db.session.execute(text("SELECT pg_advisory_xact_lock(48191271)"))
    existing = shared_class_by_name(name)
    if existing:
        return existing, False
    obj = SchoolClass(code=f"TMP-{secrets.token_hex(8)}", name=name,
                      declared_size=declared_size)
    db.session.add(obj)
    db.session.flush()
    assign_auto_school_class_code(obj)
    return obj, True


def class_management_url(user, school_class):
    anchor = f"#lop-{school_class.id}"
    if school_class.homeroom_teacher_id == user.id:
        return url_for("my_classes_page") + anchor
    if db.session.query(CourseClass).join(Course, Course.id == CourseClass.course_id).filter(
        CourseClass.school_class_id == school_class.id, CourseClass.active.is_(True),
        Course.active.is_(True),
        or_(CourseClass.assigned_lecturer_id == user.id,
            and_(CourseClass.assigned_lecturer_id.is_(None), Course.owner_id == user.id))).first():
        return url_for("teaching_classes_page") + anchor
    return url_for("classes_page") if user.role == "admin" else url_for("teaching_classes_page") + anchor


def class_assignments(class_id=None):
    q = (db.session.query(CourseClass.school_class_id, Course.name, User.name, User.email)
         .join(Course, Course.id == CourseClass.course_id)
         .outerjoin(User, User.id == func.coalesce(CourseClass.assigned_lecturer_id, Course.owner_id))
         .filter(Course.active.is_(True), CourseClass.active.is_(True)))
    if class_id is not None:
        q = q.filter(CourseClass.school_class_id == class_id)
    return q.order_by(Course.name)


def purge_class(cls, actor):
    """Called only after locking and validating the class. Never commit partial cleanup."""
    cid, code = cls.id, cls.code
    if not code or not code.strip():
        raise ValueError("Mã lớp trống. Không thể xác định dữ liệu để xóa.")
    students = Student.query.join(ClassEnrollment).filter(ClassEnrollment.school_class_id == cid).distinct().all()
    links = CourseClass.query.filter_by(school_class_id=cid).all()
    link_ids = [x.id for x in links]
    def remove(query):
        query.delete(synchronize_session=False)

    # Legacy migration runs again at startup. Only remove matching legacy records.
    aliases = {cls.name.strip().casefold()}
    for edit in EditHistory.query.filter_by(entity_kind="school_class", entity_id=cid, field="name"):
        if edit.old_value:
            aliases.add(edit.old_value.strip().casefold())
    other_names = {n.strip().casefold() for n, in db.session.query(SchoolClass.name).filter(SchoolClass.id != cid)}
    for old in ClassGroup.query.filter(ClassGroup.course_id.in_([x.course_id for x in links])):
        key = old.name.strip().casefold()
        if key in aliases and key not in other_names:
            db.session.delete(old)
    db.session.flush()
    remove(WatchEvent.query.filter(WatchEvent.watch_session_id.in_(
        select(WatchSession.id).where(WatchSession.class_code == code))))
    for model, column in ((WatchSession, WatchSession.class_code), (ScanLog, ScanLog.class_code),
                          (Participant, Participant.class_code), (ErrorLog, ErrorLog.actor_class_code),
                          (FunctionalTestRun, FunctionalTestRun.participant_class_code)):
        remove(model.query.filter(column == code))
    remove(CourseClassTransfer.query.filter(CourseClassTransfer.course_class_id.in_(link_ids)))
    remove(EditHistory.query.filter(or_(
        and_(EditHistory.entity_kind == "course_class", EditHistory.entity_id.in_(link_ids)),
        and_(EditHistory.entity_kind == "school_class", EditHistory.entity_id == cid),
        and_(EditHistory.entity_kind == "student", EditHistory.field == "roster_removed",
             EditHistory.old_value == code))))
    remove(HomeroomChange.query.filter_by(school_class_id=cid))
    remove(CourseClass.query.filter_by(school_class_id=cid))
    remove(ClassEnrollment.query.filter_by(school_class_id=cid))
    # Batch checks keep the transaction short even for a large roster.
    candidates = {st.student_code: st.id for st in students}
    if candidates:
        protected = {sid for sid, in db.session.query(ClassEnrollment.student_id)
                     .filter(ClassEnrollment.student_id.in_(list(candidates.values())))}
        for column in (Participant.participant_code, ScanLog.participant_code,
                       WatchSession.participant_code, FunctionalTestRun.participant_code,
                       ErrorLog.actor_student_code, SurveyResult.respondent_code):
            protected.update(candidates[value] for value, in db.session.query(column)
                             .filter(column.in_(list(candidates))).distinct())
        orphan_ids = set(candidates.values()) - protected
        if orphan_ids:
            remove(EditHistory.query.filter(EditHistory.entity_kind == "student",
                                            EditHistory.entity_id.in_(orphan_ids)))
            remove(Student.query.filter(Student.id.in_(orphan_ids)))
    remove(SchoolClass.query.filter_by(id=cid))
    # Keep only an administrative action record with no class name or roster.
    audit_edit(actor, "class_purge", cid, "permanent", "1", "0")


def change_class_state(actor, cid, form):
    if actor.role != "admin":
        abort(403)
    mode = form.get("mode")
    if mode not in ("archive", "purge", "restore"):
        abort(400)
    if db.engine.dialect.name == "postgresql":
        db.session.execute(text("SELECT pg_advisory_xact_lock(48191271)"))
        db.session.execute(text("LOCK TABLE school_classes, courses, course_classes, class_groups, "
                                "class_enrollments IN SHARE ROW EXCLUSIVE MODE"))
        if mode == "purge":
            db.session.execute(text("LOCK TABLE homeroom_changes, course_class_transfers, students, "
                                    "participants, scan_logs, watch_sessions, watch_events, error_logs, "
                                    "functional_test_runs, edit_history, survey_results IN SHARE ROW EXCLUSIVE MODE"))
    cls = SchoolClass.query.filter_by(id=cid).with_for_update().first()
    if not cls or cls.code != form.get("code") or cls.name != form.get("name"):
        raise ValueError("Thông tin lớp đã thay đổi. Vui lòng tải lại danh sách.")
    if cls.active == (mode == "restore"):
        raise ValueError("Trạng thái lớp đã thay đổi. Vui lòng kiểm tra lại.")
    if class_assignments(cid).first():
        raise ValueError("Lớp còn môn học đang sử dụng. Hãy kiểm tra lại phân công.")
    today = utcnow().date()
    if mode == "restore":
        if any(name.strip().casefold() == cls.name.strip().casefold() for name, in
               db.session.query(SchoolClass.name).filter(SchoolClass.active.is_(True))):
            raise ValueError("Đã có lớp đang hoạt động trùng tên. Hãy xử lý tên trùng trước khi khôi phục.")
        for row in cls.enrollments:
            if row.ended_on and row.ended_on <= today:
                continue
            for other in row.student.enrollments:
                if other.school_class_id == cid or not other.school_class.active:
                    continue
                start = max(today, row.started_on, other.started_on)
                if (not row.ended_on or row.ended_on > start) and (not other.ended_on or other.ended_on > start):
                    raise ValueError(f"Chưa khôi phục được. SV {row.student.student_code} có lịch học trùng tại lớp {other.school_class.name}.")
        cls.active = True
        audit_edit(actor, "school_class", cid, "restore", "0", "1")
        return "Đã khôi phục lớp, giữ nguyên lịch sử và không gán lại môn đã gỡ."
    if mode == "purge":
        if form.get("confirm_code", "").strip() != cls.code:
            raise ValueError("Mã xác nhận không đúng. Dữ liệu vẫn được giữ nguyên.")
        purge_class(cls, actor)
        return "Đã xóa vĩnh viễn lớp và dữ liệu riêng của lớp."
    size = class_size_at(cls, today)
    for link in cls.course_links:
        link.active = False
    cls.active = False
    audit_edit(actor, "school_class", cid, "archive", "active", str(size))
    return "Đã ẩn lớp và giữ lại hồ sơ, lịch sử thống kê. Có thể khôi phục trong mục Lớp đã xóa."


def can_correct_teaching_roster(user, school_class):
    """Unassigned roster may be corrected by its sole current lecturer."""
    if not school_class.active:
        return False
    if school_class.homeroom_teacher_id is not None:
        return school_class.homeroom_teacher_id == user.id
    links = CourseClass.query.join(Course).filter(
        CourseClass.school_class_id == school_class.id,
        CourseClass.active.is_(True), Course.active.is_(True)).all()
    teachers = {link.assigned_lecturer_id or link.course.owner_id for link in links}
    return teachers == {user.id}


def can_seed_school_class(user, school_class):
    """GV dạy lớp có thể nhập danh sách BAN ĐẦU, nếu lớp chưa có bất cứ SV nào."""
    if can_correct_teaching_roster(user, school_class):
        return True
    # GV bộ môn (kể cả tài khoản quản trị đang giảng dạy) chỉ được nhập danh sách ban đầu.
    return (ClassEnrollment.query.filter_by(school_class_id=school_class.id).first() is None and
            db.session.query(CourseClass).join(Course, Course.id == CourseClass.course_id)
            .filter(CourseClass.school_class_id == school_class.id, CourseClass.active.is_(True),
                    Course.active.is_(True),
                    or_(CourseClass.assigned_lecturer_id == user.id,
                        and_(CourseClass.assigned_lecturer_id.is_(None), Course.owner_id == user.id))).first() is not None)


def can_manage_school_class(user: User, school_class: SchoolClass) -> bool:
    return bool(user and school_class.active and (user.role == "admin" or school_class.homeroom_teacher_id == user.id))


def active_enrollments_for_student(student: Student, on_date: date | None = None):
    on_date = on_date or utcnow().date()
    return [e for e in student.enrollments if e.school_class.active and enrollment_active_on(e, on_date)]


def resolve_student_class_for_qr(student_code: str, qr: QrCode, on_date: date | None = None):
    """Xác định lớp của SV theo mã Nhà trường và thời điểm quét.

    Nếu QR thuộc môn học/ mô đun, SV phải đang thuộc một lớp được gán cho môn học/ mô đun đó.
    """
    on_date = on_date or utcnow().date()
    code = normalize_student_code(student_code)
    student = Student.query.filter_by(student_code=code).first()
    if not student:
        return None, None, "Mã sinh viên chưa có trong danh sách lớp của hệ thống. Vui lòng kiểm tra lại mã hoặc liên hệ giảng viên chủ nhiệm."
    enrollments = active_enrollments_for_student(student, on_date)
    if qr.course_id:
        allowed_ids = {link.school_class_id for link in CourseClass.query.filter_by(course_id=qr.course_id, active=True).all()}
        if not allowed_ids:
            return student, None, "Môn học/ mô đun này chưa được giảng viên gán lớp áp dụng. Vui lòng liên hệ giảng viên phụ trách."
        enrollments = [e for e in enrollments if e.school_class_id in allowed_ids]
    if not enrollments:
        return student, None, "Mã sinh viên không thuộc lớp đang áp dụng cho môn học/ mô đun tại thời điểm hiện tại. Vui lòng liên hệ giảng viên phụ trách."
    if len(enrollments) > 1:
        return student, None, "Hệ thống phát hiện mã sinh viên đang đồng thời thuộc nhiều lớp phù hợp. Vui lòng liên hệ giảng viên chủ nhiệm để kiểm tra dữ liệu lớp."
    return student, enrollments[0].school_class, None



def eligible_classes_for_qr(qr: QrCode):
    """Chỉ cho người quét chọn lớp đang áp dụng cho môn học/mô đun của QR."""
    query = SchoolClass.query.filter(SchoolClass.active.is_(True))
    if qr.course_id:
        query = query.join(CourseClass, CourseClass.school_class_id == SchoolClass.id).filter(
            CourseClass.course_id == qr.course_id,
            CourseClass.active.is_(True),
        )
    return query.distinct().order_by(SchoolClass.name, SchoolClass.id).all()


def current_students_in_class(school_class: SchoolClass, on_date: date | None = None):
    """Danh sách SV đang học, không lấy SV đã bảo lưu/nghỉ/chuyển lớp."""
    on_date = on_date or utcnow().date()
    rows = (Student.query.join(ClassEnrollment, ClassEnrollment.student_id == Student.id)
            .filter(ClassEnrollment.school_class_id == school_class.id,
                    ClassEnrollment.started_on <= on_date,
                    or_(ClassEnrollment.ended_on.is_(None), ClassEnrollment.ended_on > on_date))
            .distinct().all())
    return sorted(rows, key=lambda item: ((item.full_name or "").casefold(), item.student_code))


def analytics_students_for_filters(user: User, course_id: int | None = None,
                                   class_code: str = ""):
    """Danh sách SV đang học theo giao môn/lớp, áp dụng quyền GV ở SQL.

    - Có môn: chỉ lấy SV thuộc các lớp đang được gán môn đó.
    - Có lớp: chỉ lấy SV đang học lớp đó.
    - Có cả hai: bắt buộc lớp đang được gán đúng môn đã chọn.
    Không suy ra SV học một môn chỉ từ lịch sử xem; dùng danh sách lớp
    hiện hành và quan hệ CourseClass đang hoạt động.
    """
    today = utcnow().date()
    query = (Student.query
        .join(ClassEnrollment, ClassEnrollment.student_id == Student.id)
        .join(SchoolClass, SchoolClass.id == ClassEnrollment.school_class_id)
        .filter(SchoolClass.active.is_(True),
                ClassEnrollment.started_on <= today,
                or_(ClassEnrollment.ended_on.is_(None), ClassEnrollment.ended_on > today)))
    if class_code:
        query = query.filter(SchoolClass.code == class_code)
    if course_id is not None or user.role != "admin":
        query = (query.join(CourseClass, CourseClass.school_class_id == SchoolClass.id)
            .join(Course, Course.id == CourseClass.course_id)
            .filter(CourseClass.active.is_(True), Course.active.is_(True)))
        if course_id is not None:
            query = query.filter(Course.id == course_id)
        if user.role != "admin":
            query = query.filter(or_(CourseClass.assigned_lecturer_id == user.id,
                and_(CourseClass.assigned_lecturer_id.is_(None), Course.owner_id == user.id)))
    return query.distinct().order_by(Student.full_name, Student.student_code)


def validate_student_selection_for_qr(qr: QrCode, school_class_id: int, student_id: int, class_name: str):
    """Đối chiếu lựa chọn với lớp, liên kết môn học và sĩ số tại thời điểm hiện tại."""
    school_class = db.session.get(SchoolClass, school_class_id)
    if not school_class or school_class.id not in {c.id for c in eligible_classes_for_qr(qr)}:
        return None, None, "Lớp không thuộc môn học/mô đun của mã QR này. Vui lòng chọn lại lớp."
    normalized = re.sub(r"\s+", " ", (class_name or "").strip()).casefold()
    if normalized != re.sub(r"\s+", " ", school_class.name.strip()).casefold():
        return None, None, "Tên lớp chưa khớp với lớp đã chọn. Vui lòng chọn lớp từ danh sách gợi ý."
    student = db.session.get(Student, student_id)
    if not student or student.id not in {row.id for row in current_students_in_class(school_class)}:
        return None, None, "Sinh viên không còn trong danh sách đang học của lớp đã chọn. Vui lòng kiểm tra lại."
    return student, school_class, None


def role_label(role: str) -> str:
    return "Quản trị viên" if role == "admin" else "Giảng viên"



def migrate_legacy_classes():
    """Chuyển dữ liệu lớp cũ theo môn học/ mô đun sang danh mục lớp dùng chung, không xóa dữ liệu cũ."""
    try:
        for old in ClassGroup.query.order_by(ClassGroup.id).all():
            name = (old.name or "").strip()
            if not name:
                continue
            school_class = SchoolClass.query.filter(func.lower(SchoolClass.name) == name.lower()).first()
            if not school_class:
                code = (old.code or f"L{old.id:06d}").strip()
                if SchoolClass.query.filter_by(code=code).first():
                    code = f"LOP{old.id:06d}"
                school_class = SchoolClass(code=code, name=name, active=bool(getattr(old, "active", True)))
                db.session.add(school_class)
                db.session.flush()
            if not school_class.active:
                continue
            link = CourseClass.query.filter_by(course_id=old.course_id, school_class_id=school_class.id).first()
            if not link:
                db.session.add(CourseClass(course_id=old.course_id, school_class_id=school_class.id, active=bool(getattr(old, "active", True))))
        db.session.commit()
    except Exception:
        db.session.rollback()


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    db.init_app(app)
    csrf.init_app(app)
    oauth.init_app(app)

    if app.config["GOOGLE_CLIENT_ID"] and app.config["GOOGLE_CLIENT_SECRET"]:
        oauth.register(
            name="google",
            client_id=app.config["GOOGLE_CLIENT_ID"],
            client_secret=app.config["GOOGLE_CLIENT_SECRET"],
            server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
            client_kwargs={"scope": app.config["GOOGLE_SCOPES"]},
        )

    if app.config["GOOGLE_CLIENT_ID"] and app.config["GOOGLE_CLIENT_SECRET"]:
        oauth.register(
            name="google_additional", client_id=app.config["GOOGLE_CLIENT_ID"],
            client_secret=app.config["GOOGLE_CLIENT_SECRET"],
            server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
            client_kwargs={"scope": app.config["GOOGLE_SCOPES"]},
        )

    register_routes(app)

    with app.app_context():
        if app.config["AUTO_CREATE_DB"]:
            # v4.3.33: HOTFIX — trở về trình tự khởi tạo đã dùng ổn định
            # trước v4.3.32. Không phụ thuộc services/startup.py hoặc khóa
            # PostgreSQL ở thời điểm Gunicorn khởi động.
            # Thao tác dọn lỗi v4.3.28 tự bảo vệ bằng dấu mốc đã lưu trong DB.
            step = "create_all"
            try:
                print("[SLC STARTUP] create_all", flush=True)
                db.create_all()
                step = "ensure_schema_upgrades"
                print("[SLC STARTUP] ensure_schema_upgrades", flush=True)
                ensure_schema_upgrades()
                step = "ensure_research_comparison_schema"
                ensure_research_comparison_schema()
                step = "migrate_legacy_classes"
                print("[SLC STARTUP] migrate_legacy_classes", flush=True)
                migrate_legacy_classes()
                # Sao lưu toàn bộ lỗi cũ TRƯỚC bước cleanup v4.3.28.
                if (os.getenv("RENDER_SERVICE_ID") == "srv-db8a0pgm7kps73dks7jg"
                        or app.config.get("BASE_URL", "").rstrip("/") == "https://slc-qr-learning-hub.onrender.com"):
                    step = "archive_pre_experiment_error_logs_once"
                    archived = archive_pre_experiment_error_logs_once(db.engine)
                    print(f"[SLC STARTUP] legacy error archive: status={archived['status']}, count={archived.get('archived', 0)}", flush=True)
                step = "cleanup_initial_three_error_logs_once"
                print("[SLC STARTUP] one-time cleanup marker check", flush=True)
                cleanup_initial_three_error_logs_once(db.engine)
            except Exception as exc:
                # Không in kết nối DB, token hoặc dữ liệu giảng viên vào log.
                print(f"[SLC STARTUP] FAILED step={step} type={type(exc).__name__}", flush=True)
                raise
            print("[SLC STARTUP] database ready", flush=True)

    return app



def ensure_schema_upgrades():
    """Nâng cấp nhẹ schema khi deploy mà không xóa PostgreSQL hiện có.

    db.create_all() không tự thêm cột vào bảng đã tồn tại. v2.6 tiếp tục giữ nguyên
    dữ liệu cũ, bổ sung khoa/bộ môn (nếu thiếu) và trạng thái hoạt động cho lớp để
    có thể "xóa" lớp khỏi giao diện mà không làm mất dữ liệu lịch sử.
    """
    inspector = inspect(db.engine)
    tables = set(inspector.get_table_names())
    with db.engine.begin() as conn:
        if "users" in tables:
            user_columns = {c["name"] for c in inspector.get_columns("users")}
            if "lecturer_code" not in user_columns:
                conn.execute(text("ALTER TABLE users ADD COLUMN lecturer_code VARCHAR(32)"))
                try:
                    conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_lecturer_code ON users (lecturer_code)"))
                except Exception:
                    pass
            if "professional_group" not in user_columns:
                conn.execute(text("ALTER TABLE users ADD COLUMN professional_group VARCHAR(16)"))
            if "faculty_name" not in user_columns:
                conn.execute(text("ALTER TABLE users ADD COLUMN faculty_name VARCHAR(255)"))
            if "department_name" not in user_columns:
                conn.execute(text("ALTER TABLE users ADD COLUMN department_name VARCHAR(255)"))
            if "profile_completed" not in user_columns:
                conn.execute(text("ALTER TABLE users ADD COLUMN profile_completed BOOLEAN NOT NULL DEFAULT FALSE"))
        if "youtube_channels" in tables:
            channel_columns = {c["name"] for c in inspector.get_columns("youtube_channels")}
            if "connected_account_id" not in channel_columns:
                conn.execute(text("ALTER TABLE youtube_channels ADD COLUMN connected_account_id INTEGER"))
        if "school_classes" in tables:
            class_columns = {c["name"] for c in inspector.get_columns("school_classes")}
            if "declared_size" not in class_columns:
                conn.execute(text("ALTER TABLE school_classes ADD COLUMN declared_size INTEGER"))
        if "course_classes" in tables:
            class_columns = {c["name"] for c in inspector.get_columns("course_classes")}
            if "assigned_lecturer_id" not in class_columns:
                conn.execute(text("ALTER TABLE course_classes ADD COLUMN assigned_lecturer_id INTEGER REFERENCES users(id) ON DELETE SET NULL"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_course_classes_assigned_lecturer_id ON course_classes (assigned_lecturer_id)"))
        if "courses" in tables:
            columns = {c["name"] for c in inspector.get_columns("courses")}
            if "faculty_name" not in columns:
                conn.execute(text("ALTER TABLE courses ADD COLUMN faculty_name VARCHAR(255)"))
            if "department_name" not in columns:
                conn.execute(text("ALTER TABLE courses ADD COLUMN department_name VARCHAR(255)"))
            conn.execute(text("""
                UPDATE courses
                SET faculty_name = unit_name
                WHERE (faculty_name IS NULL OR faculty_name = '')
                  AND unit_name IS NOT NULL AND unit_name <> ''
            """))
        if "videos" in tables:
            video_columns = {c["name"] for c in inspector.get_columns("videos")}
            if "uploader_channel_id" not in video_columns:
                # Không tự suy đoán rằng video cũ thuộc kênh đang gắn với bản ghi.
                # Lần đồng bộ tiếp theo sẽ kiểm chứng bằng YouTube API.
                conn.execute(text("ALTER TABLE videos ADD COLUMN uploader_channel_id VARCHAR(64)"))
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_videos_uploader_channel_id ON videos (uploader_channel_id)"))
        if "playlists" in tables:
            playlist_columns = {c["name"] for c in inspector.get_columns("playlists")}
            if "is_available" not in playlist_columns:
                conn.execute(text("ALTER TABLE playlists ADD COLUMN is_available BOOLEAN NOT NULL DEFAULT TRUE"))
        if "qr_codes" in tables:
            qr_columns = {c["name"] for c in inspector.get_columns("qr_codes")}
            if "target_type" not in qr_columns:
                conn.execute(text("ALTER TABLE qr_codes ADD COLUMN target_type VARCHAR(16) NOT NULL DEFAULT 'video'"))
            if "playlist_id" not in qr_columns:
                conn.execute(text("ALTER TABLE qr_codes ADD COLUMN playlist_id INTEGER"))
            conn.execute(text("UPDATE qr_codes SET target_type = 'video' WHERE target_type IS NULL OR target_type = ''"))
        if "course_playlists" in tables:
            cp_columns = {c["name"] for c in inspector.get_columns("course_playlists")}
            if "active" not in cp_columns:
                conn.execute(text("ALTER TABLE course_playlists ADD COLUMN active BOOLEAN NOT NULL DEFAULT TRUE"))
        if "course_videos" in tables:
            cv_columns = {c["name"] for c in inspector.get_columns("course_videos")}
            if "manual_added" not in cv_columns:
                # Dữ liệu cũ được coi là gán thủ công để không vô tình bị loại bỏ khi nâng cấp.
                conn.execute(text("ALTER TABLE course_videos ADD COLUMN manual_added BOOLEAN NOT NULL DEFAULT TRUE"))
        if "class_groups" in tables:
            class_columns = {c["name"] for c in inspector.get_columns("class_groups")}
            if "active" not in class_columns:
                conn.execute(text("ALTER TABLE class_groups ADD COLUMN active BOOLEAN NOT NULL DEFAULT TRUE"))
        if "error_logs" in tables:
            error_columns = {c["name"] for c in inspector.get_columns("error_logs")}
            if "action" not in error_columns:
                conn.execute(text("ALTER TABLE error_logs ADD COLUMN action VARCHAR(128)"))
            if "course_module" not in error_columns:
                conn.execute(text("ALTER TABLE error_logs ADD COLUMN course_module VARCHAR(255)"))
            if "actor_user_id" not in error_columns:
                conn.execute(text("ALTER TABLE error_logs ADD COLUMN actor_user_id INTEGER"))
            if "actor_email" not in error_columns:
                conn.execute(text("ALTER TABLE error_logs ADD COLUMN actor_email VARCHAR(255)"))
            if "reason" not in error_columns:
                conn.execute(text("ALTER TABLE error_logs ADD COLUMN reason VARCHAR(500)"))
            if "actor_student_code" not in error_columns:
                conn.execute(text("ALTER TABLE error_logs ADD COLUMN actor_student_code VARCHAR(64)"))
            if "actor_class_code" not in error_columns:
                conn.execute(text("ALTER TABLE error_logs ADD COLUMN actor_class_code VARCHAR(64)"))
        # Chỉ mục phục vụ thống kê phân trang và ghép lượt quét với phiên xem.
        # Không thay đổi dữ liệu cũ; các chỉ mục chỉ được tạo nếu chưa có.
        if "scan_logs" in tables:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_scan_logs_match_viewer ON scan_logs (qr_id, participant_code, class_code, scanned_at)"))
        if "watch_sessions" in tables:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_watch_sessions_match_viewer ON watch_sessions (qr_id, participant_code, class_code, started_at)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_watch_sessions_best_video ON watch_sessions (role, participant_code, video_id)"))
        if "functional_test_runs" in tables:
            test_columns = {c["name"] for c in inspector.get_columns("functional_test_runs")}
            if "source" not in test_columns:
                conn.execute(text("ALTER TABLE functional_test_runs ADD COLUMN source VARCHAR(16) NOT NULL DEFAULT 'manual'"))
            if "participant_code" not in test_columns:
                conn.execute(text("ALTER TABLE functional_test_runs ADD COLUMN participant_code VARCHAR(128)"))
            if "participant_class_code" not in test_columns:
                conn.execute(text("ALTER TABLE functional_test_runs ADD COLUMN participant_class_code VARCHAR(64)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_functional_test_runs_participant_code ON functional_test_runs (participant_code)"))
            # Cho phép ghi lỗi OAuth trước khi xác định được user. PostgreSQL hỗ trợ trực tiếp.
            if db.engine.dialect.name == "postgresql":
                conn.execute(text("ALTER TABLE functional_test_runs ALTER COLUMN owner_id DROP NOT NULL"))
            # Chuẩn hóa dữ liệu cũ theo tiêu chí v4.3.30: đồng bộ kênh trống
            # là ĐẠT khi không có lỗi. Chỉ điều chỉnh bản ghi tự động có minh
            # chứng rõ ràng, giữ nguyên ghi chú và mọi bản ghi lỗi thực sự.
            conn.execute(text("""
                UPDATE functional_test_runs SET passed = TRUE
                WHERE case_code = 'YT_SYNC' AND passed = FALSE
                  AND source = 'automatic'
                  AND note LIKE '%Video đã xác minh: 0%'
                  AND note LIKE '%phần lỗi: 0.%'
            """))

def record_functional_test(case_code, case_name, passed, owner_id=None, note="", source="automatic", participant_code=None, participant_class_code=None):
    """Ghi bằng chứng kiểm thử phát sinh từ hoạt động thật của hệ thống.

    Hàm chỉ thêm bản ghi vào session hiện tại; caller chủ động commit cùng giao dịch nghiệp vụ.
    """
    db.session.add(FunctionalTestRun(
        owner_id=owner_id,
        case_code=(case_code or "AUTO")[:64],
        case_name=(case_name or "Kiểm thử tự động")[:255],
        passed=bool(passed),
        source=(source or "automatic")[:16],
        note=(note or "")[:4000],
        participant_code=(participant_code or None),
        participant_class_code=(participant_class_code or None),
    ))


def record_webapp_experiment(owner_id, task_key, elapsed_seconds, operations_count=1, success=True, note="", processing_seconds=None):
    """Ghi phép đo Web App tự động; dữ liệu đối chứng thủ công vẫn do quản trị viên nhập."""
    db.session.add(ExperimentRun(
        owner_id=owner_id,
        task_key=(task_key or "WEBAPP")[:128],
        mode="webapp",
        operations_count=max(0, int(operations_count or 0)),
        elapsed_seconds=max(0.0, float(elapsed_seconds or 0)),
        system_processing_seconds=(float(processing_seconds) if processing_seconds is not None else None),
        success=bool(success),
        note=(note or "")[:4000],
    ))


def ensure_research_comparison_schema():
    """Nâng cấp gia tăng bảng đối chứng, không đổi dữ liệu cũ trên Neon."""
    connection = db.session.connection()
    table = ResearchComparisonPair.__tablename__
    if not inspect(connection).has_table(table):
        ResearchComparisonPair.__table__.create(bind=connection, checkfirst=True)
        db.session.commit()
        return
    columns = {col["name"] for col in inspect(connection).get_columns(table)}
    additions = {
        "lecturer_name_snapshot": "VARCHAR(255) NOT NULL DEFAULT ''",
        "course_name_snapshot": "VARCHAR(255) NOT NULL DEFAULT ''",
        "measurement_started_at": "TIMESTAMP WITH TIME ZONE",
        "measurement_start_source": "VARCHAR(30)",
        "measurement_finished_at": "TIMESTAMP WITH TIME ZONE",
        "measurement_operations": "INTEGER NOT NULL DEFAULT 0",
        "measurement_single_videos": "INTEGER NOT NULL DEFAULT 0",
        "measurement_single_playlists": "INTEGER NOT NULL DEFAULT 0",
        "measurement_bulk_videos": "INTEGER NOT NULL DEFAULT 0",
        "measurement_verified": "BOOLEAN NOT NULL DEFAULT FALSE",
        "measurement_qr_ids": "TEXT NOT NULL DEFAULT '[]'",
        "measurement_saved_qr_ids": "TEXT NOT NULL DEFAULT '[]'",
        "measurement_pending_qr_ids": "TEXT NOT NULL DEFAULT '[]'",
        "measurement_course_breakdown": "TEXT NOT NULL DEFAULT '{}'",
        "measurement_action_log": "TEXT NOT NULL DEFAULT '[]'",
        "measurement_download_style": "VARCHAR(20)",
        "auto_discovered": "BOOLEAN NOT NULL DEFAULT FALSE",
        "measurement_save_method": "VARCHAR(32)",
        "measurement_saved_at": "TIMESTAMP WITH TIME ZONE",
    }
    missing = [name for name in additions if name not in columns]
    if missing:
        for name in missing:
            dtype = additions[name]
            if db.engine.dialect.name == "sqlite" and dtype == "TIMESTAMP WITH TIME ZONE":
                dtype = "DATETIME"
            db.session.execute(text(
                f"ALTER TABLE research_comparison_pairs ADD COLUMN {name} {dtype}"))
        db.session.commit()
        current_app.logger.info("Research comparison columns added: %s", ", ".join(missing))


def active_research_measurement(user_id=None):
    """Chỉ nhận phiên đo đã được chính tài khoản giảng viên khởi động."""
    if not has_request_context():
        return None
    pair_id = session.get("research_measurement_id")
    if not pair_id:
        return None
    user_id = user_id or session.get("user_id")
    pair = db.session.get(ResearchComparisonPair, pair_id)
    if not pair or not pair.active or pair.lecturer_id != user_id or (
        not pair.measurement_started_at or pair.measurement_finished_at):
        return None
    return pair


def research_created_qr_ids(pair):
    try:
        found = json.loads(pair.measurement_qr_ids or "[]")
        return [int(x) for x in found if isinstance(x, int) and x > 0] if isinstance(found, list) else []
    except (ValueError, TypeError):
        return []


def research_saved_qr_ids(pair):
    try:
        values = json.loads(pair.measurement_saved_qr_ids or "[]")
        return [int(v) for v in values if isinstance(v, int) and v > 0] if isinstance(values, list) else []
    except (ValueError, TypeError):
        return []


def research_pending_qr_ids(pair):
    try:
        values = json.loads(pair.measurement_pending_qr_ids or "[]")
        return {v for v in values if type(v) is int and v > 0} if isinstance(values, list) else set()
    except (ValueError, TypeError):
        return set()


def research_action_log(pair):
    try:
        data = json.loads(pair.measurement_action_log or "[]")
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


def merge_research_actions(pair):
    """Merge idempotent UI action IDs, not network requests or synthetic events."""
    if pair.measurement_start_source != "ui_shared":
        return False
    try:
        incoming = json.loads(request.form.get("research_actions", "[]"))
    except (ValueError, TypeError):
        return False
    if not isinstance(incoming, list) or not incoming or len(incoming) > 2000:
        return False
    existing = {x["id"]: x for x in research_action_log(pair) if isinstance(x, dict) and "id" in x}
    for item in incoming:
        if not isinstance(item, dict):
            continue
        ident, label, stamp = item.get("id"), item.get("label"), item.get("at")
        if not isinstance(ident, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", ident):
            continue
        if not isinstance(label, str) or not label or len(label) > 160 or type(stamp) is not int:
            continue
        existing.setdefault(ident, {"id": ident, "label": label, "at": stamp})
    if not existing or len(existing) > 2000:
        return False
    actions = sorted(existing.values(), key=lambda x: x["at"])
    pair.measurement_action_log = json.dumps(actions, ensure_ascii=False)
    pair.measurement_operations = len(actions)
    return True


def research_linked_qr_ids(pair):
    return set(research_created_qr_ids(pair)) | set(research_saved_qr_ids(pair))


def research_rows_with_live_qrs(pairs):
    """Exclude observations whose original measured workload no longer exists.

    Keep manual-only rows and legacy observations without identifiable QR IDs.
    Never prorate elapsed time or operations for a partly deleted batch.
    """
    ids = set().union(*(research_linked_qr_ids(p) for p in pairs))
    live = set()
    ordered = sorted(ids)
    for start in range(0, len(ordered), 500):
        live.update(qid for (qid,) in db.session.query(QrCode.id).filter(
            QrCode.id.in_(ordered[start:start+500]), QrCode.active.is_(True)).all())
    return [p for p in pairs if research_linked_qr_ids(p).issubset(live)]


def reconcile_deleted_qr_measurements(qr_ids):
    """Remove fully deleted workloads and invalidate partly deleted workloads."""
    deleted = set(qr_ids)
    affected = set()
    for pair in ResearchComparisonPair.query.filter(
        ResearchComparisonPair.measurement_started_at.isnot(None)).all():
        linked = research_linked_qr_ids(pair)
        if not linked.intersection(deleted):
            continue
        affected.add(pair.id)
        remaining = QrCode.query.filter(
            QrCode.id.in_(linked - deleted), QrCode.active.is_(True)).first()
        if remaining is None:
            db.session.delete(pair)
        else:
            pair.active = False
            pair.void_reason = "Đã xóa một phần QR của lượt đo; không còn đủ khối lượng đối chứng."
    if session.get("research_measurement_id") in affected:
        session.pop("research_measurement_id", None)
        session.pop("research_measurement_nonce", None)
    return len(affected)


def research_course_breakdown(pair):
    try:
        data = json.loads(pair.measurement_course_breakdown or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def record_research_qr_creation(course_id, lecturer_id, kind, qr_id=None):
    """Lưu QR mới đúng môn và giảng viên; giữ phân loại theo cách tải thực tế.

    Nếu giao diện chưa khởi động được phiên đo (ví dụ JavaScript bị chặn),
    ghi nhận dự phòng khi mã QR mới thực sự được tạo. Lượt dự phòng có
    minh chứng QR nhưng KHÔNG đủ mốc thời gian thao tác để đưa vào tỷ lệ
    tiết kiệm tự động.
    """
    # Manual observation mode: QR creation is independent of experimental timing.
    return


def _legacy_record_research_qr_creation(course_id, lecturer_id, kind, qr_id=None):
    if not has_request_context() or not qr_id or session.get("user_id") != lecturer_id:
        return
    pair = active_research_measurement(lecturer_id)
    shared = request.form.get("research_shared") == "1" and request.endpoint in {
        "create_video_qr_from_library", "create_playlist_qr_from_library",
        "bulk_create_selected_video_qrs", "bulk_create_playlist_qrs_from_library",
    }
    if shared:
        course = db.session.get(Course, course_id)
        if not course or course.owner_id != lecturer_id or not course.active:
            return
        if not pair or not research_course_breakdown(pair):
            lecturer = db.session.get(User, lecturer_id)
            now = utcnow()
            elapsed = request.form.get("research_elapsed_ms", type=float)
            valid = elapsed is not None and 0 <= elapsed <= 7200000
            start = now - timedelta(milliseconds=elapsed) if valid else now
            pair = ResearchComparisonPair(
                pair_code="TN" + secrets.token_hex(8).upper(),
                lecturer_id=lecturer_id, course_id=course_id,
                lecturer_name_snapshot=(lecturer.name or lecturer.email or "")[:255],
                course_name_snapshot=course.name[:255],
                task_kind="QR_TUNG_VIDEO_PLAYLIST", video_count=0, playlist_count=0,
                playlist_video_count=0, qr_count=0, manual_operations=0, manual_seconds=0.0,
                auto_discovered=True, measurement_started_at=start,
                measurement_start_source="ui_shared" if valid else "server_fallback",
                measurement_operations=max(1, min(100000, request.form.get("research_ops", type=int) or 1)),
            )
            db.session.add(pair)
            db.session.flush()
            session["research_measurement_id"] = pair.id
            session["research_measurement_nonce"] = secrets.token_hex(12)
        merge_research_actions(pair)
        known = research_created_qr_ids(pair)
        if qr_id in known:
            return
        breakdown = research_course_breakdown(pair)
        entry = breakdown.setdefault(str(course_id), {"name": course.name, "qr": 0})
        entry["qr"] += 1
        pair.measurement_course_breakdown = json.dumps(breakdown, ensure_ascii=False)
        if len(breakdown) > 1:
            # Giữ khóa ngoại môn đầu tiên để tương thích CSDL cũ NOT NULL.
            # Phạm vi lượt đo thực tế nằm trong measurement_course_breakdown.
            pair.course_name_snapshot = "Nhiều học phần/mô đun"
        known.append(qr_id)
        pair.measurement_qr_ids = json.dumps(known)
        pair.qr_count = len(known)
        if kind == "playlist":
            pair.playlist_count += 1
            pair.measurement_single_playlists += 1
            pair.playlist_video_count += PlaylistVideo.query.filter_by(
                playlist_id=db.session.get(QrCode, qr_id).playlist_id).count()
        else:
            pair.video_count += 1
            pair.measurement_single_videos += 1
            if request.endpoint == "bulk_create_selected_video_qrs":
                pair.measurement_bulk_videos += 1
        return
    if not pair or pair.course_id != course_id:
        pair = ResearchComparisonPair.query.filter_by(lecturer_id=lecturer_id, course_id=course_id, active=True, measurement_finished_at=None).filter(ResearchComparisonPair.measurement_started_at.isnot(None)).order_by(ResearchComparisonPair.id.desc()).first()
    if not pair and request.method == "POST" and request.endpoint in {
        "create_video_qr_from_library", "create_playlist_qr_from_library",
        "bulk_create_selected_video_qrs", "bulk_create_playlist_qrs_from_library",
    }:
        course = db.session.get(Course, course_id)
        if not course or course.owner_id != lecturer_id or not course.active:
            return
        lecturer = db.session.get(User, lecturer_id)
        # Dự phòng chỉ gắn với mã QR vừa tạo; không tự sinh bản ghi
        # với nút gán môn hoặc hành động không có QR mới.
        pair = ResearchComparisonPair(
            pair_code="TN" + secrets.token_hex(8).upper(),
            lecturer_id=lecturer_id, course_id=course_id,
            lecturer_name_snapshot=(lecturer.name or lecturer.email or "")[:255],
            course_name_snapshot=(course.name or "")[:255],
            task_kind="QR_TUNG_VIDEO_PLAYLIST", video_count=0,
            playlist_count=0, playlist_video_count=0, qr_count=0,
            manual_operations=0, manual_seconds=0.0, auto_discovered=True,
            measurement_started_at=utcnow(),
            measurement_start_source="server_fallback",
            note="Mốc bắt đầu dự phòng tại lúc tạo QR đầu tiên; chưa đủ thời gian toàn quy trình để tính hiệu quả nghiệm thu.",
        )
        db.session.add(pair)
        db.session.flush()
        session["research_measurement_id"] = pair.id
        session["research_measurement_nonce"] = secrets.token_hex(12)
    if pair and pair.course_id == course_id:
        session["research_measurement_id"] = pair.id
    if not pair or pair.course_id != course_id:
        return
    known = research_created_qr_ids(pair)
    if qr_id in known or (not pair.auto_discovered and len(known) >= pair.qr_count):
        return
    known.append(qr_id)
    pair.measurement_qr_ids = json.dumps(known)
    if pair.auto_discovered:
        # Khối lượng được đo từ chính các QR mới tạo, không suy đoán
        # từ tập checkbox (có thể có QR đã tồn tại hoặc mã lỗi).
        pair.qr_count = len(known)
        if kind == "playlist":
            pair.playlist_count += 1
            pair.playlist_video_count += db.session.query(PlaylistVideo).filter_by(
                playlist_id=(db.session.get(QrCode, qr_id).playlist_id)).count()
        elif kind == "video":
            pair.video_count += 1
    if kind == "playlist":
        pair.measurement_single_playlists += 1
    elif kind == "video":
        pair.measurement_single_videos += 1
        if request.endpoint == "bulk_create_selected_video_qrs":
            pair.measurement_bulk_videos += 1


def research_measurement_complete_qrs(pair):
    """Xác minh đủ số mã MỚI của đúng học phần; chưa phụ thuộc nút tải."""
    if not pair or not pair.active or not pair.measurement_started_at:
        return False
    ids = research_created_qr_ids(pair)
    if len(ids) != pair.qr_count:
        return False
    qrs = QrCode.query.filter(QrCode.id.in_(ids), QrCode.active.is_(True)).all()
    breakdown = research_course_breakdown(pair)
    if breakdown:
        actual = {}
        for q in qrs:
            key = str(q.course_id)
            actual[key] = actual.get(key, 0) + 1
        if actual != {k: v["qr"] for k, v in breakdown.items()}:
            return False
    elif any(q.course_id != pair.course_id for q in qrs):
        return False
    return (
        len(qrs) == len(ids)
        and sum(not q.is_playlist for q in qrs) == pair.video_count
        and sum(q.is_playlist for q in qrs) == pair.playlist_count
    )


def research_setting(key, default=""):
    row = ResearchSetting.query.filter_by(key=key).first()
    return row.value if row and row.value else default


def save_research_setting(key, value):
    row = ResearchSetting.query.filter_by(key=key).first()
    if not row:
        row = ResearchSetting(key=key)
        db.session.add(row)
    row.value = (value or "").strip()


MANUAL_RESEARCH_FIELDS = ("qr_count", "manual_operations", "webapp_operations",
                          "manual_seconds", "webapp_seconds")


def manual_research_key(lecturer_id, course_id, kind):
    return f"manual_pair:{lecturer_id}:{course_id}:{kind}"


def manual_research_rows(user=None):
    # One row per current course owner or assigned teacher, per task.
    courses = Course.query.filter_by(active=True).all()
    teachers = {c.id: {c.owner_id} for c in courses}
    for link in CourseClass.query.filter_by(active=True).all():
        if link.school_class_id and link.school_class and link.school_class.active and link.course_id in teachers and link.assigned_lecturer_id:
            teachers[link.course_id].add(link.assigned_lecturer_id)
    users = {u.id: u for u in User.query.all()}
    settings = {r.key: r.value for r in ResearchSetting.query.filter(
        ResearchSetting.key.like("manual_pair:%")).all()}
    rows = []
    for c in courses:
        for lecturer_id in teachers[c.id]:
            lecturer = users.get(lecturer_id)
            if not lecturer or (user is not None and user.role != "admin" and lecturer_id != user.id):
                continue
            for kind, label in RESEARCH_PAIR_KINDS:
                key = manual_research_key(lecturer_id, c.id, kind)
                try:
                    values = json.loads(settings.get(key) or "{}")
                except (ValueError, TypeError):
                    values = {}
                rows.append(dict(key=key, lecturer_id=lecturer_id, course_id=c.id,
                                 lecturer_name=lecturer.name or lecturer.email, course_name=c.name,
                                 kind=kind, label=label, values=values))
    return sorted(rows, key=lambda r: (r["lecturer_name"].casefold(), r["lecturer_id"],
                                       r["course_name"].casefold(), r["course_id"],
                                       r["kind"] != RESEARCH_PAIR_KINDS[0][0]))


def manual_research_values(form, kind):
    values = {}
    for field in MANUAL_RESEARCH_FIELDS:
        raw = (form.get(field) or "").strip()
        if not raw:
            values[field] = None
            continue
        if field.endswith("_seconds"):
            value = float(raw)
            if not math.isfinite(value) or not 0 < value <= 864000:
                raise ValueError("Thời gian phải lớn hơn 0 và không quá 864000 giây.")
        else:
            if not raw.isascii() or not raw.isdigit():
                raise ValueError("Số mã QR và số thao tác phải là số nguyên dương.")
            value = int(raw)
            if not 1 <= value <= 100000:
                raise ValueError("Số mã QR và số thao tác phải từ 1 đến 100000.")
        values[field] = value
    if kind == RESEARCH_PAIR_KINDS[1][0] and values["qr_count"] is not None and values["qr_count"] < 2:
        raise ValueError("Nhiệm vụ hàng loạt cần ít nhất 2 mã QR.")
    return values


def manual_research_summary(rows):
    complete = [r["values"] for r in rows if all(
        isinstance(r["values"].get(f), (int, float)) and r["values"][f] > 0
        for f in MANUAL_RESEARCH_FIELDS)]
    totals = {f: sum(v[f] for v in complete) if complete else None for f in MANUAL_RESEARCH_FIELDS}
    totals["paired_count"] = len(complete)
    for key, manual, web in (("ops_reduction", "manual_operations", "webapp_operations"),
                             ("time_reduction", "manual_seconds", "webapp_seconds")):
        totals[key] = round(100 * (totals[manual] - totals[web]) / totals[manual], 1) if complete else None
    return totals


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper


def current_user():
    uid = session.get("user_id")
    return db.session.get(User, uid) if uid else None


def allocate_lecturer_code(user: User) -> str:
    """Cấp mã GV tuần tự GV0001, GV0002... độc lập với ID tài khoản.

    Sau khi quản trị viên xóa toàn bộ dữ liệu, danh sách mã GV trống nên lần cấp
    tiếp theo tự bắt đầu lại từ GV0001 mà không cần đăng xuất/đăng nhập lại.
    """
    if user.lecturer_code:
        return user.lecturer_code
    # Khóa riêng cho cấp mã trên PostgreSQL để tránh hai tài khoản cùng nhận một mã.
    if db.engine.dialect.name == "postgresql":
        db.session.execute(text("SELECT pg_advisory_xact_lock(48191270)"))
    used = []
    for value, in db.session.query(User.lecturer_code).filter(User.lecturer_code.isnot(None)).all():
        m = re.fullmatch(r"GV(\d{4,})", (value or "").strip().upper())
        if m:
            used.append(int(m.group(1)))
    n = 1
    used_set = set(used)
    while n in used_set:
        n += 1
    code = f"GV{n:04d}"
    user.lecturer_code = code
    return code


def safe_next(value):
    if not value:
        return None
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return None
    if not value.startswith("/"):
        return None
    return value


def base_url():
    return current_app.config.get("BASE_URL") or request.url_root.rstrip("/")


def qr_public_url(qr):
    return f"{base_url()}/q/{qr.slug}"


def active_video_for_qr(qr):
    target = qr.current_target
    return target.video if target else None


def owner_filter(model):
    user = current_user()
    if user.role == "admin":
        return model.query
    if hasattr(model, "owner_id"):
        return model.query.filter_by(owner_id=user.id)
    return model.query


def safe_filename(value: str, fallback: str = "ma_qr") -> str:
    """Tạo tên tệp an toàn nhưng GIỮ NGUYÊN tiếng Việt có dấu.

    Chỉ loại các ký tự không hợp lệ trong tên tệp Windows/macOS và ký tự điều khiển;
    không phiên âm/khử dấu. Nhờ đó tên tệp QR tải về đúng tên video YouTube.
    """
    value = unicodedata.normalize("NFC", (value or "").strip())
    value = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    return (value[:180] or fallback)




def assign_auto_course_code(course: Course) -> str:
    """Sinh mã môn học/ mô đun tự động, ổn định và không yêu cầu GV nhập.

    Dùng khóa chính của CSDL để mã không trùng ngay cả khi nhiều giảng viên thao tác
    đồng thời. Mã chỉ phục vụ nhận diện nội bộ; người dùng chủ yếu làm việc bằng tên môn học/ mô đun.
    """
    if not course.id:
        db.session.flush()
    course.code = f"HP{course.id:06d}"
    return course.code


def assign_auto_class_code(class_group: ClassGroup) -> str:
    """Sinh mã lớp tự động; GV chỉ cần nhập tên lớp."""
    if not class_group.id:
        db.session.flush()
    class_group.code = f"L{class_group.id:06d}"
    return class_group.code


def assign_auto_school_class_code(school_class: SchoolClass) -> str:
    """Sinh mã lớp dùng chung tự động; quản trị viên chỉ nhập tên lớp và giao GVCN."""
    if not school_class.id:
        db.session.flush()
    school_class.code = f"L{school_class.id:06d}"
    return school_class.code


def video_is_usable(video: Video | None) -> bool:
    return bool(video and video.is_available and video.embeddable is not False and video.privacy_status != "private")


def video_is_from_connected_channel(video: Video | None) -> bool:
    """Quyền sở hữu phải được xác nhận qua YouTube API, không qua playlist."""
    return bool(video and video.channel and video.uploader_channel_id
                and video.uploader_channel_id == video.channel.channel_id)


def course_owned_by_user(course: Course, user: User) -> bool:
    return bool(course and user and course.owner_id == user.id)


def managed_qr_scope(user_id: int):
    """Phân quyền theo GV hiện phụ trách môn, KHÔNG theo tác giả QR ban đầu.

    QR không gắn môn vẫn do người tạo quản lý. Điều kiện dùng thống nhất cho
    tải PNG/ZIP, sửa/xóa QR, thống kê quét/xem và Dashboard.
    """
    owned_courses = db.session.query(Course.id).filter(Course.owner_id == user_id)
    return or_(
        and_(QrCode.course_id.is_(None), QrCode.owner_id == user_id),
        and_(QrCode.course_id.isnot(None), QrCode.course_id.in_(owned_courses)),
    )


def shared_qr_course_ids(user_id):
    # Explicit grants work even when the recipient has a separate course and class.
    explicit = db.session.query(CourseQrShare.course_id).filter(CourseQrShare.lecturer_id == user_id)
    assigned = db.session.query(CourseClass.course_id).filter(
        CourseClass.active.is_(True), CourseClass.assigned_lecturer_id == user_id)
    return db.session.query(Course.id).filter(
        Course.active.is_(True), Course.owner_id != user_id,
        or_(Course.id.in_(explicit), Course.id.in_(assigned)))


def readable_qr_scope(user_id, source="all"):
    shared = QrCode.course_id.in_(shared_qr_course_ids(user_id))
    if source == "shared":
        return shared
    if source == "own":
        return managed_qr_scope(user_id)
    return or_(managed_qr_scope(user_id), shared)


def qr_readable_by_user(qr, user):
    return bool(qr and user and (qr_managed_by_user(qr, user) or (
        qr.course_id is not None and shared_qr_course_ids(user.id).filter(
            Course.id == qr.course_id).first() is not None)))


def qr_managed_by_user(qr: QrCode, user: User) -> bool:
    if not qr or not user:
        return False
    if qr.course_id is not None:
        return bool(qr.course and qr.course.owner_id == user.id)
    return qr.owner_id == user.id


def visible_video_query(user: User):
    """Video tự đăng hoặc video đã xác minh nằm trong playlist GV quản lý.

    Playlist không cấp *quyền sở hữu video*: video tuyển chọn được dùng như
    học liệu tham khảo, thông tin kênh tải lên vẫn giữ nguyên. DISTINCT video ID
    để một video ở nhiều playlist không xuất hiện trùng.
    """
    uploaded = (db.session.query(Video.id).join(YouTubeChannel, Video.channel_id == YouTubeChannel.id)
                .filter(YouTubeChannel.user_id == user.id,
                        Video.uploader_channel_id == YouTubeChannel.channel_id))
    curated = (db.session.query(PlaylistVideo.video_id)
               .join(Playlist, Playlist.id == PlaylistVideo.playlist_id)
               .join(YouTubeChannel, Playlist.channel_id == YouTubeChannel.id)
               .filter(YouTubeChannel.user_id == user.id, Playlist.is_available.is_(True)))
    return Video.query.filter(or_(Video.id.in_(uploaded), Video.id.in_(curated)))


def video_accessible_to_lecturer(video: Video, user: User) -> bool:
    return bool(video and user and visible_video_query(user).filter(Video.id == video.id).first())


def visible_playlist_query(user: User):
    """Playlist có thể gán vào môn học/ mô đun của tài khoản đang đăng nhập.

    Chỉ lấy playlist do chính kênh YouTube của người dùng sở hữu và còn tồn tại.
    Playlist Uploads hệ thống của YouTube không đưa vào danh sách gán môn học/ mô đun.
    """
    q = Playlist.query.join(YouTubeChannel).filter(YouTubeChannel.user_id == user.id)
    q = q.filter(Playlist.is_available.is_(True))
    q = q.filter((YouTubeChannel.uploads_playlist_id.is_(None)) | (Playlist.youtube_playlist_id != YouTubeChannel.uploads_playlist_id))
    return q


def filtered_library_video_query(user, search="", status="", assignment="", playlist_id=None):
    """Chỉ video chưa thuộc playlist học liệu; dùng chung cho chọn mọi trang.

    Giới hạn quyền theo giảng viên, loại playlist Uploads hệ thống của YouTube.
    """
    # Video đã nằm trong một playlist học liệu (kể cả kênh khác, chưa gán môn
    # hay chưa có QR) không được xuất hiện trong danh sách video độc lập.
    # Uploads chỉ là danh sách tự sinh của YouTube, không tính là playlist học liệu.
    in_learning_playlists = (
        db.session.query(PlaylistVideo.video_id)
        .join(Playlist, Playlist.id == PlaylistVideo.playlist_id)
        .join(YouTubeChannel, YouTubeChannel.id == Playlist.channel_id)
        .filter(or_(
            YouTubeChannel.uploads_playlist_id.is_(None),
            Playlist.youtube_playlist_id != YouTubeChannel.uploads_playlist_id,
        ))
    )
    q = visible_video_query(user).filter(~Video.id.in_(in_learning_playlists))
    if status == "private":
        q = q.filter(Video.privacy_status == "private")
    elif status == "noembed":
        q = q.filter(Video.embeddable.is_(False))
    elif status == "unavailable":
        q = q.filter(Video.is_available.is_(False))
    elif status == "usable":
        q = q.filter(Video.is_available.is_(True), Video.privacy_status != "private",
                     Video.embeddable.isnot(False))
    if search:
        q = q.filter(Video.title.ilike(f"%{search[:150]}%"))
    if playlist_id:
        permitted = visible_playlist_query(user).filter(Playlist.id == playlist_id).first()
        if not permitted:
            return q.filter(Video.id == -1)
        ids = db.session.query(PlaylistVideo.video_id).filter(
            PlaylistVideo.playlist_id == playlist_id)
        q = q.filter(Video.id.in_(ids))
    owned = db.session.query(Course.id).filter(Course.owner_id == user.id, Course.active.is_(True))
    assigned = db.session.query(CourseVideo.video_id).filter(CourseVideo.course_id.in_(owned))
    if assignment == "unassigned":
        q = q.filter(~Video.id.in_(assigned))
    elif assignment == "assigned":
        q = q.filter(Video.id.in_(assigned))
    return q


def selected_filtered_library_video_ids(user, form, max_selected=10000):
    """Lấy video đã tích trên tất cả trang; máy chủ luôn xác minh lại bộ lọc và quyền.

    mode=all: mọi video thuộc bộ lọc, trừ ID bỏ tích.
    mode=none: chỉ video được tích riêng, kể cả ở các trang khác.
    """
    search = (form.get("q") or "").strip()[:150]
    status = (form.get("status") or "").strip()
    assignment = (form.get("assignment") or "").strip()
    raw_playlist_id = (form.get("playlist_id") or "").strip()
    if status not in {"", "usable", "private", "noembed", "unavailable"} or (
        assignment not in {"", "assigned", "unassigned"}):
        abort(400)
    if raw_playlist_id and (not raw_playlist_id.isascii() or not raw_playlist_id.isdigit() or int(raw_playlist_id) <= 0):
        abort(400)
    playlist_id = int(raw_playlist_id) if raw_playlist_id else None
    mode = (form.get("video_selection_mode") or "none").strip()
    if mode not in {"all", "none"}:
        abort(400)
    list_name = "excluded_video_ids" if mode == "all" else "selected_video_ids"
    raw_ids = form.getlist(list_name)
    # Giữ tương thích với các biểu mẫu/video cũ chưa bật JS chọn xuyên trang.
    if mode == "none" and "video_selection_mode" not in form:
        raw_ids = form.getlist("video_ids")
    if (len(raw_ids) > 10000 or
        any(not str(x).isascii() or not str(x).isdigit() or int(x) <= 0 for x in raw_ids)):
        abort(400)
    overrides = {int(x) for x in raw_ids}
    candidates = filtered_library_video_query(user, search, status, assignment, playlist_id).with_entities(Video.id).all()
    chosen = [row[0] for row in candidates if
              ((row[0] not in overrides) if mode == "all" else (row[0] in overrides))]
    if len(chosen) > max_selected:
        abort(413, description="Số video được chọn vượt giới hạn cho một lượt xử lý.")
    return chosen


def videos_library_return(anchor: str, raw_query: str = "") -> str:
    """Redirect only within the video library, retaining approved filter parameters.

    A stable row anchor stops the browser jumping back to the beginning after POST.
    """
    allowed = {"q", "status", "assignment", "playlist_id", "p_q", "p_assignment", "p_page", "v_page"}
    query = urlencode([(key, value[:150]) for key, value in parse_qsl((raw_query or "")[:1200])
                       if key in allowed and value
                       and not ((anchor.startswith("playlist-") and key == "p_assignment") or
                                (anchor.startswith("video-") and key == "assignment"))], doseq=True)
    target = url_for("videos_page") + (("?" + query) if query else "")
    return target + "#" + anchor


def videos_library_return_after_assignment(anchor: str, raw_query: str = "") -> str:
    """One-use success marker: reset only the relevant bulk assignment controls."""
    target = videos_library_return(anchor, raw_query)
    path_query, _, fragment = target.partition("#")
    separator = "&" if "?" in path_query else "?"
    return f"{path_query}{separator}assignment_reset={anchor}#{fragment}"


def videos_library_return_with_bulk_course(raw_query: str, course_id: int) -> str:
    """Preserve bulk course exactly across POST/redirect, not across manual refresh.

    The browser immediately removes this one-use parameter from history after
    restoring the dropdown. This is intentionally NOT a persistent session value.
    """
    target = videos_library_return("playlists", raw_query)
    path_query, hashmark, fragment = target.partition("#")
    separator = "&" if "?" in path_query else "?"
    return f"{path_query}{separator}bulk_course_id={int(course_id)}{hashmark}{fragment}"


def videos_library_return_with_video_course(raw_query: str, course_id: int) -> str:
    """Giữ môn của thanh thao tác VIDEO sau khi POST rồi tải lại trang.

    Chỉ mã môn hợp lệ đã được kiểm tra quyền từ route gán/tạo QR được truyền
    xuống đây; tham số hiển thị không cấp thêm quyền thao tác ở máy chủ.
    """
    target = videos_library_return("videos", raw_query)
    path_query, hashmark, fragment = target.partition("#")
    separator = "&" if "?" in path_query else "?"
    return f"{path_query}{separator}video_course_id={int(course_id)}{hashmark}{fragment}"


def filtered_library_playlist_query(user: User, playlist_search: str = "", playlist_assignment: str = ""):
    """Cùng một phạm vi lọc cho danh sách playlist và nút gán hàng loạt.

    Bao gồm TẤT CẢ trang; playlist cũ không còn trên YouTube chỉ xuất hiện
    khi còn liên kết môn học, để giáo viên có thể quản lý QR đã phát hành.
    """
    playlist_has_assignment = (
        select(CoursePlaylist.id)
        .join(Course, Course.id == CoursePlaylist.course_id)
        .where(CoursePlaylist.playlist_id == Playlist.id,
               CoursePlaylist.active.is_(True),
               Course.active.is_(True),
               Course.owner_id == user.id)
        .correlate(Playlist)
        .exists()
    )
    pq = (Playlist.query.join(YouTubeChannel).filter(
        YouTubeChannel.user_id == user.id,
        or_(Playlist.is_available.is_(True), playlist_has_assignment),
        or_(YouTubeChannel.uploads_playlist_id.is_(None),
            Playlist.youtube_playlist_id != YouTubeChannel.uploads_playlist_id)))
    if playlist_search:
        pq = pq.filter(Playlist.title.ilike(f"%{playlist_search}%"))
    if playlist_assignment == "unassigned":
        pq = pq.filter(~playlist_has_assignment)
    elif playlist_assignment == "assigned":
        pq = pq.filter(playlist_has_assignment)
    return pq


def playlist_library_row_json(playlist_id: int, user: User):
    """Return the just-saved playlist row regardless of active list filters/pages."""
    db.session.expire_all()
    playlist = db.session.get(Playlist, playlist_id) or abort(404)
    available_courses = Course.query.filter_by(owner_id=user.id, active=True).order_by(Course.name).all()
    replacement_playlists = visible_playlist_query(user).order_by(Playlist.title).all()
    return jsonify({
        "ok": True,
        "playlist_id": playlist.id,
        "row_html": render_template(
            "_playlist_library_row.html",
            p=playlist, courses=available_courses,
            replacement_playlists=replacement_playlists,
            library_return_query=request.form.get("return_query", "")[:1200],
        ),
    })


def ensure_course_playlist_link(course: Course, playlist: Playlist, user: User):
    link = CoursePlaylist.query.filter_by(course_id=course.id, playlist_id=playlist.id).first()
    if link:
        was_reactivated = not link.active
        link.active = True
        if not link.added_by:
            link.added_by = user.id
        return link, was_reactivated
    link = CoursePlaylist(course_id=course.id, playlist_id=playlist.id, added_by=user.id, active=True)
    db.session.add(link)
    db.session.flush()
    return link, True


def create_qr_for_course_playlist(course: Course, playlist: Playlist, user: User, link: CoursePlaylist | None = None):
    link = link or CoursePlaylist.query.filter_by(course_id=course.id, playlist_id=playlist.id, active=True).first()
    if link and link.qr_id:
        existing = db.session.get(QrCode, link.qr_id)
        if existing and existing.active:
            existing.title = (playlist.title or "Playlist")[:255]
            existing.target_type = "playlist"
            existing.playlist_id = playlist.id
            return existing, False
    existing = (QrCode.query
                .filter_by(course_id=course.id, playlist_id=playlist.id, active=True)
                .filter(QrCode.target_type == "playlist")
                .order_by(QrCode.created_at.desc())
                .first())
    if existing:
        if link and link.qr_id != existing.id:
            link.qr_id = existing.id
        existing.title = (playlist.title or "Playlist")[:255]
        return existing, False
    if playlist.channel.user_id != user.id:
        raise ValueError("Playlist thuộc tài khoản YouTube của giảng viên trước. Mã QR cũ vẫn dùng được, nhưng chỉ được tạo mã mới từ playlist do giảng viên hiện tại kết nối.")
    t0 = time.perf_counter()
    slug = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:12]
    qr = QrCode(
        owner_id=user.id, course_id=course.id, slug=slug,
        title=(playlist.title or "Playlist")[:255], target_type="playlist", playlist_id=playlist.id,
    )
    db.session.add(qr)
    db.session.flush()
    if link:
        link.qr_id = qr.id
    db.session.flush()
    qr.processing_seconds = round(time.perf_counter() - t0, 4)
    record_research_qr_creation(course.id, user.id, "playlist", qr.id)
    return qr, True


def active_qr_for_course_video(course_id: int, video_id: int, owner_id: int):
    # owner_id giữ lại trong chữ ký tương thích; QR cũ do GV trước tạo vẫn dùng.
    return (QrCode.query
            .join(QrTargetHistory, QrTargetHistory.qr_id == QrCode.id)
            .filter(QrCode.course_id == course_id, QrCode.active.is_(True),
                    QrTargetHistory.video_id == video_id, QrTargetHistory.active_to.is_(None))
            .order_by(QrCode.created_at.desc())
            .first())


def ensure_course_video_link(course: Course, video: Video, user: User, source_playlist_id=None, manual=True):
    """Bảo đảm video thuộc môn học/ mô đun.

    manual=True khi GV chọn video trực tiếp; manual=False khi video được kế thừa
    tự động từ một playlist đã gán cho môn học/ mô đun. Cờ này giúp bỏ playlist mà không
    làm mất những video GV vẫn muốn giữ riêng trong môn học/ mô đun.
    """
    link = CourseVideo.query.filter_by(course_id=course.id, video_id=video.id).first()
    if link:
        if manual:
            link.manual_added = True
        elif not link.source_playlist_id and source_playlist_id:
            link.source_playlist_id = source_playlist_id
        return link, False
    link = CourseVideo(
        course_id=course.id,
        video_id=video.id,
        added_by=user.id,
        source_playlist_id=source_playlist_id,
        manual_added=bool(manual),
    )
    db.session.add(link)
    db.session.flush()
    return link, True


def reconcile_course_videos_from_playlists(course: Course, user: User):
    """Đồng bộ danh sách video của môn học/ mô đun theo các playlist đang được gán.

    - Video mới xuất hiện trong bất kỳ playlist đã gán nào sẽ tự động được thêm.
    - Khi bỏ playlist hoặc video bị gỡ khỏi playlist, liên kết tự động sẽ bị bỏ nếu
      video không còn thuộc playlist nào khác của môn học/ mô đun và chưa từng được GV gán riêng.
    - QR video đã phát hành không bị xóa; chỉ liên kết video-môn học/ mô đun được điều chỉnh.
    """
    active_links = CoursePlaylist.query.filter_by(course_id=course.id, active=True).all()
    playlist_ids = [x.playlist_id for x in active_links if x.playlist_id]
    desired = {}  # video_id -> một playlist nguồn đại diện
    if playlist_ids:
        rows = (db.session.query(PlaylistVideo.video_id, PlaylistVideo.playlist_id)
                .filter(PlaylistVideo.playlist_id.in_(playlist_ids)).all())
        for video_id, playlist_id in rows:
            desired.setdefault(video_id, playlist_id)

    existing = {x.video_id: x for x in CourseVideo.query.filter_by(course_id=course.id).all()}
    added = removed = 0
    for video_id, playlist_id in desired.items():
        if video_id not in existing:
            video = db.session.get(Video, video_id)
            if video:
                ensure_course_video_link(course, video, user, source_playlist_id=playlist_id, manual=False)
                added += 1
        else:
            link = existing[video_id]
            if not link.source_playlist_id:
                link.source_playlist_id = playlist_id

    for video_id, link in list(existing.items()):
        if video_id not in desired and not bool(getattr(link, "manual_added", True)):
            db.session.delete(link)
            removed += 1

    db.session.flush()
    return added, removed


def set_playlist_courses(playlist: Playlist, selected_course_ids: set[int], user: User):
    """Đặt lại toàn bộ các môn học/ mô đun áp dụng cho một playlist theo lựa chọn hiện tại."""
    owned_courses = Course.query.filter_by(owner_id=user.id, active=True).all()
    owned_by_id = {c.id: c for c in owned_courses}
    selected_course_ids = {cid for cid in selected_course_ids if cid in owned_by_id}
    existing = {x.course_id: x for x in CoursePlaylist.query.filter_by(playlist_id=playlist.id).all()
                if x.course and x.course.owner_id == user.id}
    affected = set()
    activated = deactivated = 0

    for course_id, course in owned_by_id.items():
        link = existing.get(course_id)
        should_be_active = course_id in selected_course_ids
        if should_be_active:
            if link:
                if not link.active:
                    link.active = True
                    activated += 1
                if not link.added_by:
                    link.added_by = user.id
            else:
                db.session.add(CoursePlaylist(course_id=course_id, playlist_id=playlist.id, added_by=user.id, active=True))
                activated += 1
            affected.add(course_id)
        elif link and link.active:
            link.active = False
            deactivated += 1
            affected.add(course_id)

    db.session.flush()
    auto_added = auto_removed = 0
    for course_id in affected:
        course = owned_by_id[course_id]
        a, r = reconcile_course_videos_from_playlists(course, user)
        auto_added += a
        auto_removed += r
    return activated, deactivated, auto_added, auto_removed


def create_qr_for_course_video(course: Course, video: Video, user: User, link: CourseVideo | None = None):
    link = link or CourseVideo.query.filter_by(course_id=course.id, video_id=video.id).first()
    if link and link.qr_id:
        existing = db.session.get(QrCode, link.qr_id)
        if existing and existing.active:
            # Luôn đồng bộ tên mã QR theo đúng tên video YouTube, giữ nguyên tiếng Việt có dấu.
            existing.title = (video.title or "Video")[:255]
            return existing, False
    existing = active_qr_for_course_video(course.id, video.id, user.id)
    if existing:
        if link and link.qr_id != existing.id:
            link.qr_id = existing.id
        existing.title = (video.title or "Video")[:255]
        return existing, False
    if not video_accessible_to_lecturer(video, user):
        raise ValueError("Video không thuộc kho học liệu được phép sử dụng của giảng viên này.")
    t0 = time.perf_counter()
    slug = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:12]
    qr = QrCode(owner_id=user.id, course_id=course.id, slug=slug, title=(video.title or "Video")[:255])
    db.session.add(qr)
    db.session.flush()
    db.session.add(QrTargetHistory(qr_id=qr.id, video_id=video.id, changed_by=user.id))
    if link:
        link.qr_id = qr.id
    db.session.flush()
    qr.processing_seconds = round(time.perf_counter() - t0, 4)
    record_research_qr_creation(course.id, user.id, "video", qr.id)
    return qr, True


def generate_branded_qr(qr: QrCode):
    """Tao QR thuong hieu theo mau chinh thuc cua nha truong.

    Mau chot: ma den - nen trang, muc sua loi H, logo Truong Cao dang
    Son La dat giua tren mot dia trang nho. URL van la URL QR dong,
    vi vay co the doi video dich ma khong doi hinh QR da phat hanh.
    """
    builder = qrcode.QRCode(
        version=None,
        error_correction=ERROR_CORRECT_H,
        box_size=int(current_app.config.get("QR_BOX_SIZE", 14)),
        border=int(current_app.config.get("QR_BORDER", 4)),
    )
    builder.add_data(qr_public_url(qr))
    builder.make(fit=True)
    img = builder.make_image(
        fill_color=current_app.config.get("QR_FILL_COLOR", "#000000"),
        back_color=current_app.config.get("QR_BACKGROUND_COLOR", "#FFFFFF"),
    ).convert("RGBA")

    logo_path = os.path.join(
        current_app.static_folder,
        current_app.config.get("BRAND_LOGO", "branding/logo_truong.png"),
    )
    if os.path.exists(logo_path):
        logo = Image.open(logo_path).convert("RGBA")
        alpha_bbox = logo.getchannel("A").getbbox()
        if alpha_bbox:
            logo = logo.crop(alpha_bbox)

        logo_ratio = float(current_app.config.get("QR_LOGO_RATIO", 0.23))
        logo_side = max(48, int(img.size[0] * logo_ratio))
        logo.thumbnail((logo_side, logo_side), Image.Resampling.LANCZOS)

        # Vong trang bao quanh logo giup mau trung tam ro rang va tang do on dinh khi quet.
        pad_ratio = float(current_app.config.get("QR_LOGO_WHITE_PAD_RATIO", 0.012))
        pad = max(6, int(img.size[0] * pad_ratio))
        badge_side = max(logo.width, logo.height) + pad * 2
        badge = Image.new("RGBA", (badge_side, badge_side), (255, 255, 255, 0))
        from PIL import ImageDraw
        draw = ImageDraw.Draw(badge)
        draw.ellipse((0, 0, badge_side - 1, badge_side - 1), fill=(255, 255, 255, 255))
        lx = (badge_side - logo.width) // 2
        ly = (badge_side - logo.height) // 2
        badge.alpha_composite(logo, (lx, ly))

        x = (img.width - badge.width) // 2
        y = (img.height - badge.height) // 2
        img.alpha_composite(badge, (x, y))

    return img


def qr_download_name(qr: QrCode) -> str:
    # Tên tệp QR = đúng tên video hoặc playlist, giữ nguyên tiếng Việt có dấu.
    if qr.is_playlist:
        source_title = qr.playlist.title if qr.playlist and qr.playlist.title else qr.title
    else:
        target = qr.current_target
        source_title = target.video.title if target and target.video and target.video.title else qr.title
    return f"{safe_filename(source_title, qr.slug)}.png"


def qr_zip_course_folder(qr: QrCode) -> str:
    """Tên thư mục trong ZIP theo môn học, tránh trùng và đường dẫn nguy hiểm.

    Giữ tiếng Việt có dấu; ID môn phân biệt những môn cùng tên.
    """
    if not qr.course:
        return "Chua_gan_mon_hoc"
    readable_name = safe_filename(qr.course.name or "Môn học", "Mon_hoc")[:125].strip(" .")
    return f"{readable_name} (MH{qr.course.id:06d})"


def qr_zip_entry_name(qr: QrCode, used_names: set[str]) -> str:
    """Đặt PNG trong thư mục môn; tên trùng được nối slug/ID thay vì ghi đè."""
    folder = qr_zip_course_folder(qr)
    filename = qr_download_name(qr)
    name = f"{folder}/{filename}"
    if name in used_names:
        stem, ext = os.path.splitext(filename)
        name = f"{folder}/{stem}_{qr.slug}{ext}"
    if name in used_names:
        stem, ext = os.path.splitext(filename)
        name = f"{folder}/{stem}_qr{qr.id}{ext}"
    used_names.add(name)
    return name


def normalized_catalog_name(value):
    return re.sub(r"\s+", " ", (value or "").strip())


def faculty_catalog_options(user=None):
    values = {normalized_catalog_name(c.faculty_name or c.unit_name)
              for c in Course.query.all()}
    values.update(normalized_catalog_name(u.faculty_name) for u in User.query.all())
    if user:
        values.add(normalized_catalog_name(user.faculty_name))
    return sorted((v for v in values if v), key=str.casefold)


def department_catalog_options(user=None):
    values = {normalized_catalog_name(c.department_name) for c in Course.query.all()}
    values.update(normalized_catalog_name(u.department_name) for u in User.query.all())
    if user:
        values.add(normalized_catalog_name(user.department_name))
    return sorted((v for v in values if v), key=str.casefold)


def catalog_admin_statistics():
    """Organization names are values in User/Course, not independent rows.

    Aggregate every stored value once per record, including inactive courses,
    so a merge never leaves a hidden old label that returns later.
    """
    catalog = {"faculty_name": {}, "department_name": {}}
    for profile in User.query.all():
        for field in catalog:
            value = normalized_catalog_name(getattr(profile, field))
            if not value:
                continue
            key = value.casefold()
            row = catalog[field].setdefault(key, {"value": value, "users": set(),
                                                   "courses": set(), "faculties": set()})
            row["users"].add(profile.id)
    for course in Course.query.all():
        for field in catalog:
            value = normalized_catalog_name((course.faculty_name or course.unit_name)
                                           if field == "faculty_name" else course.department_name)
            if not value:
                continue
            key = value.casefold()
            row = catalog[field].setdefault(key, {"value": value, "users": set(),
                                                   "courses": set(), "faculties": set()})
            row["courses"].add(course.id)
            if field == "department_name":
                faculty = normalized_catalog_name(course.faculty_name or course.unit_name)
                if faculty:
                    row["faculties"].add(faculty)
    out = {}
    for field, values in catalog.items():
        out[field] = sorted(({
            "value": row["value"], "users_count": len(row["users"]),
            "courses_count": len(row["courses"]),
            "faculties": sorted(row["faculties"], key=str.casefold),
        } for row in values.values()), key=lambda x: x["value"].casefold())
    return out


def apply_catalog_name_change(actor: User, field: str, old: str, new: str, *, remove=False):
    """Rename or merge a shared label, never delete dependent users/courses.

    Work on all records, not just active ones. Synchronize legacy unit_name.
    Caller commits as one transaction after successful update.
    """
    old_key = normalized_catalog_name(old).casefold()
    target = "" if remove else normalized_catalog_name(new)
    if field not in {"department_name", "faculty_name"} or not old_key or (not remove and not target) or len(target) > 255:
        raise ValueError("Tên khoa hoặc bộ môn không hợp lệ.")
    count_users = count_courses = 0
    for profile in User.query.all():
        current = getattr(profile, field) or ""
        if normalized_catalog_name(current).casefold() == old_key and current != target:
            audit_edit(actor, "user", profile.id, field, current, target)
            setattr(profile, field, target)
            count_users += 1
    for course in Course.query.all():
        current = ((course.faculty_name or course.unit_name) if field == "faculty_name"
                   else course.department_name) or ""
        if normalized_catalog_name(current).casefold() != old_key:
            continue
        if field == "faculty_name":
            if course.faculty_name != target:
                audit_edit(actor, "course", course.id, "faculty_name", course.faculty_name, target)
            if course.unit_name != target:
                audit_edit(actor, "course", course.id, "unit_name", course.unit_name, target)
            course.faculty_name = target
            course.unit_name = target
        else:
            if course.department_name != target:
                audit_edit(actor, "course", course.id, field, course.department_name, target)
            course.department_name = target
        count_courses += 1
    if not count_users and not count_courses:
        # Same-label update may have identical values: valid no-op if it exists.
        if not any(normalized_catalog_name(getattr(u, field)).casefold() == old_key
                   for u in User.query.all()) and not any(
            normalized_catalog_name((c.faculty_name or c.unit_name) if field == "faculty_name"
                                    else c.department_name).casefold() == old_key
            for c in Course.query.all()):
            raise ValueError("Tên cần chỉnh sửa không còn trong danh mục.")
    return count_users, count_courses


def register_routes(app):
    @app.errorhandler(403)
    def handle_forbidden(error):
        if request.path.startswith("/api/"):
            return jsonify({"error": "khong_co_quyen_truy_cap"}), 403
        if current_user():
            flash("Bạn không có quyền truy cập chức năng này.", "warning")
            return redirect(url_for("index"))
        return redirect(url_for("login", next=request.path))

    @app.errorhandler(404)
    def handle_not_found(error):
        if request.path.startswith("/api/"):
            return jsonify({"error": "khong_tim_thay_du_lieu"}), 404
        return render_template("http_error.html", title="Không tìm thấy trang", message="Trang hoặc dữ liệu bạn yêu cầu không tồn tại."), 404

    @app.errorhandler(500)
    def handle_unexpected_error(error):
        """Ghi nhật ký lỗi thật kèm người thao tác khi đã được định danh.

        Ngoại lệ không có phiên đăng nhập (ví dụ OAuth trước khi hoàn thành) để trống
        thông tin người dùng thay vì gán nhầm cho một GV/SV khác.
        """
        try:
            db.session.rollback()
            uid = session.get("user_id")
            user = db.session.get(User, uid) if uid else None
            is_student = session.get("participant_role") == "SV" and not user
            code = session.get("participant_code") if is_student else None
            class_code = session.get("participant_class_code") if is_student else None
            db.session.add(ErrorLog(
                module="viewer" if request.path.startswith("/q/") or request.path.startswith("/identify") else "system",
                action="Truy cập học liệu" if is_student else "Thao tác hệ thống",
                course_module="Hệ thống", message="Lỗi xử lý yêu cầu",
                details=safe_error_diagnostic(getattr(error, "original_exception", None) or error),
                reason="Hệ thống không xử lý được yêu cầu. Quản trị viên cần kiểm tra nhật ký và cấu hình máy chủ.",
                actor_user_id=(user.id if user else None),
                actor_email=(user.email if user else None),
                actor_student_code=(str(code)[:64] if code else None),
                actor_class_code=(str(class_code)[:64] if class_code else None),
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()
        if request.path.startswith("/api/"):
            return jsonify({"error": "loi_he_thong"}), 500
        return render_template("http_error.html", title="Có lỗi hệ thống",
                               message="Hệ thống gặp sự cố. Vui lòng thử lại sau."), 500

    @app.context_processor
    def inject_globals():
        endpoint = request.endpoint or ""
        section_map = {
            "youtube_page": "youtube", "youtube_sync": "youtube", "youtube_websub_subscribe": "youtube", "connect_another_youtube":"youtube", "disconnect_youtube_account":"youtube",
            "videos_page": "videos", "assign_videos_to_course": "videos", "assign_playlists_from_library": "videos",
            "courses_page": "courses", "add_class": "courses", "set_course_school_classes": "courses", "update_course_info": "courses",
            "assign_playlists_to_course": "courses", "delete_course_playlist": "courses",
            "create_course_qrs_bulk": "courses", "create_course_playlist_qrs_bulk": "courses", "download_course_qrs": "courses",
            "qr_page": "qr", "create_playlist_qr": "qr", "qr_retarget": "qr", "qr_retarget_playlist": "qr", "qr_png": "qr", "qr_download_all": "qr", "delete_all_qrs": "qr",
            "analytics": "analytics", "export_scans": "analytics", "export_watch": "analytics",
            "classes_page": "class_admin", "my_classes_page": "homeroom", "teaching_classes_page":"teaching_classes", "create_school_class": "class_admin", "assign_homeroom_teacher": "class_admin",
            "upload_class_students": "homeroom", "add_class_student": "homeroom", "change_student_status": "homeroom", "delete_class_student": "homeroom",
            "lecturers_page": "lecturers", "organization_catalog_page": "organization", "assign_lecturer_code_admin": "lecturers", "update_lecturer_professional_group": "lecturers", "delete_lecturer_account": "lecturers",
            "research_page": "research",
            "error_logs_page": "errors",
            "data_management": "data_admin",
            "update_display_name": "", "edit_student_name":"homeroom", "add_school_class_to_course":"courses", "rename_shared_catalog":"organization", "reset_lecturer_data": "lecturers", "profile_setup": "", "sync_wait": "",
            "backup_zip": "data_admin",
            "restore_backup": "data_admin",
        }
        return {
            "me": current_user(),
            "active_section": section_map.get(endpoint, ""),
            "heartbeat_seconds": current_app.config["HEARTBEAT_SECONDS"],
            "completion_threshold": current_app.config["COMPLETION_THRESHOLD"],
            "app_name": current_app.config["APP_NAME"],
            "app_tagline": current_app.config["APP_TAGLINE"],
            "school_name": current_app.config["SCHOOL_NAME"],
            "authors": current_app.config["AUTHORS"],
            "brand_logo": current_app.config["BRAND_LOGO"],
            "support_email": sorted(current_app.config["ADMIN_EMAILS"])[0] if current_app.config["ADMIN_EMAILS"] else "",
            "has_homeroom_classes": bool(current_user() and SchoolClass.query.filter_by(homeroom_teacher_id=current_user().id, active=True).first()),
        }

    @app.before_request
    def disable_automatic_research_measurement():
        if session.get("research_measurement_id") or session.get("research_measurement_nonce"):
            session.pop("research_measurement_id", None)
            session.pop("research_measurement_nonce", None)
        if request.path.startswith("/research/auto/") or request.endpoint in {
                "research_measurement_progress", "research_measurement_admin_reset", "research_pair_void"}:
            return jsonify(ok=False, active=False, pending=[],
                           message="Đã chuyển sang nhập số liệu đối chứng thủ công."), 410

    @app.before_request
    def require_complete_profile():
        """Yêu cầu kê khai thông tin một lần trước khi sử dụng chức năng nghiệp vụ."""
        if not session.get("user_id"):
            return None
        if (request.endpoint in {"static", "login", "auth_callback", "logout", "youtube_permission_needed",
                                 "privacy_policy", "health"}
                or (request.endpoint or "").startswith("websub_")):
            return None
        user = current_user()
        # Mọi phiên Google thực tế (có sub) chỉ được mở Web App sau khi OAuth
        # callback xác minh YouTube scope của CHÍNH lần cấp quyền đó.
        # Giữ tương thích tài khoản kiểm thử cục bộ chưa có google_sub.
        if user and user.google_sub and session.get("youtube_permission_verified_sub") != user.google_sub:
            return redirect(url_for("youtube_permission_needed"))
        # Trang khai báo hồ sơ phải truy cập được SAU KHI xác minh quyền
        # YouTube. Chỉ chặn những trang nghiệp vụ khác: tránh /profile/setup
        # tự chuyển hướng về chính nó vô hạn (ERR_TOO_MANY_REDIRECTS).
        if user and not user.profile_completed and request.endpoint != "profile_setup":
            return redirect(url_for("profile_setup"))
        return None

    @app.get("/health")
    def health():
        try:
            db.session.execute(text("SELECT 1"))
            return jsonify({"status": "ok", "database": "ok"})
        except Exception as exc:
            return jsonify({"status": "error", "detail": str(exc)}), 500

    @app.get("/privacy")
    def privacy_policy():
        return render_template("privacy.html")

    @app.get("/")
    def index():
        user = current_user()
        if not user:
            return render_template("landing.html")
        whole_system = user.role == "admin" and request.args.get("scope") == "all"
        videos = (db.session.query(Video.id).join(YouTubeChannel)
                  .filter(Video.uploader_channel_id == YouTubeChannel.channel_id).count()
                  if whole_system else visible_video_query(user).count())
        qrs = (QrCode.query.filter_by(active=True).count() if whole_system else
               QrCode.query.filter(managed_qr_scope(user.id), QrCode.active.is_(True)).count())
        courses = (Course.query.filter_by(active=True).count() if whole_system else
                   Course.query.filter_by(owner_id=user.id, active=True).count())
        scan_q = ScanLog.query.join(QrCode, ScanLog.qr_id == QrCode.id).filter(ScanLog.role == "SV")
        watch_q = WatchSession.query.join(QrCode, WatchSession.qr_id == QrCode.id).filter(WatchSession.role == "SV")
        if not whole_system:
            scan_q = scan_q.filter(managed_qr_scope(user.id))
            watch_q = watch_q.filter(managed_qr_scope(user.id))
        scans = scan_q.count()  # Mỗi ScanLog tính là một lần mở QR, không phụ thuộc trạng thái xem.
        successful_scans = scan_q.filter(ScanLog.success.is_(True)).count()
        watch = watch_q.count()  # Số phiên thực tế vẫn được giữ riêng để đối chứng.
        # Tỷ lệ hoàn thành dùng các cặp SV–video duy nhất, không dùng số phiên:
        # xem lại một đoạn ngắn sau khi hoàn thành không thể kéo giảm tỷ lệ.
        video_pairs = watch_q.filter(WatchSession.video_id.isnot(None)).with_entities(
            WatchSession.participant_code, WatchSession.video_id).distinct()
        total_video_pairs = video_pairs.count()
        # Cặp SV–video thuộc phạm vi GV được tính theo trạng thái tốt nhất,
        # kể cả khi SV hoàn thành chính video ấy qua QR khác.
        pairs_scope = video_pairs.subquery("accessible_student_videos")
        completed = db.session.query(pairs_scope.c.participant_code).filter(
            best_watch_completed_expr(
                pairs_scope.c.participant_code, pairs_scope.c.video_id,
                current_app.config["COMPLETION_THRESHOLD"],
            )).count()
        completion_rate = round(100 * completed / total_video_pairs, 1) if total_video_pairs else 0
        recent_scans = scan_q.order_by(ScanLog.scanned_at.desc()).limit(10).all()
        lecturer_count = User.query.filter(User.last_login_at.isnot(None)).count()
        class_count = (SchoolClass.query.filter_by(active=True).count() if whole_system else
                       SchoolClass.query.filter_by(active=True, homeroom_teacher_id=user.id).count())
        return render_template(
            "dashboard.html", videos=videos, courses=courses, qrs=qrs, scans=scans, watch=watch,
            successful_scans=successful_scans, completion_rate=completion_rate, recent_scans=recent_scans, lecturer_count=lecturer_count,
            class_count=class_count, whole_system=whole_system,
        )

    @app.get("/auth/youtube-permission")
    def youtube_permission_needed():
        """Hướng dẫn quay lại Google cấp quyền, không tạo vòng lặp tự động."""
        return render_template("youtube_permission_needed.html")

    @app.get("/auth/login")
    def login():
        if not current_app.config["GOOGLE_CLIENT_ID"]:
            flash("Chưa cấu hình GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET.", "danger")
            return redirect(url_for("index"))
        redirect_uri = f"{base_url()}/auth/callback"
        session.pop("youtube_permission_verified_sub", None)
        session["oauth_retry_attempt"] = 1 if request.args.get("retry") == "1" else 0
        session["after_login"] = safe_next(request.args.get("next")) or url_for("index")
        return oauth.google.authorize_redirect(
            redirect_uri,
            access_type="offline",
            prompt="consent",
            include_granted_scopes="true",
        )

    @app.get("/auth/callback")
    def auth_callback():
        # Chỉ gán email sau khi đã nhận userinfo từ Google qua token xác thực.
        # Trước bước này, không thể xác định một cách đáng tin cậy ai đăng nhập lỗi.
        verified_google_email = None
        # Quyền được xác minh lại ở callback; không thừa nhận phiên cũ.
        session.pop("youtube_permission_verified_sub", None)
        if request.args.get("error") == "access_denied":
            # GV chưa cấp quyền: trạng thái chưa hoàn tất xác thực, KHÔNG phải
            # lỗi tính năng hoặc lỗi máy chủ, nên không ghi FunctionalTestRun.
            session.pop("user_id", None)
            flash("Bạn chưa đồng ý cấp quyền truy cập YouTube. Hãy đăng nhập lại và chọn đầy đủ quyền để tiếp tục.", "warning")
            return redirect(url_for("youtube_permission_needed"))
        try:
            token = oauth.google.authorize_access_token()
            access_token = token.get("access_token")
            if not access_token:
                raise RuntimeError("Google không trả về access_token")
            profile = requests.get(
                "https://openidconnect.googleapis.com/v1/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=20,
            )
            profile.raise_for_status()
            info = profile.json()
            email = (info.get("email") or "").lower().strip()
            if not email:
                raise RuntimeError("Không đọc được email từ Google")
            verified_google_email = email[:255]
            google_sub = info.get("sub")
            if not google_sub:
                raise RuntimeError("Google không cung cấp định danh tài khoản hợp lệ.")
            # Không được mặc định token có quyền theo GOOGLE_SCOPES được yêu cầu.
            # Nếu token thiếu scope, đối chiếu trực tiếp với Google tokeninfo.
            token_scope = token.get("scope")
            if not token_scope:
                tokeninfo = requests.get(
                    "https://oauth2.googleapis.com/tokeninfo",
                    params={"access_token": access_token}, timeout=15,
                )
                tokeninfo.raise_for_status()
                token_scope = tokeninfo.json().get("scope", "")
            if not has_youtube_read_permission(token_scope):
                # Không tạo user, không sửa token cũ và không ghi ca không đạt.
                session.pop("user_id", None)
                flash("Bạn chưa cấp đủ quyền đọc kênh YouTube cho Web App. Vui lòng đăng nhập lại và chọn cấp quyền YouTube.", "warning")
                return redirect(url_for("youtube_permission_needed"))
            user = User.query.filter_by(email=email).first()
            if not user:
                role = "admin" if email in current_app.config["ADMIN_EMAILS"] else "lecturer"
                user = User(email=email, name=info.get("name") or email, google_sub=info.get("sub"), role=role)
                db.session.add(user)
                db.session.flush()
            else:
                # Họ tên hiển thị có thể được người dùng hiệu chỉnh trong Web App;
                # không ghi đè lại bằng tên hồ sơ Google ở những lần đăng nhập sau.
                if not (user.name or "").strip():
                    user.name = info.get("name") or email
                user.google_sub = info.get("sub") or user.google_sub
                # Quyền quản trị chỉ dựa trên ADMIN_EMAILS hiện hành. Mọi tài khoản
                # Google khác luôn là giảng viên, kể cả trước đây từng được cấu hình admin.
                user.role = "admin" if email in current_app.config["ADMIN_EMAILS"] else "lecturer"
            user.last_login_at = utcnow()

            account = OAuthAccount.query.filter_by(user_id=user.id).first()
            existing_refresh = None
            if account:
                try:
                    from security import decrypt_json
                    existing_refresh = decrypt_json(account.token_encrypted).get("refresh_token")
                except Exception:
                    existing_refresh = None
            if existing_refresh and not token.get("refresh_token"):
                token["refresh_token"] = existing_refresh
            if not account:
                account = OAuthAccount(user_id=user.id, provider="google", token_encrypted="")
                db.session.add(account)
            account.token_encrypted = encrypt_json(token)
            account.scopes = " ".join(token_scope) if isinstance(token_scope, (list, tuple)) else str(token_scope)
            record_functional_test(
                "AUTH_LOGIN", "Đăng nhập Google", True, owner_id=user.id,
                note=f"Đăng nhập thành công với vai trò {role_label(user.role)}."
            )
            db.session.commit()
            session["user_id"] = user.id
            session["youtube_permission_verified_sub"] = google_sub
            session.pop("oauth_retry_attempt", None)
            session.permanent = True
            session["yt_auto_sync_request"] = True
            # Mã GV được cấp sau khi xác nhận thông tin hồ sơ (cả Quản trị viên).
            # Cho vào hệ thống ngay. Đồng bộ theo từng yêu cầu nhỏ trong trình duyệt.
            flash(f"Đăng nhập thành công với vai trò {role_label(user.role)}.", "success")
            session.pop("after_login", None)
            if not user.profile_completed:
                return redirect(url_for("profile_setup"))
            if not user.lecturer_code:
                allocate_lecturer_code(user)
                db.session.commit()
            return redirect(url_for("index"))
        except Exception as exc:
            db.session.rollback()
            if explicitly_denied_by_user(exc, request.args.get("error")):
                # Chỉ lỗi từ chối OAuth có mã rõ ràng mới là hành động GV;
                # không che giấu lỗi state, mạng, token hoặc cấu hình thực sự.
                session.pop("user_id", None)
                flash("Bạn chưa cấp quyền truy cập YouTube. Hãy đăng nhập lại và đồng ý cấp quyền cho Web App.", "warning")
                return redirect(url_for("youtube_permission_needed"))
            # OAuth state là biện pháp phòng chống CSRF: tuyệt đối KHÔNG bỏ qua
            # kiểm tra state hoặc tự chấp nhận callback không khớp.
            error_text = str(exc)
            state_failed = "mismatching_state" in error_text.lower() or (
                "csrf warning" in error_text.lower() and "state" in error_text.lower())
            reason = login_failure_reason(exc)
            # Khi lỗi xảy ra trước userinfo, không gán tên hoặc email suy đoán.
            existing = User.query.filter_by(email=verified_google_email).first() if verified_google_email else None
            db.session.add(ErrorLog(
                module="oauth", action="Đăng nhập hệ thống", course_module="Hệ thống",
                actor_user_id=(existing.id if existing else None),
                actor_email=verified_google_email,
                message="Đăng nhập Google thất bại", reason=reason,
                details=safe_error_diagnostic(exc),
            ))
            record_functional_test(
                "AUTH_LOGIN", "Đăng nhập Google", False,
                owner_id=(existing.id if existing else None),
                note=f"Nguyên nhân: {reason}"
            )
            db.session.commit()
            if state_failed:
                # Tab cũ, nhấn đăng nhập nhiều lần hoặc cookie phiên thay đổi
                # làm state không còn khớp. Thử lại đúng MỘT lần, sau đó dừng.
                if not session.get("oauth_retry_attempt", 0) and "after_login" in session:
                    flash("Phiên xác thực Google đã thay đổi. Hệ thống sẽ khởi tạo lại đăng nhập an toàn một lần.", "warning")
                    return redirect(url_for("login", retry=1))
                session.pop("oauth_retry_attempt", None)
                flash("Phiên đăng nhập Google không khớp. Vui lòng đóng các tab đăng nhập cũ, bật cookie và thử lại bằng một tab duy nhất.", "danger")
            else:
                flash(f"Đăng nhập Google chưa thành công. Nguyên nhân có thể: {reason}", "danger")
            return redirect(url_for("index"))

    @app.route("/profile/setup", methods=["GET", "POST"])
    @login_required
    def profile_setup():
        user = current_user()
        if user.profile_completed:
            return redirect(url_for("index"))
        if request.method == "POST":
            fullname = re.sub(r"\s+", " ", (request.form.get("full_name") or "").strip())
            group = (request.form.get("professional_group") or "").strip()
            faculty = normalized_catalog_name(request.form.get("faculty_name"))
            department = normalized_catalog_name(request.form.get("department_name"))
            homeroom = request.form.get("is_homeroom") == "yes"
            class_name = re.sub(r"\s+", " ", (request.form.get("homeroom_class_name") or "").strip())
            class_id = request.form.get("homeroom_class_id", type=int)
            declared_raw = (request.form.get("declared_size") or "").strip()
            if (len(fullname) < 2 or len(fullname) > 255 or group not in {"it", "other"}
                    or not faculty or not department or len(faculty) > 255 or len(department) > 255):
                flash("Vui lòng nhập họ tên, nhóm chuyên môn, khoa và bộ môn sinh hoạt chuyên môn.", "warning")
                return render_template("profile_setup.html", me=user,
                    available_classes=SchoolClass.query.filter_by(active=True).order_by(SchoolClass.name).all(),
                    faculty_options=faculty_catalog_options(user),
                    department_options=department_catalog_options(user))
            existing = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404() if homeroom and class_id else None
            if homeroom:
                if (not existing and (not class_name or len(class_name) > 255)) or not declared_raw.isdigit() or not (1 <= int(declared_raw) <= 1000):
                    flash("Vui lòng chọn hoặc nhập tên lớp và sĩ số khai báo hợp lệ.", "warning")
                    return render_template("profile_setup.html", me=user,
                    available_classes=SchoolClass.query.filter_by(active=True).order_by(SchoolClass.name).all(),
                    faculty_options=faculty_catalog_options(user),
                    department_options=department_catalog_options(user))
                if existing and existing.homeroom_teacher_id not in (None, user.id):
                    flash("Lớp đã có GVCN. Quản trị viên cần bàn giao lớp trước khi bạn nhận chủ nhiệm.", "warning")
                    return render_template("profile_setup.html", me=user,
                    available_classes=SchoolClass.query.filter_by(active=True).order_by(SchoolClass.name).all(),
                    faculty_options=faculty_catalog_options(user),
                    department_options=department_catalog_options(user))
            try:
                user.name = fullname
                user.professional_group = group
                user.faculty_name = faculty
                user.department_name = department
                if homeroom:
                    if existing:
                        school_class = existing
                    else:
                        school_class, _ = create_or_find_school_class(class_name, user, int(declared_raw))
                    if school_class.homeroom_teacher_id not in (None, user.id):
                        raise ValueError("Lớp đã có giảng viên chủ nhiệm; không thể tự thay thế.")
                    if school_class.homeroom_teacher_id is None:
                        db.session.add(HomeroomChange(school_class_id=school_class.id,
                                                      new_teacher_id=user.id, changed_by=user.id,
                                                      effective_on=utcnow().date()))
                    school_class.homeroom_teacher_id = user.id
                    school_class.declared_size = int(declared_raw)
                allocate_lecturer_code(user)
                user.profile_completed = True
                db.session.commit()
                flash("Đã lưu thông tin giảng viên và cấp mã định danh tự động.", "success")
                return redirect(url_for("index"))
            except Exception as exc:
                db.session.rollback()
                flash(f"Không thể hoàn tất khai báo: {exc}", "danger")
        return render_template("profile_setup.html", me=user,
                    available_classes=SchoolClass.query.filter_by(active=True).order_by(SchoolClass.name).all(),
                    faculty_options=faculty_catalog_options(user),
                    department_options=department_catalog_options(user))

    @app.get("/auth/sync-wait")
    @login_required
    def sync_wait():
        # Liên kết cũ vẫn sử dụng được nhưng không ép người dùng chờ.
        return redirect(url_for("index"))

    @app.post("/auth/sync-run")
    @login_required
    def sync_run():
        # API tương thích cũ: chỉ khởi tạo hàng đợi, không đồng bộ 75 giây.
        user = current_user()
        if not user.profile_completed:
            return jsonify({"ok": False, "message": "Chưa hoàn tất hồ sơ giảng viên."}), 400
        if not YouTubeSyncJob.query.filter_by(user_id=user.id, status="running").first():
            start_incremental_sync(user)
        return jsonify(incremental_sync_state(user))

    @app.get("/youtube/sync/state")
    @login_required
    def youtube_sync_state():
        return jsonify(incremental_sync_state(current_user()))

    @app.post("/youtube/sync/start")
    @login_required
    def youtube_sync_start():
        user = current_user()
        if not user.profile_completed:
            return jsonify({"status": "error", "message": "Chưa hoàn tất hồ sơ."}), 400
        force = bool(session.pop("yt_sync_force", False))
        session.pop("yt_auto_sync_request", None)
        start_incremental_sync(user, force=force)
        return jsonify(incremental_sync_state(user))

    @app.post("/youtube/sync/step")
    @login_required
    def youtube_sync_step():
        user = current_user()
        before = YouTubeSyncJob.query.filter_by(user_id=user.id).first()
        was_running = bool(before and before.status == "running")
        try:
            result = step_incremental_sync(user)
            if was_running and result.get("status") == "done":
                # Những trường hợp thiếu/hết quyền API là việc cấp quyền của
                # tài khoản, không đánh giá thất bại chức năng của Web App.
                # Phải có mã phân loại của TẤT CẢ lỗi; trường hợp lẫn lỗi
                # cấu hình/mạng/xử lý nội bộ vẫn được ghi Không đạt.
                if only_permission_failures(result.get("failures", 0), result.get("failure_codes")):
                    result["authorization_required"] = True
                    result["message"] = (
                        "Chưa hoàn tất quyền truy cập một hoặc nhiều kênh YouTube. "
                        "Vui lòng đăng nhập lại, cấp đủ quyền hoặc kết nối lại tài khoản YouTube bổ sung. "
                        "Lượt này không được tính là lỗi chức năng Web App."
                    )
                    return jsonify(result)
                passed = result["failures"] == 0
                reasons = "; ".join(result.get("failure_reasons", [])[:3])
                record_functional_test("YT_SYNC", "Đồng bộ video YouTube", passed,
                    owner_id=user.id, note=(f"Video đã xác minh: {result['videos_found']}; "
                                            f"phần lỗi: {result['failures']}. "
                                            + (f"Nguyên nhân: {reasons}" if reasons else
                                               "Không có video phù hợp để đồng bộ." if result['videos_found'] == 0 else "")))
                db.session.commit()
            return jsonify(result)
        except Exception as exc:
            db.session.rollback()
            friendly = _friendly_sync_error(exc)
            if getattr(friendly, "code", None) in {"permission", "auth_expired"}:
                # Việc Google/YouTube từ chối quyền không phải lỗi tính toán
                # hay lỗi xử lý của Web App, tránh tăng số phép đo không đạt.
                return jsonify({
                    "status": "permission_required",
                    "authorization_required": True,
                    "message": (
                        "Tài khoản chưa cấp đủ quyền YouTube hoặc quyền đã hết hiệu lực. "
                        "Vui lòng đăng nhập lại và cấp quyền, hoặc kết nối lại kênh bổ sung."
                    )
                }), 409
            db.session.add(ErrorLog(module="youtube", action="Đồng bộ từng bước",
                course_module="Hệ thống", actor_user_id=user.id, actor_email=user.email,
                message="Một bước đồng bộ chưa hoàn tất", reason=str(friendly),
                details=safe_error_diagnostic(exc)))
            record_functional_test("YT_SYNC", "Đồng bộ video YouTube", False,
                owner_id=user.id, note=f"Lỗi xử lý đồng bộ: {friendly}")
            db.session.commit()
            return jsonify({"status": "error", "message":
                f"Chưa thực hiện được bước này. Nguyên nhân có thể: {friendly}. "
                "Dữ liệu đã lưu vẫn được giữ; có thể tiếp tục trong mục Kênh YouTube."}), 503

    @app.route("/profile/edit", methods=["GET", "POST"])
    @app.route("/admin/lecturers/<int:lecturer_id>/profile", methods=["GET", "POST"])
    @login_required
    def edit_profile(lecturer_id=None):
        actor = current_user()
        if lecturer_id is not None and actor.role != "admin":
            abort(403)
        target_id = actor.id if lecturer_id is None else lecturer_id
        own = target_id == actor.id
        saving = request.method == "POST"
        query = User.query.filter_by(id=target_id, profile_completed=True)
        if saving:
            if db.engine.dialect.name == "postgresql":
                db.session.execute(text("SELECT pg_advisory_xact_lock(48191272)"))
            query = query.with_for_update().populate_existing()
        person = query.first_or_404()
        course_query = Course.query.filter_by(owner_id=target_id, active=True).order_by(Course.id)
        if saving:
            course_query = course_query.with_for_update()
        courses = course_query.all()
        faculty = normalized_catalog_name(person.faculty_name)
        department = normalized_catalog_name(person.department_name)
        catalog = catalog_admin_statistics()
        faculties = [row["value"] for row in catalog["faculty_name"]]
        departments = {row["value"]: list(row["faculties"]) for row in catalog["department_name"]}
        for f, d in db.session.query(User.faculty_name, User.department_name):
            f, d = normalized_catalog_name(f), normalized_catalog_name(d)
            if d in departments and f and f not in departments[d]:
                departments[d].append(f)
        from itsdangerous import URLSafeSerializer
        signer = URLSafeSerializer(current_app.secret_key, salt="profile-edit-v1")
        snapshot = signer.dumps([actor.id, target_id, person.name, faculty, department,
                                  [[c.id, c.name, c.faculty_name, c.unit_name, c.department_name] for c in courses]])
        if saving:
            try:
                if request.form.get("snapshot") != snapshot:
                    raise ValueError("Thông tin đã thay đổi. Hãy kiểm tra lại trước khi lưu.")
                name = normalized_catalog_name(request.form.get("full_name")) if own else person.name
                if own and not 2 <= len(name) <= 255:
                    raise ValueError("Họ và tên cần có từ 2 đến 255 ký tự.")
                def canonical(key, values, previous):
                    adding = request.form.get(key) == "__new__"
                    raw = request.form.get("new_" + key if adding else key)
                    value = unicodedata.normalize("NFC", normalized_catalog_name(raw))
                    if not value and not previous and not adding:
                        return ""
                    if not value or len(value) > 255 or value == "__new__":
                        raise ValueError("Tên khoa hoặc bộ môn cần có từ 1 đến 255 ký tự hợp lệ.")
                    for choice in values:
                        if value.casefold() == unicodedata.normalize("NFC", choice).casefold():
                            return choice
                    if adding:
                        return value
                    raise ValueError("Tên đã chọn không còn trong danh mục. Vui lòng chọn lại hoặc nhập mới.")
                f = canonical("faculty_name", faculties, faculty)
                d = canonical("department_name", departments, department)
                scope = request.form.get("scope")
                ids = {str(c.id) for c in courses}
                chosen = set(request.form.getlist("course_ids"))
                if scope not in {"profile", "all", "selected"}:
                    raise ValueError("Vui lòng chọn phạm vi cập nhật.")
                if scope == "selected" and (not chosen or not chosen <= ids):
                    raise ValueError("Hãy chọn ít nhất một môn đang được giảng viên này quản lý.")
                if scope != "profile" and not (f and d):
                    raise ValueError("Cần chọn đủ khoa và bộ môn trước khi đồng bộ.")
                for field, value in (("name", name), ("faculty_name", f), ("department_name", d)):
                    before = getattr(person, field)
                    if (before or "") != value:
                        audit_edit(actor, "user", person.id, field, before, value)
                        setattr(person, field, value)
                count = 0
                for course in courses:
                    if scope == "profile" or (scope == "selected" and str(course.id) not in chosen):
                        continue
                    if (course.faculty_name, course.department_name, course.unit_name) == (f, d, f):
                        continue
                    for field, value in (("faculty_name", f), ("department_name", d), ("unit_name", f)):
                        audit_edit(actor, "course", course.id, field, getattr(course, field), value)
                        setattr(course, field, value)
                    count += 1
                db.session.commit()
                flash(f"Đã lưu hồ sơ. Đã cập nhật {count} môn học/mô đun.", "success")
            except ValueError as exc:
                db.session.rollback()
                flash(str(exc), "warning")
            except Exception:
                db.session.rollback()
                current_app.logger.exception("Profile update failed")
                flash("Không thể lưu hồ sơ. Các thay đổi đã được hoàn tác.", "danger")
            return redirect(url_for("edit_profile", lecturer_id=lecturer_id))
        history = []
        if actor.role == "admin":
            records = (db.session.query(EditHistory, User, Course)
                       .outerjoin(User, EditHistory.changed_by == User.id)
                       .outerjoin(Course, and_(EditHistory.entity_kind == "course", Course.id == EditHistory.entity_id))
                       .filter(or_(and_(EditHistory.entity_kind == "user", EditHistory.entity_id == person.id,
                                        EditHistory.field.in_(["name", "faculty_name", "department_name"])),
                                   and_(Course.owner_id == person.id,
                                        EditHistory.field.in_(["faculty_name", "department_name"]))))
                       .order_by(EditHistory.id.desc()).limit(50).all())
            for entry, editor, course in records:
                when = entry.changed_at
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                history.append((when.astimezone(timezone(timedelta(hours=7))).strftime("%d/%m/%Y %H:%M"),
                                (editor.name or editor.email) if editor else "—",
                                course.name if course else "Hồ sơ", entry))
        homerooms = SchoolClass.query.filter_by(active=True, homeroom_teacher_id=target_id).order_by(SchoolClass.name).all()
        return render_template("edit_profile.html", person=person, own=own, courses=courses,
                               faculties=faculties, departments=departments, faculty=faculty, department=department,
                               homerooms=homerooms, snapshot=snapshot, history=history)

    @app.post("/profile/display-name")
    @login_required
    def update_display_name():
        user = current_user()
        display_name = re.sub(r"\s+", " ", (request.form.get("display_name") or "").strip())
        if len(display_name) < 2:
            flash("Vui lòng nhập họ và tên đầy đủ để hiển thị trên hệ thống.", "warning")
            return redirect(url_for("index"))
        audit_edit(user, "user", user.id, "name", user.name, display_name[:255])
        user.name = display_name[:255]
        db.session.commit()
        flash("Đã cập nhật họ tên hiển thị.", "success")
        return redirect(url_for("index"))

    @app.get("/auth/logout")
    def logout():
        session.clear()
        return redirect(url_for("index"))

    @app.get("/youtube")
    @login_required
    def youtube_page():
        user = current_user()
        channels = YouTubeChannel.query.filter_by(user_id=user.id).all()
        channel_ids = [c.id for c in channels]
        hub_events = HubEvent.query.filter(HubEvent.channel_id.in_(channel_ids)).order_by(HubEvent.received_at.desc()).limit(20).all() if channel_ids else []
        channel_video_counts = {}
        for channel in channels:
            ids = {video.id for video in channel.videos if video_is_usable(video)}
            for pl in channel.playlists:
                ids.update(link.video_id for link in pl.video_links if video_is_usable(link.video))
            channel_video_counts[channel.id] = len(ids)
        return render_template("youtube.html", channels=channels, hub_events=hub_events,
                               channel_video_counts=channel_video_counts,
                               sync_state=incremental_sync_state(user),
                               extra_accounts=ConnectedGoogleAccount.query.filter_by(user_id=user.id).all())

    @app.post("/youtube/sync")
    @login_required
    def youtube_sync():
        # Nút Đồng bộ lại chỉ kích hoạt hàng đợi trên trình duyệt, không giữ
        # HTTP request cho đến khi đồng bộ tất cả playlist.
        session["yt_auto_sync_request"] = True
        session["yt_sync_force"] = True
        flash("Đã yêu cầu đồng bộ học liệu theo từng phần. Bạn có thể tiếp tục sử dụng Web App.", "info")
        return redirect(url_for("youtube_page"))

    @app.get("/youtube/connect-another")
    @login_required
    def connect_another_youtube():
        """Kết nối YouTube của tài khoản Google khác, vẫn giữ phiên GV hiện tại."""
        session["extra_youtube_owner_id"] = current_user().id
        return oauth.google_additional.authorize_redirect(
            f"{base_url()}/youtube/connect-callback",
            access_type="offline", prompt="select_account consent",
            include_granted_scopes="true",
        )

    @app.get("/youtube/connect-callback")
    @login_required
    def connect_youtube_callback():
        user = current_user()
        if session.pop("extra_youtube_owner_id", None) != user.id:
            flash("Phiên kết nối YouTube đã hết hạn. Vui lòng thử lại.", "warning")
            return redirect(url_for("youtube_page"))
        try:
            token = oauth.google_additional.authorize_access_token()
            r = requests.get("https://openidconnect.googleapis.com/v1/userinfo",
                             headers={"Authorization": f"Bearer {token['access_token']}"}, timeout=20)
            r.raise_for_status()
            info = r.json()
            sub = info.get("sub")
            email = (info.get("email") or "").strip().lower()
            if not sub or not email:
                raise ValueError("Google không cung cấp danh tính tài khoản kết nối.")
            primary_user = User.query.filter_by(google_sub=sub).first()
            if primary_user and primary_user.id != user.id:
                raise ValueError("Tài khoản Google này đã là tài khoản đăng nhập chính của giảng viên khác.")
            existing = ConnectedGoogleAccount.query.filter_by(google_sub=sub).first()
            if existing and existing.user_id != user.id:
                raise ValueError("Tài khoản YouTube này đã liên kết với giảng viên khác.")
            if primary_user and primary_user.id == user.id:
                flash("Đây là tài khoản Google đang dùng để đăng nhập; kênh đã được quản lý ở kết nối chính.", "info")
                return redirect(url_for("youtube_page"))
            if not existing:
                existing = ConnectedGoogleAccount(user_id=user.id, google_sub=sub, email=email, token_encrypted="")
                db.session.add(existing)
            old_refresh = None
            if existing.token_encrypted:
                try:
                    old_refresh = decrypt_json(existing.token_encrypted).get("refresh_token")
                except Exception:
                    pass
            if old_refresh and not token.get("refresh_token"):
                token["refresh_token"] = old_refresh
            existing.token_encrypted = encrypt_json(token)
            existing.scopes = token.get("scope") or current_app.config["GOOGLE_SCOPES"]
            db.session.commit()
            flash(f"Đã kết nối tài khoản YouTube bổ sung {email}. Bấm Đồng bộ lại để tải học liệu.", "success")
        except Exception as exc:
            db.session.rollback()
            reason = login_failure_reason(exc)
            db.session.add(ErrorLog(
                module="oauth", action="Kết nối tài khoản YouTube bổ sung", course_module="Hệ thống",
                actor_user_id=user.id, actor_email=user.email,
                message="Kết nối kênh YouTube bổ sung thất bại", reason=reason,
                details=safe_error_diagnostic(exc)))
            db.session.commit()
            flash(f"Không thể kết nối thêm kênh YouTube. Nguyên nhân có thể: {reason}", "danger")
        return redirect(url_for("youtube_page"))

    @app.post("/youtube/disconnect/<int:connection_id>")
    @login_required
    def disconnect_youtube_account(connection_id):
        user = current_user()
        conn = db.session.get(ConnectedGoogleAccount, connection_id) or abort(404)
        if conn.user_id != user.id:
            abort(403)
        # Để bảo toàn học liệu, QR và thống kê, chỉ ngắt token; các video đã lưu vẫn giữ.
        for channel in YouTubeChannel.query.filter_by(user_id=user.id, connected_account_id=conn.id).all():
            channel.connected_account_id = None
        db.session.delete(conn)
        db.session.commit()
        flash("Đã ngắt liên kết tài khoản YouTube bổ sung. Dữ liệu video và QR cũ vẫn được giữ.", "success")
        return redirect(url_for("youtube_page"))

    @app.post("/youtube/websub/<int:channel_pk>/subscribe")
    @login_required
    def youtube_websub_subscribe(channel_pk):
        channel = db.session.get(YouTubeChannel, channel_pk) or abort(404)
        user = current_user()
        if user.role != "admin" and channel.user_id != user.id:
            abort(403)
        try:
            subscribe_channel(channel)
            flash("Đã kích hoạt cập nhật tự động cho kênh YouTube. Hệ thống đang chờ xác nhận kết nối.", "success")
        except Exception as exc:
            db.session.rollback()
            reason = str(_friendly_sync_error(exc))
            db.session.add(ErrorLog(
                module="youtube", action="Kích hoạt cập nhật YouTube", course_module="Hệ thống",
                actor_user_id=user.id, actor_email=user.email,
                message="Kích hoạt cập nhật tự động thất bại", reason=reason,
                details=safe_error_diagnostic(exc)))
            db.session.commit()
            flash(f"Chưa thể kích hoạt cập nhật tự động. Nguyên nhân có thể: {reason}", "danger")
        return redirect(url_for("youtube_page"))

    @app.route("/websub/callback/<channel_youtube_id>/<secret>", methods=["GET", "POST"])
    @csrf.exempt
    def websub_callback(channel_youtube_id, secret):
        channel = YouTubeChannel.query.filter_by(channel_id=channel_youtube_id).first_or_404()
        if request.method == "GET":
            challenge = verify_callback(channel, secret, request.args)
            if challenge is None:
                abort(404)
            return Response(challenge, mimetype="text/plain")

        sub = HubSubscription.query.filter_by(channel_id=channel.id, callback_secret=secret).first()
        if not sub:
            abort(404)
        evt = parse_notification(channel, request.data)
        if evt.youtube_video_id:
            try:
                sync_video_ids(channel.user, channel, [evt.youtube_video_id])
                evt.processed = True
                db.session.commit()
            except Exception as exc:
                db.session.rollback()
                db.session.add(ErrorLog(
                    module="websub", action="Tác vụ tự động – cập nhật video", course_module="Hệ thống",
                    actor_user_id=channel.user_id,
                    actor_email=(channel.user.email if channel.user else None),
                    message="Nhận thông báo cập nhật nhưng đồng bộ video lỗi",
                    reason=str(_friendly_sync_error(exc)), details=safe_error_diagnostic(exc)))
                db.session.commit()
        return "", 204

    @app.get("/videos")
    @login_required
    def videos_page():
        user = current_user()

        # --- Bộ lọc video ---
        status = request.args.get("status", "").strip()
        assignment = request.args.get("assignment", "").strip()
        search = request.args.get("q", "").strip()[:150]
        playlist_filter_id = request.args.get("playlist_id", type=int)
        # Danh sách, số trang và xử lý hàng loạt PHẢI dùng cùng bộ lọc.
        q = filtered_library_video_query(user, search, status, assignment, playlist_filter_id)
        available_playlists = visible_playlist_query(user).order_by(Playlist.title).all()
        video_total = q.count()
        video_pages = max(1, (video_total + 4) // 5)
        video_page = min(max(1, request.args.get("v_page", 1, type=int)), video_pages)
        videos = q.order_by(Video.published_at.desc().nullslast(), Video.id.desc()).offset((video_page-1)*5).limit(5).all()

        # --- Bộ lọc playlist ---
        playlist_search = request.args.get("p_q", "").strip()[:150]
        playlist_assignment = request.args.get("p_assignment", "").strip()
        # Sử dụng CHUNG phạm vi này với thao tác hàng loạt, không chỉ 5 dòng/trang.
        pq = filtered_library_playlist_query(user, playlist_search, playlist_assignment)
        # Playlist cũ vẫn xuất hiện khi đã gán môn để xử lý QR và lịch sử.
        playlist_total = pq.count()
        playlist_pages = max(1, (playlist_total + 4) // 5)
        playlist_page = min(max(1, request.args.get("p_page", 1, type=int)), playlist_pages)
        playlists = pq.order_by(Playlist.is_available.desc(), Playlist.title).offset((playlist_page-1)*5).limit(5).all()

        courses = Course.query.filter_by(owner_id=user.id, active=True).order_by(Course.name).all()
        # Đếm mọi video độc lập đã gán môn, KHÔNG phụ thuộc trang hay bộ lọc hiện tại.
        # Cùng phạm vi với lệnh "Tạo QR cho video đã gán môn".
        all_independent_video_ids = filtered_library_video_query(user).with_entities(Video.id)
        course_assigned_video_counts = {
            int(cid): int(total) for cid, total in db.session.query(
                CourseVideo.course_id, func.count(CourseVideo.video_id)
            ).filter(
                CourseVideo.course_id.in_([c.id for c in courses]),
                CourseVideo.video_id.in_(all_independent_video_ids),
            ).group_by(CourseVideo.course_id).all()
        }
        course_qr_counts = {int(course_id): int(amount) for course_id, amount in
            db.session.query(QrCode.course_id, func.count(QrCode.id)).filter(
                managed_qr_scope(user.id), QrCode.active.is_(True), QrCode.course_id.isnot(None)
            ).group_by(QrCode.course_id).all()}
        # Nút "Bỏ lọc" chỉ đưa danh sách tương ứng về mặc định;
        # không xoá bộ lọc/phân trang đang dùng của danh sách còn lại.
        current_filter_args = {
            key: value for key, value in request.args.items()
            if key in {"q", "status", "assignment", "playlist_id", "v_page",
                       "p_q", "p_assignment", "p_page"} and value
        }
        playlist_reset_url = url_for(
            "videos_page", **{key: value for key, value in current_filter_args.items()
                              if key not in {"p_q", "p_assignment", "p_page"}}) + "#playlists"
        video_reset_url = url_for(
            "videos_page", **{key: value for key, value in current_filter_args.items()
                              if key not in {"q", "status", "assignment", "playlist_id", "v_page"}}) + "#videos"
        response = current_app.make_response(render_template(
            "videos.html",
            playlist_reset_url=playlist_reset_url, video_reset_url=video_reset_url,
            videos=videos,
            status=status,
            assignment=assignment,
            search=search,
            playlist_filter_id=playlist_filter_id,
            playlists=playlists,
            available_playlists=available_playlists,
            playlist_search=playlist_search,
            playlist_assignment=playlist_assignment,
            video_page=video_page, video_pages=video_pages, video_total=video_total,
            playlist_page=playlist_page, playlist_pages=playlist_pages, playlist_total=playlist_total,
            library_args=request.args.to_dict(flat=True),
            library_return_query=request.query_string.decode("utf-8"),
            retarget_videos=visible_video_query(user).filter(
                Video.is_available.is_(True), Video.privacy_status != "private",
                Video.embeddable.isnot(False)).order_by(Video.title).all(),
            replacement_playlists=available_playlists,
            courses=courses,
            course_assigned_video_counts=course_assigned_video_counts,
            course_qr_counts=course_qr_counts,
        ))
        # Không dùng HTML cũ trong cache sau khi đổi phân loại playlist/QR.
        # Đặc biệt cần áp dụng lại bộ lọc "Chưa gán" khi bấm Lọc playlist.
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        return response

    @app.post("/videos/assign-course")
    @login_required
    def assign_videos_to_course():
        """Gán môn cho video tích xuyên trang + môn chọn ở cột Mã QR của trang này.

        Nếu dòng có môn QR riêng, môn này được ưu tiên và thay thế môn cũ.
        Không tự tạo/hủy QR; kiểm tra ID, phân trang và quyền trên máy chủ.
        """
        user = current_user()
        selected_ids = selected_filtered_library_video_ids(user, request.form)
        raw_row_assignments = request.form.getlist("qr_course_assignments")
        # Trong quá trình cập nhật bộ nhớ JS cũ, cùng một dòng có thể được gửi
        # hai lần (input form-associated và input được JS cũ thêm ở submit).
        # Chấp nhận bản sao giống hệt, nhưng vẫn từ chối môn mâu thuẫn.
        if len(raw_row_assignments) > 10:
            abort(400)
        # Không cho gửi ID ngẫu nhiên ngoài đúng 5 dòng đang hiển thị.
        args = dict(parse_qsl((request.form.get("return_query") or "")[:1200], keep_blank_values=True))
        try:
            video_page = max(1, int(args.get("v_page", "1")))
        except (TypeError, ValueError):
            abort(400)
        current_page_ids = {
            v.id for v in filtered_library_video_query(
                user, (request.form.get("q") or "").strip()[:150],
                (request.form.get("status") or "").strip(),
                (request.form.get("assignment") or "").strip(),
            ).order_by(
                Video.published_at.desc().nullslast(), Video.id.desc()
            ).offset((video_page - 1) * 5).limit(5).all()
        }
        row_course_ids = {}
        for raw in raw_row_assignments:
            video_part, sep, course_part = str(raw).partition(":")
            if not sep or not video_part.isascii() or not video_part.isdigit() or (
                not course_part.isascii() or not course_part.isdigit()
            ):
                abort(400)
            video_id, row_course_id = int(video_part), int(course_part)
            if video_id not in current_page_ids or row_course_id <= 0:
                abort(400)
            if video_id in row_course_ids and row_course_ids[video_id] != row_course_id:
                abort(400)
            row_course_ids[video_id] = row_course_id
        if len(row_course_ids) > 5:
            abort(400)

        selected_course_id = request.form.get("course_id", type=int)
        selected_course = db.session.get(Course, selected_course_id) if selected_course_id else None
        if selected_ids and (
            not selected_course or not selected_course.active or
            not course_owned_by_user(selected_course, user)
        ):
            flash("Hãy chọn môn học/mô đun phía trên để gán cho các video đã tích.", "warning")
            return redirect(videos_library_return("videos", request.form.get("return_query", "")))
        if not selected_ids and not row_course_ids:
            flash("Hãy tích video hoặc chọn môn tại cột Mã QR của từng video để gán.", "warning")
            return redirect(videos_library_return("videos", request.form.get("return_query", "")))

        allowed_courses = {
            course.id: course for course in Course.query.filter_by(owner_id=user.id, active=True).all()
        }
        if any(cid not in allowed_courses for cid in row_course_ids.values()):
            abort(403)
        # Môn tại cột QR của một dòng được ƯU TIÊN hơn môn chung phía trên.
        # Nếu video được tích chọn nhưng có môn QR riêng, chỉ gán môn QR đó.
        target_by_video = {
            int(video_id): selected_course.id for video_id in selected_ids
        } if selected_course else {}
        target_by_video.update(row_course_ids)
        videos_by_id = {
            v.id: v for v in filtered_library_video_query(user).filter(
                Video.id.in_(list(target_by_video))
            ).all()
        }
        if len(videos_by_id) != len(target_by_video):
            abort(403)

        # Khi một dòng chọn môn QR riêng: THAY THẾ môn đã gán trước đó.
        # Chỉ bỏ liên kết thuộc môn mà giảng viên này quản lý; không xóa QR đã
        # phát hành, không tác động video/playlist hay liên kết của GV khác.
        removed = 0
        for video_id, desired_course_id in sorted(row_course_ids.items()):
            previous_links = (
                CourseVideo.query.join(Course, CourseVideo.course_id == Course.id)
                .filter(
                    CourseVideo.video_id == video_id,
                    Course.owner_id == user.id,
                    CourseVideo.course_id != desired_course_id,
                ).all()
            )
            for link in previous_links:
                db.session.delete(link)
                removed += 1
        db.session.flush()

        created = skipped = 0
        for video_id, course_id in sorted(target_by_video.items()):
            _, was_created = ensure_course_video_link(
                allowed_courses[course_id], videos_by_id[video_id], user
            )
            if was_created:
                created += 1
            else:
                skipped += 1
        record_functional_test(
            "ASSIGN_COURSE", "Gán video vào môn học/ mô đun", True, owner_id=user.id,
            note=(f"Video tích chọn: {len(selected_ids)}; video chọn môn ở cột QR: "
                  f"{len(row_course_ids)}; liên kết cũ được thay thế {removed}; "
                  f"gán mới {created}; đã có {skipped}."),
        )
        db.session.commit()
        flash(
            f"Đã gán mới {created} liên kết video–môn học/mô đun; "
            f"thay thế {removed} liên kết môn cũ; {skipped} liên kết đã có. "
            f"Đã nhận môn chọn riêng tại {len(row_course_ids)} dòng Mã QR.",
            "success",
        )
        return redirect(videos_library_return_after_assignment("videos", request.form.get("return_query", "")))

    @app.post("/playlists/assign-course")
    @login_required
    def assign_playlists_from_library():
        """Gán playlist ngay tại Kho video học liệu để giảm thao tác cho giảng viên."""
        user = current_user()
        course_id = request.form.get("course_id", type=int)
        playlist_ids = [int(x) for x in request.form.getlist("playlist_ids") if str(x).isdigit()]
        course = db.session.get(Course, course_id) if course_id else None
        if not course or not course.active or not course_owned_by_user(course, user):
            abort(403)
        if not playlist_ids:
            flash("Vui lòng chọn ít nhất một playlist để gán vào môn học/ mô đun.", "warning")
            return redirect(url_for("videos_page"))

        allowed = {p.id: p for p in visible_playlist_query(user).filter(Playlist.id.in_(playlist_ids)).all()}
        created = 0
        skipped = 0
        for playlist_id in playlist_ids:
            playlist = allowed.get(playlist_id)
            if not playlist:
                continue
            _, was_created = ensure_course_playlist_link(course, playlist, user)
            if was_created:
                created += 1
            else:
                skipped += 1
        auto_added, auto_removed = reconcile_course_videos_from_playlists(course, user)
        record_functional_test(
            "ASSIGN_PLAYLIST", "Gán playlist vào môn học/ mô đun", bool(created or skipped), owner_id=user.id,
            note=f"Kho học liệu → {course.name}; playlist mới/khôi phục {created}; đã có {skipped}; video tự gán {auto_added}; video tự bỏ {auto_removed}."
        )
        db.session.commit()
        flash(
            f"Đã cập nhật playlist cho môn học/ mô đun “{course.name}”. Hệ thống tự gán thêm {auto_added} video thuộc playlist; không cần chọn lại từng video.",
            "success",
        )
        return redirect(url_for("videos_page") + "#playlists")

    @app.post("/playlists/bulk-assign-filtered")
    @login_required
    def bulk_assign_filtered_library_playlists():
        """Gán THÊM một môn vào tất cả playlist khớp bộ lọc đã áp dụng.

        ID playlist được tính lại trên máy chủ với quyền GV hiện tại, không nhận
        danh sách ID từ trình duyệt; không hủy các môn đã gán cho playlist.
        """
        user = current_user()
        course = db.session.get(Course, request.form.get("course_id", type=int))
        if not course or not course.active or not course_owned_by_user(course, user):
            abort(403)
        playlist_search = request.form.get("p_q", "").strip()[:150]
        playlist_assignment = request.form.get("p_assignment", "").strip()
        if playlist_assignment not in {"", "assigned", "unassigned"}:
            abort(400)
        redirect_to = videos_library_return_with_bulk_course(request.form.get("return_query", ""), course.id)
        # Lựa chọn ở ô tiêu đề áp dụng cho TOÀN BỘ các trang.
        # all: mọi playlist đúng bộ lọc, trừ danh sách bỏ tích.
        # none: bỏ tất cả, chỉ xử lý danh sách tích lại (có thể ở trang khác).
        selection_mode = request.form.get("playlist_selection_mode", "none")
        if selection_mode not in {"all", "none"}:
            abort(400)
        list_name = ("excluded_playlist_ids" if selection_mode == "all"
                     else "selected_playlist_ids")
        raw_ids = request.form.getlist(list_name) if hasattr(request.form, "getlist") else []
        if len(raw_ids) > 2000 or any(not str(value).isascii() or not str(value).isdigit() or int(value) <= 0 for value in raw_ids):
            abort(400)
        override_ids = {int(value) for value in raw_ids}
        all_candidates = filtered_library_playlist_query(user, playlist_search, playlist_assignment).all()
        candidates = [playlist for playlist in all_candidates
                      if ((playlist.id not in override_ids) if selection_mode == "all"
                          else (playlist.id in override_ids))]
        if not candidates:
            flash("Không có playlist nào được chọn để gán cho môn học/mô đun.", "warning")
            return redirect(redirect_to)
        created = already = skipped = 0
        started = time.perf_counter()
        for playlist in candidates:
            # Không tạo liên kết mới tới playlist đã gỡ/hỏng trên YouTube.
            if not playlist.is_available:
                skipped += 1
                continue
            _, was_created = ensure_course_playlist_link(course, playlist, user)
            if was_created:
                created += 1
            else:
                already += 1
        if created:
            auto_added, auto_removed = reconcile_course_videos_from_playlists(course, user)
        else:
            auto_added = auto_removed = 0
        record_functional_test(
            "ASSIGN_PLAYLIST_FILTERED_BULK", "Gán playlist đã chọn theo bộ lọc", bool(created or already),
            owner_id=user.id,
            note=(f"Môn: {course.name}; bộ lọc: {playlist_search!r}/{playlist_assignment or 'tất cả'}; "
                  f"khớp {len(all_candidates)}; được chọn {len(candidates)}; bỏ chọn {len(all_candidates)-len(candidates)}; "
                  f"gán mới/khôi phục {created}; đã gán {already}; "
                  f"không khả dụng {skipped}; tự thêm video {auto_added}; tự bỏ video {auto_removed}."),
        )
        db.session.commit()
        if created or already:
            return redirect(videos_library_return_after_assignment("playlists", request.form.get("return_query", "")))
        return redirect(redirect_to)

    @app.post("/playlists/unassign-course/<scope>")
    @login_required
    def bulk_unassign_library_playlists(scope):
        user = current_user()
        if scope not in {"selected", "all"}:
            abort(404)
        owned_courses = {c.id: c for c in Course.query.filter_by(owner_id=user.id, active=True).all()}
        query = CoursePlaylist.query.filter(CoursePlaylist.course_id.in_(owned_courses),
                                            CoursePlaylist.active.is_(True))
        if scope == "selected":
            mode = request.form.get("playlist_selection_mode", "none")
            if mode not in {"all", "none"}:
                abort(400)
            raw = request.form.getlist("excluded_playlist_ids" if mode == "all" else "selected_playlist_ids")
            if len(raw) > 2000 or any(not x.isascii() or not x.isdigit() or int(x) <= 0 for x in raw):
                abort(400)
            ids = {int(x) for x in raw}
            assignment = request.form.get("p_assignment", "").strip()
            if assignment not in {"", "assigned", "unassigned"}:
                abort(400)
            candidates = filtered_library_playlist_query(
                user, request.form.get("p_q", "").strip()[:150], assignment
            ).with_entities(Playlist.id).all()
            chosen = [pid for (pid,) in candidates if (pid not in ids if mode == "all" else pid in ids)]
            if not chosen:
                flash("Hãy tích chọn playlist cần bỏ gán.", "warning")
                return redirect(videos_library_return("playlists", request.form.get("return_query", "")))
            query = query.filter(CoursePlaylist.playlist_id.in_(chosen))
        links = query.all()
        for link in links:
            link.active = False
        db.session.flush()
        for cid in {link.course_id for link in links}:
            reconcile_course_videos_from_playlists(owned_courses[cid], user)
        count = len(links)
        db.session.commit()
        return redirect(videos_library_return_after_assignment("playlists", request.form.get("return_query", "")))

    @app.post("/videos/unassign-course/<scope>")
    @login_required
    def bulk_unassign_library_videos(scope):
        user = current_user()
        if scope not in {"selected", "all"}:
            abort(404)
        owned_courses = {c.id: c for c in Course.query.filter_by(owner_id=user.id, active=True).all()}
        # Danh sách video độc lập: không bỏ các liên kết do playlist quản lý.
        ids = (selected_filtered_library_video_ids(user, request.form) if scope == "selected"
               else filtered_library_video_query(user).with_entities(Video.id))
        if scope == "selected" and not ids:
            flash("Hãy tích chọn video cần bỏ gán.", "warning")
            return redirect(videos_library_return("videos", request.form.get("return_query", "")))
        query = CourseVideo.query.filter(CourseVideo.course_id.in_(owned_courses),
                                         CourseVideo.video_id.in_(ids))
        links = query.all()
        for link in links:
            db.session.delete(link)
        count = len(links)
        db.session.commit()
        return redirect(videos_library_return_after_assignment("videos", request.form.get("return_query", "")))

    @app.post("/playlists/bulk-create-course-qrs")
    @login_required
    def bulk_create_playlist_qrs_from_library():
        """Tạo QR cho TẤT CẢ playlist đã gán MH/MĐ của giảng viên.

        Không phụ thuộc ô tích, môn đang chọn, tìm kiếm hay trang. Một QR
        duy nhất cho từng cặp playlist–môn; mã cũ được giữ nguyên.
        """
        user = current_user()
        allowed_ids = visible_playlist_query(user).with_entities(Playlist.id)
        links = (
            CoursePlaylist.query
            .join(Course, Course.id == CoursePlaylist.course_id)
            .filter(
                Course.owner_id == user.id,
                Course.active.is_(True),
                CoursePlaylist.active.is_(True),
                CoursePlaylist.playlist_id.in_(allowed_ids),
            )
            .order_by(CoursePlaylist.id)
            .limit(501)
            .all()
        )
        redirect_to = videos_library_return(
            "playlists", request.form.get("return_query", ""))
        if not links:
            flash(
                "Chưa có playlist nào được gán môn học/mô đun để tạo QR. "
                "Hãy gán môn cho playlist trước.", "warning")
            return redirect(redirect_to)
        if len(links) > 500:
            flash(
                "Có trên 500 liên kết playlist–môn. Hãy liên hệ quản trị viên "
                "để xử lý theo đợt.", "warning")
            return redirect(redirect_to)

        playlist_ids = [link.playlist_id for link in links]
        playable_ids = {
            row[0] for row in (
                db.session.query(PlaylistVideo.playlist_id)
                .join(Video, Video.id == PlaylistVideo.video_id)
                .filter(
                    PlaylistVideo.playlist_id.in_(playlist_ids),
                    Video.is_available.is_(True),
                    or_(Video.privacy_status.is_(None),
                        Video.privacy_status != "private"),
                    Video.embeddable.isnot(False),
                ).distinct().all()
            )
        }
        created = existing = skipped = 0
        started = time.perf_counter()
        total_processing = 0.0
        for link in links:
            playlist = link.playlist
            if not playlist or not playlist.is_available or playlist.id not in playable_ids:
                skipped += 1
                continue
            # Không tạo QR mới cho playlist thuộc kênh của người khác;
            # QR đã chuyển giao vẫn được tái sử dụng theo phân quyền.
            try:
                qr, was_created = create_qr_for_course_playlist(
                    link.course, playlist, user, link)
            except ValueError:
                skipped += 1
                continue
            if was_created:
                created += 1
                total_processing += float(qr.processing_seconds or 0)
            else:
                existing += 1
        record_functional_test(
            "QR_PLAYLIST_FILTERED_BULK",
            "Tạo QR cho toàn bộ playlist đã gán MH/MĐ",
            bool(created or existing), owner_id=user.id,
            note=(
                f"Tất cả môn/playlist của GV: {len(links)} liên kết; "
                f"QR mới {created}; đã có {existing}; bỏ qua {skipped}."
            ),
        )
        record_webapp_experiment(
            user.id, "TAO_QR_HANG_LOAT", time.perf_counter() - started,
            operations_count=1, success=bool(created or existing),
            note=(
                f"Playlist đã gán MH/MĐ {len(links)}; "
                f"mới {created}; cũ {existing}; bỏ qua {skipped}"
            ),
            processing_seconds=total_processing,
        )
        db.session.commit()
        flash(
            f"Đã xử lý {len(links)} liên kết playlist–môn: tạo {created} mã QR mới, "
            f"{existing} mã đã có, {skipped} playlist chưa đủ điều kiện.",
            "success" if (created or existing) else "warning",
        )
        return redirect(redirect_to)

    @app.post("/playlists/<int:playlist_id>/set-courses")
    @login_required
    def set_playlist_course_assignments(playlist_id):
        """Lưu toàn bộ môn học/ mô đun áp dụng cho một playlist trong một thao tác.

        Danh sách môn học/ mô đun gửi lên là trạng thái cuối cùng: môn học/ mô đun được chọn sẽ
        nhận playlist và toàn bộ video của playlist; môn học/ mô đun bỏ chọn sẽ bỏ playlist
        và các video chỉ được kế thừa từ playlist đó.
        """
        user = current_user()
        playlist = db.session.get(Playlist, playlist_id) or abort(404)
        if playlist.channel.user_id != user.id:
            abort(403)
        raw_ids = request.form.getlist("course_ids")
        if any(not x.isascii() or not x.isdigit() or int(x) <= 0 for x in raw_ids):
            abort(400)
        selected_course_ids = {int(x) for x in raw_ids}
        owned_ids = {c.id for c in Course.query.filter_by(owner_id=user.id, active=True).all()}
        if not selected_course_ids.issubset(owned_ids):
            abort(403)
        activated, deactivated, auto_added, auto_removed = set_playlist_courses(playlist, selected_course_ids, user)
        record_functional_test(
            "SET_PLAYLIST_COURSES", "Thiết lập môn học/ mô đun cho playlist", True, owner_id=user.id,
            note=(f"Playlist: {playlist.title}; thêm/khôi phục môn học/ mô đun {activated}; bỏ môn học/ mô đun {deactivated}; "
                  f"video tự gán {auto_added}; video tự bỏ {auto_removed}."),
        )
        db.session.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return playlist_library_row_json(playlist_id, user)
        return redirect(videos_library_return(
            f"playlist-{playlist.id}", request.form.get("return_query", "")
        ))

    @app.post("/playlists/<int:playlist_id>/qr")
    @login_required
    def create_playlist_qr_from_library(playlist_id):
        user = current_user()
        playlist = visible_playlist_query(user).filter(Playlist.id == playlist_id).first_or_404()
        course_id = request.form.get("course_id", type=int)
        course = db.session.get(Course, course_id) if course_id else None
        if not course or not course.active or not course_owned_by_user(course, user):
            abort(403)
        link = CoursePlaylist.query.filter_by(course_id=course.id, playlist_id=playlist.id, active=True).first()
        if not link:
            flash("Cần lưu môn học/mô đun áp dụng cho playlist trước khi tạo mã QR.", "warning")
            return redirect(videos_library_return(f"playlist-{playlist.id}", request.form.get("return_query", "")))
        qr, was_created = create_qr_for_course_playlist(course, playlist, user, link)
        record_functional_test(
            "QR_PLAYLIST_SINGLE", "Tạo mã QR cho một playlist", True, owner_id=user.id,
            note=f"Kho học liệu: {playlist.title}; môn học/mô đun: {course.name}; tạo mới: {was_created}."
        )
        db.session.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return playlist_library_row_json(playlist.id, user)
        return redirect(videos_library_return(f"playlist-{playlist.id}", request.form.get("return_query", "")))

    @app.post("/videos/<int:video_id>/set-courses")
    @login_required
    def set_video_course_assignments(video_id):
        """Save the full set of courses for one independent library video."""
        user = current_user()
        video = filtered_library_video_query(user).filter(Video.id == video_id).first_or_404()
        raw_ids = request.form.getlist("course_ids")
        if any(not x.isascii() or not x.isdigit() or int(x) <= 0 for x in raw_ids):
            abort(400)
        selected = {int(x) for x in raw_ids}
        owned = {c.id: c for c in Course.query.filter_by(owner_id=user.id, active=True).all()}
        if not selected.issubset(owned):
            abort(403)
        existing = CourseVideo.query.filter(CourseVideo.video_id == video.id,
                                           CourseVideo.course_id.in_(owned)).all()
        for link in existing:
            if link.course_id not in selected:
                db.session.delete(link)
        db.session.flush()
        for cid in sorted(selected):
            ensure_course_video_link(owned[cid], video, user, manual=True)
        db.session.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            db.session.expire_all()
            return jsonify({"ok": True, "row_html": render_template(
                "_video_library_row.html",
                v=db.session.get(Video, video_id),
                courses=Course.query.filter_by(owner_id=user.id, active=True).order_by(Course.name).all(),
                retarget_videos=visible_video_query(user).filter(
                    Video.is_available.is_(True), Video.privacy_status != "private",
                    Video.embeddable.isnot(False)).order_by(Video.title).all(),
                library_return_query=request.form.get("return_query", "")[:1200],
            )})
        flash("Đã lưu môn học/mô đun áp dụng cho video.", "success")
        return redirect(videos_library_return(f"video-{video.id}", request.form.get("return_query", "")))

    @app.post("/videos/<int:video_id>/qr")
    @login_required
    def create_video_qr_from_library(video_id):
        user = current_user()
        video = visible_video_query(user).filter(Video.id == video_id).first_or_404()
        course_id = request.form.get("course_id", type=int)
        course = db.session.get(Course, course_id) if course_id else None
        if not course or not course.active or not course_owned_by_user(course, user):
            abort(403)
        if not video_is_usable(video):
            flash("Video chưa đủ điều kiện phát và tạo mã QR. Hãy kiểm tra lại video.", "warning")
            return redirect(videos_library_return(f"video-{video.id}", request.form.get("return_query", "")))
        started = time.perf_counter()
        link, _ = ensure_course_video_link(course, video, user, manual=True)
        qr, was_created = create_qr_for_course_video(course, video, user, link)
        elapsed = time.perf_counter() - started
        record_functional_test(
            "QR_SINGLE", "Tạo một mã QR", True, owner_id=user.id,
            note=f"Kho học liệu: {video.title}; môn học/mô đun: {course.name}; tạo mới: {was_created}."
        )
        record_webapp_experiment(
            user.id, "TAO_QR_RIENG", elapsed, operations_count=1, success=True,
            note=f"Video: {video.title}; tạo mới: {was_created}",
            processing_seconds=(qr.processing_seconds if was_created else 0.0),
        )
        db.session.commit()
        flash("Đã tạo mã QR cho video." if was_created else
              "Video đã có mã QR ở môn học/mô đun này; không tạo mã trùng.",
              "success" if was_created else "info")
        return redirect(videos_library_return(f"video-{video.id}", request.form.get("return_query", "")))

    @app.route("/courses", methods=["GET", "POST"])
    @login_required
    def courses_page():
        user = current_user()
        if request.method == "POST":
            name = request.form.get("course_name", "").strip()
            faculty = request.form.get("faculty_name", "").strip()
            department = request.form.get("department_name", "").strip()
            if not name or not faculty or not department:
                flash("Vui lòng nhập tên môn học/ mô đun, tên khoa và bộ môn quản lý môn học/ mô đun.", "warning")
            else:
                try:
                    normalized_name = re.sub(r"\s+", " ", name).casefold()
                    same_course = next(
                        (c for c in Course.query.filter_by(owner_id=user.id, active=True).all()
                         if re.sub(r"\s+", " ", c.name.strip()).casefold() == normalized_name),
                        None
                    )
                    if same_course:
                        # Một môn học dùng được cho nhiều lớp; không tạo bản ghi trùng.
                        normalize = lambda value: re.sub(r"\s+", " ", (value or "").strip()).casefold()
                        if (normalize(same_course.faculty_name or same_course.unit_name) != normalize(faculty)
                                or normalize(same_course.department_name) != normalize(department)):
                            flash(f"Môn học/mô đun ‘{same_course.name}’ đã tồn tại, nhưng tên khoa/bộ môn khác thông tin vừa nhập. "
                                  "Hãy kiểm tra và chỉnh sửa môn hiện có trước khi thêm lớp; hệ thống không tạo bản sao.", "warning")
                            return redirect(url_for("courses_page") + f"#course-{same_course.id}")
                        selected_ids = {int(x) for x in request.form.getlist("school_class_ids") if x.isdigit()}
                        new_class_name = (request.form.get("new_class_name") or "").strip()
                        if new_class_name:
                            school_class, _ = create_or_find_school_class(new_class_name, user)
                            selected_ids.add(school_class.id)
                        valid_ids = {cl.id for cl in SchoolClass.query.filter(SchoolClass.active.is_(True),
                                      SchoolClass.id.in_(selected_ids)).with_for_update(read=True).all()} if selected_ids else set()
                        for class_id in valid_ids:
                            link = CourseClass.query.filter_by(course_id=same_course.id, school_class_id=class_id).first()
                            if link:
                                link.active = True
                            else:
                                db.session.add(CourseClass(course_id=same_course.id, school_class_id=class_id,
                                                           added_by=user.id, active=True))
                        db.session.commit()
                        flash(f"Môn học/mô đun ‘{same_course.name}’ đã tồn tại, hệ thống không tạo trùng. "
                              f"Đã cập nhật lớp áp dụng nếu có chọn lớp mới.", "info")
                        return redirect(url_for("courses_page") + f"#course-{same_course.id}")
                    # GV không phải tự đặt mã. Tạo mã tạm để lấy ID, sau đó đổi sang mã tự động ổn định.
                    course = Course(
                        owner_id=user.id,
                        code=f"TMP-{secrets.token_hex(8)}",
                        name=name,
                        unit_name=faculty,  # giữ tương thích dữ liệu/backup cũ
                        faculty_name=faculty,
                        department_name=department,
                    )
                    db.session.add(course)
                    db.session.flush()
                    assign_auto_course_code(course)
                    new_class_name = (request.form.get("new_class_name") or "").strip()
                    added_class_id = None
                    if new_class_name:
                        new_class, was_created = create_or_find_school_class(new_class_name, user)
                        added_class_id = new_class.id
                        if not was_created:
                            flash("Lớp đã tồn tại nên hệ thống sử dụng lớp chung, không tạo lớp trùng.", "info")
                    selected_ids = {int(x) for x in request.form.getlist("school_class_ids") if x.isdigit()}
                    if added_class_id:
                        selected_ids.add(added_class_id)
                    allowed_ids = {cl.id for cl in SchoolClass.query.filter(SchoolClass.active.is_(True), SchoolClass.id.in_(selected_ids)).with_for_update(read=True).all()} if selected_ids else set()
                    for class_id in allowed_ids:
                        db.session.add(CourseClass(course_id=course.id, school_class_id=class_id, added_by=user.id, active=True))
                    db.session.commit()
                    flash(f"Đã thêm môn học/ mô đun “{course.name}”. Mã môn học/ mô đun được hệ thống tự tạo.", "success")
                except Exception as exc:
                    db.session.rollback()
                    flash(f"Không thêm được môn học/ mô đun: {exc}", "danger")
            return redirect(url_for("courses_page"))
        courses = (Course.query.filter_by(active=True).order_by(Course.name, Course.id).all()
                   if user.role == "admin" else
                   Course.query.filter_by(owner_id=user.id, active=True).order_by(Course.name).all())
        assigned_links = (CourseClass.query.join(Course, CourseClass.course_id == Course.id)
            .filter(CourseClass.active.is_(True), Course.active.is_(True),
                    CourseClass.assigned_lecturer_id == user.id)
            .order_by(Course.name, CourseClass.id).all())
        # Không gợi ý tên môn học/ mô đun cũ. Tên khoa và bộ môn từng dùng vẫn được giữ
        # trong gợi ý để GV chọn lại nhanh, kể cả khi một môn học/ mô đun cũ đã được ẩn.
        faculty_options = faculty_catalog_options(user)
        department_options = department_catalog_options(user)
        available_playlists = visible_playlist_query(user).order_by(Playlist.title).all()
        available_school_classes = SchoolClass.query.filter_by(active=True).order_by(SchoolClass.name).all()
        # Quản trị viên có chức năng bàn giao, không chia sẻ quyền này cho GV thường.
        transfer_courses = (Course.query.filter_by(active=True).order_by(Course.name, Course.id).all()
                            if user.role == "admin" else [])
        transfer_lecturers = (User.query.filter(User.role.in_(["admin", "lecturer"]))
                              .order_by(User.name, User.email).all() if user.role == "admin" else [])
        transfer_history = (CourseTransfer.query.order_by(CourseTransfer.created_at.desc(), CourseTransfer.id.desc())
                            .limit(15).all() if user.role == "admin" else [])
        share_lecturers = User.query.filter(User.role.in_(["admin", "lecturer"]),
            User.profile_completed.is_(True)).order_by(User.name, User.id).all()
        # Sharing controls are available only for the signed-in creator's own
        # courses with at least one active QR created by that account.
        shareable_course_ids = {cid for (cid,) in db.session.query(QrCode.course_id)
            .join(Course, Course.id == QrCode.course_id)
            .filter(Course.active.is_(True), Course.owner_id == user.id,
                    QrCode.owner_id == user.id, QrCode.active.is_(True))
            .distinct().all()}
        received_qr_courses = Course.query.filter(Course.id.in_(shared_qr_course_ids(user.id))).order_by(Course.name, Course.id).all()
        return render_template(
            "courses.html",
            share_lecturers=share_lecturers, received_qr_courses=received_qr_courses,
            shareable_course_ids=shareable_course_ids,
            courses=courses,
            transfer_courses=transfer_courses, transfer_lecturers=transfer_lecturers,
            transfer_history=transfer_history, assigned_links=assigned_links,
            faculty_options=faculty_options,
            department_options=department_options,
            available_playlists=available_playlists,
            available_school_classes=available_school_classes,
        )

    @app.post("/courses/<int:course_id>/qr-share")
    @login_required
    def set_course_qr_shares(course_id):
        user = current_user()
        course = Course.query.filter_by(id=course_id, active=True).with_for_update().first_or_404()
        if course.owner_id != user.id:
            abort(403)
        if not QrCode.query.filter_by(course_id=course.id, owner_id=user.id, active=True).first():
            flash("Môn học/mô đun chưa có mã QR đang hoạt động do bạn tạo. Chưa thể chia sẻ.", "warning")
            return redirect(url_for("courses_page") + f"#course-{course_id}")
        action = request.form.get("share_action", "")
        if action:
            if action not in {"grant", "revoke", "clear"}:
                return jsonify(ok=False, message="Thao tác không hợp lệ."), 400
            try:
                if action == "clear":
                    CourseQrShare.query.filter_by(course_id=course.id).delete(synchronize_session=False)
                else:
                    lecturer_id = request.form.get("lecturer_id", type=int)
                    if not lecturer_id or lecturer_id == user.id:
                        return jsonify(ok=False, message="Giảng viên không hợp lệ."), 400
                    grant = CourseQrShare.query.filter_by(course_id=course.id, lecturer_id=lecturer_id).first()
                    if action == "grant":
                        lecturer = User.query.filter(User.id == lecturer_id,
                            User.role.in_(["admin", "lecturer"]), User.profile_completed.is_(True)).first()
                        if lecturer is None:
                            return jsonify(ok=False, message="Giảng viên không hợp lệ."), 400
                        if grant is None:
                            db.session.add(CourseQrShare(course_id=course.id, lecturer_id=lecturer_id, granted_by=user.id))
                    elif grant is not None:
                        db.session.delete(grant)
                db.session.flush()
                granted = [g.lecturer_id for g in CourseQrShare.query.filter_by(course_id=course.id).all()]
                db.session.commit()
                return jsonify(ok=True, granted_ids=granted)
            except Exception:
                db.session.rollback()
                current_app.logger.exception("Unable to update QR sharing")
                return jsonify(ok=False, message="Không lưu được quyền chia sẻ QR. Vui lòng thử lại."), 500
        raw = request.form.getlist("lecturer_ids")
        if any(not x.isdecimal() or len(x) > 10 for x in raw):
            abort(400)
        selected = {int(x) for x in raw}
        selected.discard(course.owner_id)
        valid = {u.id for u in User.query.filter(User.id.in_(selected),
            User.role.in_(["admin", "lecturer"]), User.profile_completed.is_(True)).all()}
        if valid != selected:
            flash("Danh sách giảng viên không hợp lệ. Quyền chia sẻ chưa thay đổi.", "warning")
            return redirect(url_for("courses_page") + f"#course-{course_id}")
        existing = {g.lecturer_id: g for g in CourseQrShare.query.filter_by(course_id=course.id).all()}
        for lecturer_id in existing.keys() - selected:
            db.session.delete(existing[lecturer_id])
        for lecturer_id in selected - existing.keys():
            db.session.add(CourseQrShare(course_id=course.id, lecturer_id=lecturer_id, granted_by=user.id))
        db.session.commit()
        flash(f"Đã lưu chia sẻ QR môn ‘{course.name}’ cho {len(selected)} giảng viên. Không thay đổi môn học, lớp hoặc học liệu gốc.", "success")
        return redirect(url_for("courses_page") + f"#course-{course_id}")

    @app.post("/admin/courses/transfer")
    @login_required
    def transfer_course_owner():
        """Chuyển GV phụ trách, không đổi Course.id/QR.slug/tác giả QR và các log.

        Không nhận ngày tương lai: giao dịch chuyển quyền có hiệu lực ngay, lưu ngày
        thực hiện để truy vết. Mọi liên kết lớp, video, playlist vẫn nguyên vẹn.
        """
        admin = current_user()
        if admin.role != "admin":
            abort(403)
        course_id = request.form.get("course_id", type=int)
        new_owner_id = request.form.get("new_owner_id", type=int)
        if request.form.get("confirm_transfer") != "yes":
            flash("Cần xác nhận bàn giao và giữ nguyên mã QR đã phát hành.", "warning")
            return redirect(url_for("courses_page") + "#admin-course-transfer")
        if not course_id or not new_owner_id:
            flash("Vui lòng chọn môn học/mô đun và giảng viên tiếp nhận.", "warning")
            return redirect(url_for("courses_page") + "#admin-course-transfer")
        try:
            course = Course.query.filter_by(id=course_id, active=True).with_for_update().first()
            target = db.session.get(User, new_owner_id)
            if not course or not target or target.role not in {"admin", "lecturer"}:
                flash("Môn học hoặc giảng viên tiếp nhận không hợp lệ.", "warning")
                return redirect(url_for("courses_page") + "#admin-course-transfer")
            if course.owner_id == target.id:
                flash("Giảng viên được chọn đang phụ trách môn học/mô đun này.", "info")
                return redirect(url_for("courses_page") + "#admin-course-transfer")
            normalized = lambda value: re.sub(r"\s+", " ", (value or "").strip()).casefold()
            duplicate = any(normalized(other.name) == normalized(course.name)
                            for other in Course.query.filter_by(owner_id=target.id, active=True).all())
            if duplicate:
                flash("Giảng viên tiếp nhận đã có môn học/mô đun cùng tên. Cần kiểm tra và xử lý trùng môn trước; "
                      "hệ thống không tự gộp để tránh làm mất liên kết QR.", "warning")
                return redirect(url_for("courses_page") + "#admin-course-transfer")
            previous_owner_id = course.owner_id
            course.owner_id = target.id
            db.session.add(CourseTransfer(
                course_id=course.id, previous_owner_id=previous_owner_id,
                new_owner_id=target.id, changed_by=admin.id, effective_on=utcnow().date()))
            record_functional_test(
                "COURSE_TRANSFER", "Bàn giao môn học/mô đun", True, owner_id=admin.id,
                note=f"Môn: {course.name} ({course.code}); GV cũ ID {previous_owner_id}; GV mới: {target.name or target.email}; giữ QR và lịch sử.")
            db.session.commit()
            flash(f"Đã bàn giao môn “{course.name}” cho {target.name or target.email}. "
                  "Mã QR đã phát hành, địa chỉ QR, lớp, video, playlist và lịch sử quét/xem được giữ nguyên. "
                  "Giảng viên mới quản lý QR thuộc môn; tài khoản YouTube gốc không bị chuyển quyền.", "success")
        except Exception as exc:
            db.session.rollback()
            flash(f"Không bàn giao được môn học/mô đun: {exc}", "danger")
        return redirect(url_for("courses_page") + "#admin-course-transfer")

    @app.post("/admin/courses/<int:course_id>/transfer-classes")
    @login_required
    def transfer_course_classes(course_id):
        """Bàn giao từng lớp, giữ nguyên môn, video, playlist và QR chung."""
        admin = current_user()
        if admin.role != "admin":
            abort(403)
        target_id = request.form.get("new_owner_id", type=int)
        raw_ids = request.form.getlist("school_class_ids")
        selected_ids = {int(item) for item in raw_ids if item.isdecimal() and int(item) > 0}
        target = db.session.get(User, target_id) if target_id else None
        if not target or target.role not in {"admin", "lecturer"} or not selected_ids or len(selected_ids) != len(raw_ids):
            flash("Hãy chọn giảng viên và ít nhất một lớp hợp lệ để bàn giao.", "warning")
            return redirect(url_for("courses_page") + f"#course-{course_id}")
        try:
            course = Course.query.filter_by(id=course_id, active=True).with_for_update().first()
            if not course:
                abort(404)
            links = (CourseClass.query.filter(CourseClass.course_id == course.id,
                      CourseClass.school_class_id.in_(selected_ids), CourseClass.active.is_(True))
                     .with_for_update().all())
            if len(links) != len(selected_ids):
                db.session.rollback()
                flash("Danh sách lớp đã thay đổi. Hãy tải lại trang rồi chọn lại.", "warning")
                return redirect(url_for("courses_page") + f"#course-{course_id}")
            changed = []
            for link in links:
                old_id = link.assigned_lecturer_id or course.owner_id
                if old_id == target.id:
                    continue
                link.assigned_lecturer_id = None if target.id == course.owner_id else target.id
                db.session.add(CourseClassTransfer(
                    course_class_id=link.id, previous_lecturer_id=old_id,
                    new_lecturer_id=target.id, changed_by=admin.id,
                    effective_on=utcnow().date()))
                changed.append(link.school_class.name)
            if not changed:
                db.session.rollback()
                flash("Các lớp đã chọn đang do giảng viên này phụ trách.", "info")
                return redirect(url_for("courses_page") + f"#course-{course_id}")
            db.session.commit()
            flash(f"Đã bàn giao {len(changed)} lớp của MH/MĐ ‘{course.name}’ cho "
                  f"{target.name or target.email}: {', '.join(changed)}. "
                  "Giữ nguyên các lớp không chọn, QR, video, playlist và lịch sử.", "success")
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Lỗi bàn giao lớp của MH/MĐ %s", course_id)
            flash("Không thể bàn giao lớp; không có thay đổi nào được lưu.", "danger")
        return redirect(url_for("courses_page") + f"#course-{course_id}")

    @app.post("/courses/<int:course_id>/classes/new")
    @login_required
    def add_school_class_to_course(course_id):
        user = current_user()
        course = db.session.get(Course, course_id) or abort(404)
        if not course.active or course.owner_id != user.id:
            abort(403)
        name = (request.form.get("new_class_name") or "").strip()
        try:
            school_class, created = create_or_find_school_class(name, user)
            link = CourseClass.query.filter_by(course_id=course.id, school_class_id=school_class.id).first()
            if link:
                link.active = True
            else:
                db.session.add(CourseClass(course_id=course.id, school_class_id=school_class.id, added_by=user.id))
            db.session.commit()
            flash(("Đã thêm lớp mới" if created else "Đã chọn lớp có sẵn") + f" “{school_class.name}” cho môn học.", "success")
        except Exception as exc:
            db.session.rollback()
            flash(f"Không thêm được lớp: {exc}", "danger")
        return redirect(url_for("courses_page"))

    @app.post("/courses/<int:course_id>/info")
    @login_required
    def update_course_info(course_id):
        user = current_user()
        course = db.session.get(Course, course_id) or abort(404)
        if not course.active or not course_owned_by_user(course, user):
            abort(403)
        name = re.sub(r"\s+", " ", request.form.get("course_name", "").strip())
        faculty = re.sub(r"\s+", " ", request.form.get("faculty_name", "").strip())
        department = re.sub(r"\s+", " ", request.form.get("department_name", "").strip())
        if not name or not faculty or not department or max(len(name), len(faculty), len(department)) > 255:
            flash("Vui lòng nhập đầy đủ tên môn học/mô đun, khoa và bộ môn hợp lệ.", "warning")
            return redirect(url_for("courses_page"))
        normalized_name = re.sub(r"\s+", " ", name).casefold()
        if any(c.id != course.id and re.sub(r"\s+", " ", c.name.strip()).casefold() == normalized_name
               for c in Course.query.filter_by(owner_id=user.id, active=True).all()):
            flash("Đã tồn tại môn học/mô đun cùng tên. Hãy dùng một môn cho nhiều lớp, không đổi thành tên trùng.", "warning")
            return redirect(url_for("courses_page") + f"#course-{course.id}")
        for field, before, after in (("name", course.name, name),
                                     ("faculty_name", course.faculty_name, faculty),
                                     ("department_name", course.department_name, department)):
            audit_edit(user, "course", course.id, field, before, after)
        course.name = name
        course.faculty_name = faculty
        course.department_name = department
        course.unit_name = faculty
        db.session.commit()
        flash("Đã lưu thông tin môn học/mô đun. Mã môn, lớp, QR và thống kê không thay đổi.", "success")
        return redirect(url_for("courses_page"))

    @app.post("/courses/<int:course_id>/playlists")
    @login_required
    def assign_playlists_to_course(course_id):
        user = current_user()
        course = db.session.get(Course, course_id) or abort(404)
        if not course.active or not course_owned_by_user(course, user):
            abort(403)
        playlist_ids = [int(x) for x in request.form.getlist("playlist_ids") if str(x).isdigit()]
        if not playlist_ids:
            flash("Vui lòng chọn ít nhất một playlist để gán vào môn học/ mô đun.", "warning")
            return redirect(url_for("courses_page"))
        allowed = {p.id: p for p in visible_playlist_query(user).filter(Playlist.id.in_(playlist_ids)).all()}
        created = 0
        skipped = 0
        for playlist_id in playlist_ids:
            playlist = allowed.get(playlist_id)
            if not playlist:
                continue
            _, was_created = ensure_course_playlist_link(course, playlist, user)
            if was_created:
                created += 1
            else:
                skipped += 1
        auto_added, auto_removed = reconcile_course_videos_from_playlists(course, user)
        record_functional_test(
            "ASSIGN_PLAYLIST", "Gán playlist vào môn học/ mô đun", bool(created or skipped), owner_id=user.id,
            note=f"Môn học/ mô đun: {course.name}; playlist mới/khôi phục {created}; đã có {skipped}; video tự gán {auto_added}; video tự bỏ {auto_removed}."
        )
        db.session.commit()
        flash(f"Đã gán playlist vào môn học/ mô đun “{course.name}” và tự động cập nhật các video thuộc playlist.", "success")
        return redirect(url_for("courses_page"))

    @app.post("/course-playlists/<int:link_id>/delete")
    @login_required
    def delete_course_playlist(link_id):
        user = current_user()
        link = db.session.get(CoursePlaylist, link_id) or abort(404)
        if not course_owned_by_user(link.course, user):
            abort(403)
        link.active = False
        auto_added, auto_removed = reconcile_course_videos_from_playlists(link.course, user)
        db.session.commit()
        flash(
            f"Đã bỏ playlist “{link.playlist.title}” khỏi môn học/ mô đun và tự động bỏ {auto_removed} video chỉ được kế thừa từ playlist này. Video đã gán riêng hoặc còn thuộc playlist khác vẫn được giữ.",
            "success",
        )
        return redirect(url_for("courses_page"))

    @app.post("/courses/<int:course_id>/school-classes")
    @login_required
    def set_course_school_classes(course_id):
        user = current_user()
        course = db.session.get(Course, course_id) or abort(404)
        if not course.active or not course_owned_by_user(course, user):
            abort(403)
        selected_ids = {int(x) for x in request.form.getlist("school_class_ids") if str(x).isdigit()}
        valid_ids = {c.id for c in SchoolClass.query.filter(SchoolClass.id.in_(selected_ids), SchoolClass.active.is_(True)).with_for_update(read=True).all()} if selected_ids else set()
        existing = {link.school_class_id: link for link in CourseClass.query.filter_by(course_id=course.id).all()}
        for class_id in valid_ids:
            link = existing.get(class_id)
            if link:
                link.active = True
                link.added_by = link.added_by or user.id
            else:
                db.session.add(CourseClass(course_id=course.id, school_class_id=class_id, added_by=user.id, active=True))
        for class_id, link in existing.items():
            if class_id not in valid_ids:
                if link.assigned_lecturer_id not in (None, user.id):
                    db.session.rollback()
                    flash("Lớp đã bàn giao cho giảng viên khác. Hãy bàn giao lại cho giảng viên chủ môn trước khi bỏ.", "warning")
                    return redirect(url_for("courses_page") + f"#course-{course.id}")
                link.active = False
        db.session.commit()
        flash(f"Đã cập nhật lớp áp dụng cho môn học/ mô đun “{course.name}”.", "success")
        return redirect(url_for("courses_page"))

    @app.post("/courses/<int:course_id>/classes")
    @login_required
    def add_class(course_id):
        course = db.session.get(Course, course_id) or abort(404)
        user = current_user()
        if user.role != "admin" and course.owner_id != user.id:
            abort(403)
        if not course.active:
            abort(404)
        name = request.form.get("class_name", "").strip()
        if not name:
            flash("Vui lòng nhập tên lớp.", "warning")
            return redirect(url_for("courses_page"))
        try:
            class_group = ClassGroup(
                course_id=course.id,
                code=f"TMP-{secrets.token_hex(8)}",
                name=name,
            )
            db.session.add(class_group)
            db.session.flush()
            assign_auto_class_code(class_group)
            db.session.commit()
            flash(f"Đã thêm lớp “{class_group.name}”. Mã lớp được hệ thống tự tạo.", "success")
        except Exception as exc:
            db.session.rollback()
            flash(f"Không thêm được lớp: {exc}", "danger")
        return redirect(url_for("courses_page"))

    @app.post("/courses/<int:course_id>/delete")
    @login_required
    def delete_course(course_id):
        """Ẩn môn học/ mô đun khỏi danh sách sử dụng nhưng giữ dữ liệu lịch sử.

        Không xóa cứng vì ScanLog/WatchSession/QR là minh chứng nghiên cứu. Các mã QR
        đã phát hành vẫn được giữ nguyên và có thể được xóa riêng nếu giảng viên muốn.
        """
        user = current_user()
        course = db.session.get(Course, course_id) or abort(404)
        if not course_owned_by_user(course, user):
            abort(403)
        if any(link.active and link.assigned_lecturer_id not in (None, user.id)
               for link in course.school_class_links):
            flash("MH/MĐ còn lớp đã bàn giao cho giảng viên khác. Hãy nhận lại các lớp trước khi ẩn môn.", "warning")
            return redirect(url_for("courses_page") + f"#course-{course.id}")
        course.active = False
        for cls in course.classes:
            if hasattr(cls, "active"):
                cls.active = False
        for link in course.playlist_links:
            link.active = False
        for link in course.school_class_links:
            link.active = False
        db.session.commit()
        flash(
            f"Đã xóa môn học/ mô đun “{course.name}” khỏi danh sách sử dụng. Dữ liệu lịch sử và mã QR đã phát hành được giữ lại để không mất minh chứng.",
            "success",
        )
        return redirect(url_for("courses_page"))

    @app.post("/classes/<int:class_id>/delete")
    @login_required
    def delete_class(class_id):
        user = current_user()
        class_group = db.session.get(ClassGroup, class_id) or abort(404)
        if not course_owned_by_user(class_group.course, user):
            abort(403)
        class_group.active = False
        db.session.commit()
        flash(
            f"Đã xóa lớp “{class_group.name}” khỏi danh sách. Dữ liệu quét/xem đã ghi trước đó vẫn được giữ nguyên.",
            "success",
        )
        return redirect(url_for("courses_page"))

    @app.post("/playlists/qr/download-selected")
    @login_required
    def download_selected_playlist_qrs():
        """Tải toàn bộ QR playlist đã gán môn, giữ lựa chọn riêng cho API cũ.

        download_scope=all_assigned bỏ yêu cầu checkbox/course_id, chỉ lấy QR
        đang hoạt động của các playlist thuộc kênh và môn đang quản lý.
        """
        user = current_user()
        all_assigned = request.form.get("download_scope") == "all_assigned"
        course = None
        if all_assigned:
            allowed_ids = visible_playlist_query(user).with_entities(Playlist.id)
            links = (
                CoursePlaylist.query
                .join(Course, Course.id == CoursePlaylist.course_id)
                .filter(
                    Course.owner_id == user.id,
                    Course.active.is_(True),
                    CoursePlaylist.active.is_(True),
                    CoursePlaylist.playlist_id.in_(allowed_ids),
                )
                .order_by(CoursePlaylist.course_id, CoursePlaylist.id)
                .limit(1001)
                .all()
            )
            if len(links) > 1000:
                msg = "Có hơn 1000 liên kết playlist–môn. Hãy tải theo đợt."
                if request.headers.get("Accept") == "application/json":
                    return jsonify({"ok": False, "message": msg}), 413
                flash(msg, "warning")
                return redirect(videos_library_return(
                    "playlists", request.form.get("return_query", "")))
        else:
            course_id = request.form.get("course_id", type=int)
            course = db.session.get(Course, course_id) if course_id else None
            if not course or not course.active or not course_owned_by_user(course, user):
                abort(403)
            selection_mode = request.form.get("playlist_selection_mode", "none")
            if selection_mode not in {"all", "none"}:
                abort(400)
            key = ("excluded_playlist_ids" if selection_mode == "all"
                   else "selected_playlist_ids")
            raw_ids = request.form.getlist(key)
            if len(raw_ids) > 2000 or any(
                not str(x).isascii() or not str(x).isdigit() or int(x) < 1
                for x in raw_ids
            ):
                abort(400)
            overrides = {int(x) for x in raw_ids}
            keyword = (request.form.get("p_q") or "").strip()[:150]
            assignment = (request.form.get("p_assignment") or "").strip()
            if assignment not in {"", "assigned", "unassigned"}:
                abort(400)
            filtered_ids = {p.id for p in filtered_library_playlist_query(
                user, keyword, assignment).all()}
            candidate_ids = (
                filtered_ids - overrides if selection_mode == "all"
                else filtered_ids & overrides
            )
            if not candidate_ids:
                return jsonify({
                    "ok": False, "message": "Chưa tích chọn playlist hợp lệ."
                }), 409
            links = CoursePlaylist.query.filter(
                CoursePlaylist.course_id == course.id,
                CoursePlaylist.playlist_id.in_(candidate_ids),
                CoursePlaylist.active.is_(True),
            ).all()

        qrs = []
        used = set()
        for link in links:
            qr = link.qr
            if not qr or not qr.active or not qr.is_playlist or qr.id in used:
                continue
            if not qr_managed_by_user(qr, user):
                continue
            if qr.playlist_id != link.playlist_id or qr.course_id != link.course_id:
                continue
            used.add(qr.id)
            qrs.append(qr)
        if not qrs:
            message = (
                "Chưa có QR hợp lệ cho các playlist đã gán môn. "
                "Hãy bấm Tạo QR cho playlist đã gán MH/MĐ trước."
                if all_assigned else
                "Những playlist được chọn chưa có mã QR hợp lệ trong môn học."
            )
            if request.headers.get("Accept") == "application/json":
                return jsonify({"ok": False, "message": message}), 409
            flash(message, "warning")
            return redirect(videos_library_return(
                "playlists", request.form.get("return_query", "")))
        if request.headers.get("Accept") == "application/json":
            return jsonify({
                "ok": True,
                "course_id": course.id if course else None,
                "count": len(qrs),
                "files": [
                    {"id": qr.id, "name": qr_download_name(qr),
                     "url": url_for("qr_png", qr_id=qr.id)}
                    for qr in qrs
                ],
            })
        bio = io.BytesIO()
        names = set()
        with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as archive:
            for qr in qrs:
                image = io.BytesIO()
                generate_branded_qr(qr).save(image, format="PNG")
                archive.writestr(qr_zip_entry_name(qr, names), image.getvalue())
        bio.seek(0)
        name = ("Ma_QR_playlist_da_tao_tat_ca.zip" if all_assigned
                else f"Ma_QR_playlist_{safe_filename(course.code)}.zip")
        return send_file(
            bio, mimetype="application/zip", as_attachment=True,
            download_name=name)

    @app.post("/videos/qr/bulk-selected")
    @login_required
    def bulk_create_selected_video_qrs():
        """Tạo QR cho TẤT CẢ video độc lập đã gán môn của giảng viên.

        Nút này không yêu cầu chọn môn phía trên, checkbox, bộ lọc hay trang.
        Mỗi cặp video–môn hợp lệ có một QR; QR đã có không tạo trùng.
        """
        user = current_user()
        # Lấy môn học từ những liên kết đã lưu trong CSDL, không tin giá trị
        # course_id từ thanh Gán môn (có thể trống hoặc còn giá trị cũ).
        independent_ids = filtered_library_video_query(user).with_entities(Video.id)
        links = (
            CourseVideo.query
            .join(Course, Course.id == CourseVideo.course_id)
            .filter(
                Course.owner_id == user.id,
                Course.active.is_(True),
                CourseVideo.video_id.in_(independent_ids),
            )
            .order_by(CourseVideo.id)
            .limit(501)
            .all()
        )
        if not links:
            flash(
                "Chưa có video độc lập nào được gán môn học/mô đun trong Kho video "
                "của bạn. Hãy gán môn cho video trước khi tạo QR.", "warning"
            )
            return redirect(videos_library_return(
                "videos", request.form.get("return_query", "")))
        if len(links) > 500:
            flash(
                "Có trên 500 liên kết video–môn chưa thể xử lý trong một lượt. "
                "Hãy liên hệ quản trị viên để xử lý theo đợt.", "warning"
            )
            return redirect(videos_library_return(
                "videos", request.form.get("return_query", "")))

        started = time.perf_counter()
        created = existing = skipped = 0
        processing_seconds = 0.0
        for link in links:
            video = link.video
            if not video_is_usable(video) or not video_accessible_to_lecturer(video, user):
                skipped += 1
                continue
            qr, was_created = create_qr_for_course_video(link.course, video, user, link)
            if was_created:
                created += 1
                processing_seconds += float(qr.processing_seconds or 0)
            else:
                existing += 1

        record_functional_test(
            "QR_BULK_SELECTED", "Tạo QR cho mọi video độc lập đã gán môn",
            bool(created or existing), owner_id=user.id,
            note=(
                f"Tất cả môn của giảng viên; liên kết video–môn {len(links)}; "
                f"QR mới {created}; QR đã có {existing}; bỏ qua {skipped}."
            ),
        )
        record_webapp_experiment(
            user.id, "TAO_QR_HANG_LOAT", time.perf_counter() - started,
            operations_count=1, success=bool(created or existing),
            note=(
                f"Tất cả môn đã gán; {len(links)} liên kết; "
                f"mới {created}; cũ {existing}; bỏ qua {skipped}"
            ),
            processing_seconds=processing_seconds,
        )
        db.session.commit()
        flash(
            f"Đã xử lý {len(links)} liên kết video–môn: tạo {created} mã QR mới, "
            f"{existing} mã QR đã có, {skipped} video không đủ điều kiện.",
            "success" if (created or existing) else "warning",
        )
        return redirect(videos_library_return(
            "videos", request.form.get("return_query", "")))

    @app.post("/videos/qr/download-selected")
    @login_required
    def download_selected_video_qrs():
        """Tải toàn bộ QR đã tạo hoặc tải riêng các video đã chọn (API cũ).

        Nút trên Kho video dùng download_scope=all_assigned: không cần chọn môn
        hay checkbox, chỉ lấy QR đang hoạt động của những video độc lập đã gán
        vào môn do người dùng phụ trách. Nhánh cũ vẫn giới hạn theo môn và ID
        được chọn để bảo toàn các luồng tải riêng đã tồn tại.
        """
        user = current_user()
        download_all = request.form.get("download_scope") == "all_assigned"
        course = None
        if download_all:
            independent_ids = filtered_library_video_query(user).with_entities(Video.id)
            links = (
                CourseVideo.query.join(Course, CourseVideo.course_id == Course.id)
                .filter(
                    Course.owner_id == user.id,
                    Course.active.is_(True),
                    CourseVideo.video_id.in_(independent_ids),
                )
                .order_by(CourseVideo.course_id, CourseVideo.id)
                .limit(1001)
                .all()
            )
            if len(links) > 1000:
                msg = "Có hơn 1000 liên kết video–môn. Hãy liên hệ quản trị viên để tải theo đợt."
                if request.headers.get("Accept") == "application/json":
                    return jsonify({"ok": False, "message": msg}), 413
                flash(msg, "warning")
                return redirect(videos_library_return(
                    "videos", request.form.get("return_query", "")))
        else:
            course_id = request.form.get("course_id", type=int)
            course = db.session.get(Course, course_id) if course_id else None
            if not course or not course.active or not course_owned_by_user(course, user):
                abort(403)
            video_ids = selected_filtered_library_video_ids(user, request.form, max_selected=1000)
            if not video_ids:
                if request.headers.get("Accept") == "application/json":
                    return jsonify({
                        "ok": False, "message": "Hãy tích chọn video có QR để tải."
                    }), 409
                flash("Vui lòng chọn video có QR để tải.", "warning")
                return redirect(videos_library_return(
                    "videos", request.form.get("return_query", "")))
            links = CourseVideo.query.filter(
                CourseVideo.course_id == course.id,
                CourseVideo.video_id.in_(video_ids),
            ).order_by(CourseVideo.id).all()

        qrs = []
        used_qr_ids = set()
        for link in links:
            qr = (db.session.get(QrCode, link.qr_id) if link.qr_id
                  else active_qr_for_course_video(link.course_id, link.video_id, user.id))
            if not qr or not qr.active or not qr_managed_by_user(qr, user) or qr.id in used_qr_ids:
                continue
            # Không lấy mã QR playlist, QR thuộc người khác hoặc QR đã đổi đích.
            if qr.is_playlist:
                continue
            target = qr.current_target
            if not target or target.video_id != link.video_id or qr.course_id != link.course_id:
                continue
            used_qr_ids.add(qr.id)
            qrs.append(qr)
        if not qrs:
            message = (
                "Chưa có mã QR hợp lệ cho các video độc lập đã gán môn. "
                "Hãy bấm Tạo QR cho video đã gán môn trước."
                if download_all else
                "Video được chọn chưa có QR hợp lệ."
            )
            if request.headers.get("Accept") == "application/json":
                return jsonify({"ok": False, "message": message}), 409
            flash(message, "warning")
            return redirect(videos_library_return(
                "videos", request.form.get("return_query", "")))
        if request.headers.get("Accept") == "application/json":
            return jsonify({
                "ok": True, "course_id": course.id if course else None,
                "count": len(qrs),
                "files": [
                    {"id": qr.id, "name": qr_download_name(qr),
                     "url": url_for("qr_png", qr_id=qr.id)}
                    for qr in qrs
                ],
            })
        bio = io.BytesIO()
        used_names = set()
        with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as zf:
            for qr in qrs:
                img = generate_branded_qr(qr)
                png = io.BytesIO()
                img.save(png, format="PNG")
                zf.writestr(qr_zip_entry_name(qr, used_names), png.getvalue())
        bio.seek(0)
        download_name = (
            "Ma_QR_video_da_tao_tat_ca.zip" if download_all
            else f"Ma_QR_video_da_chon_{safe_filename(course.code)}.zip"
        )
        return send_file(
            bio, mimetype="application/zip", as_attachment=True,
            download_name=download_name)

    @app.post("/courses/<int:course_id>/qr/bulk")
    @login_required
    def create_course_qrs_bulk(course_id):
        user = current_user()
        course = db.session.get(Course, course_id) or abort(404)
        if not course.active or not course_owned_by_user(course, user):
            abort(403)
        links = CourseVideo.query.filter_by(course_id=course.id).order_by(CourseVideo.id).all()
        t0 = time.perf_counter()
        created = 0
        existing = 0
        skipped = 0
        total_processing = 0.0
        for link in links:
            video = link.video
            if not video_is_usable(video) or not video_accessible_to_lecturer(video, user):
                skipped += 1
                continue
            # GV mới vẫn sử dụng QR cũ từ kênh GV trước; không tự tạo QR mới
            # cho nguồn YouTube chưa được GV mới kết nối.
            existing_qr = (db.session.get(QrCode, link.qr_id) if link.qr_id else
                           active_qr_for_course_video(course.id, video.id, user.id))
            if not video_accessible_to_lecturer(video, user) and not (existing_qr and existing_qr.active):
                skipped += 1
                continue
            qr, was_created = create_qr_for_course_video(course, video, user, link)
            if was_created:
                created += 1
                total_processing += qr.processing_seconds or 0.0
            else:
                existing += 1
        elapsed = time.perf_counter() - t0
        passed = bool(created or existing or not links)
        record_functional_test(
            "QR_BULK", "Tạo mã QR hàng loạt", passed, owner_id=user.id,
            note=f"Môn học/ mô đun: {course.name}; mới {created}; đã có {existing}; bỏ qua {skipped}."
        )
        record_webapp_experiment(
            user.id, "TAO_QR_HANG_LOAT", elapsed, operations_count=1, success=passed,
            note=f"{len(links)} video; mới {created}; đã có {existing}; bỏ qua {skipped}",
            processing_seconds=(total_processing / created if created else None),
        )
        db.session.commit()
        flash(
            f"Tạo mã QR hoàn tất: {created} mã mới, {existing} video đã có mã, {skipped} video chưa đủ điều kiện sử dụng.",
            "success" if created or existing else "warning",
        )
        # Khi tạo mã từ trang Quản lý mã QR động, giữ người dùng ở chính trang đó.
        # Khi tạo từ trang Môn học/ mô đun, quay lại trang Môn học/ mô đun như trước.
        return_to = request.form.get("return_to", "courses").strip().lower()
        return redirect(url_for("qr_page" if return_to == "qr" else "courses_page"))

    @app.post("/courses/<int:course_id>/playlist-qr/bulk")
    @login_required
    def create_course_playlist_qrs_bulk(course_id):
        user = current_user()
        course = db.session.get(Course, course_id) or abort(404)
        if not course.active or not course_owned_by_user(course, user):
            abort(403)
        links = CoursePlaylist.query.filter_by(course_id=course.id, active=True).order_by(CoursePlaylist.id).all()
        t0 = time.perf_counter()
        created = 0
        existing = 0
        skipped = 0
        total_processing = 0.0
        for link in links:
            playlist = link.playlist
            if not playlist or not playlist.is_available:
                skipped += 1
                continue
            existing = (db.session.get(QrCode, link.qr_id) if link.qr_id else
                        QrCode.query.filter_by(course_id=course.id, playlist_id=playlist.id, active=True).first())
            if playlist.channel.user_id != user.id and not (existing and existing.active):
                skipped += 1
                continue
            qr, was_created = create_qr_for_course_playlist(course, playlist, user, link)
            if was_created:
                created += 1
                total_processing += qr.processing_seconds or 0.0
            else:
                existing += 1
        elapsed = time.perf_counter() - t0
        passed = bool(created or existing or not links)
        record_functional_test(
            "QR_PLAYLIST_BULK", "Tạo mã QR hàng loạt cho playlist", passed, owner_id=user.id,
            note=f"Môn học/ mô đun: {course.name}; mới {created}; đã có {existing}; bỏ qua {skipped}."
        )
        # QR cho nhiều playlist thuộc cùng nhóm nhiệm vụ đối chứng tạo QR hàng loạt.
        record_webapp_experiment(
            user.id, "TAO_QR_HANG_LOAT", elapsed, operations_count=1, success=passed,
            note=f"Playlist môn học/ mô đun {course.name}: tổng {len(links)}; mới {created}; đã có {existing}; bỏ qua {skipped}",
            processing_seconds=(total_processing / created if created else None),
        )
        db.session.commit()
        flash(
            f"Tạo QR playlist hoàn tất: {created} mã mới, {existing} playlist đã có mã, {skipped} playlist không còn khả dụng.",
            "success" if created or existing else "warning",
        )
        return_to = request.form.get("return_to", "courses").strip().lower()
        return redirect(url_for("qr_page" if return_to == "qr" else "courses_page"))

    @app.get("/courses/<int:course_id>/qr.zip")
    @login_required
    def download_course_qrs(course_id):
        user = current_user()
        course = db.session.get(Course, course_id) or abort(404)
        if not course_owned_by_user(course, user):
            abort(403)
        # Bao gồm mọi QR đang hoạt động thuộc môn học/mô đun (cả QR đã tách
        # khỏi liên kết học liệu sau chỉnh sửa playlist). Không bỏ sót QR đã phát hành.
        qrs = (QrCode.query.filter_by(course_id=course.id, active=True)
               .order_by(QrCode.created_at, QrCode.id).all())
        bio = io.BytesIO()
        used_names = set()
        with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as zf:
            for qr in qrs:
                img = generate_branded_qr(qr)
                png = io.BytesIO()
                img.save(png, format="PNG")
                name = qr_download_name(qr)
                if name in used_names:
                    stem, ext = os.path.splitext(name)
                    name = f"{stem}_{qr.slug}{ext}"
                used_names.add(name)
                zf.writestr(name, png.getvalue())
        bio.seek(0)
        filename = f"Ma_QR_{safe_filename(course.code)}.zip"
        return send_file(bio, mimetype="application/zip", as_attachment=True, download_name=filename)


    @app.route("/qr", methods=["GET", "POST"])
    @login_required
    def qr_page():
        user = current_user()
        if request.method == "POST":
            action_started = time.perf_counter()
            video_id = request.form.get("video_id", type=int)
            course_id = request.form.get("course_id", type=int)
            video = visible_video_query(user).filter(Video.id == video_id).first() if video_id else None
            course = db.session.get(Course, course_id) if course_id else None
            if not video or not video_is_usable(video):
                flash("Vui lòng chọn một video có thể sử dụng.", "warning")
                return redirect(url_for("qr_page"))
            if course and not course_owned_by_user(course, user):
                abort(403)
            # Tên mã QR luôn đúng bằng tên video YouTube, giữ nguyên tiếng Việt có dấu.
            title = (video.title or "Video")[:255]
            if course:
                link, _ = ensure_course_video_link(course, video, user)
                qr, was_created = create_qr_for_course_video(course, video, user, link)
                qr.title = title
                elapsed = time.perf_counter() - action_started
                record_functional_test(
                    "QR_SINGLE", "Tạo một mã QR", True, owner_id=user.id,
                    note=f"Video: {video.title}; môn học/ mô đun: {course.name}; tạo mới: {was_created}."
                )
                record_webapp_experiment(
                    user.id, "TAO_QR_RIENG", elapsed, operations_count=1, success=True,
                    note=f"Video: {video.title}; tạo mới: {was_created}",
                    processing_seconds=(qr.processing_seconds if was_created else 0.0),
                )
                db.session.commit()
                if was_created:
                    flash("Đã tạo mã QR động thành công.", "success")
                else:
                    flash("Video này đã có mã QR trong môn học/ mô đun; hệ thống không tạo trùng.", "info")
            else:
                t0 = time.perf_counter()
                slug = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:12]
                qr = QrCode(owner_id=user.id, course_id=None, slug=slug, title=title, target_type="video")
                db.session.add(qr)
                db.session.flush()
                db.session.add(QrTargetHistory(qr_id=qr.id, video_id=video.id, changed_by=user.id))
                qr.processing_seconds = round(time.perf_counter() - t0, 4)
                elapsed = time.perf_counter() - action_started
                record_functional_test(
                    "QR_SINGLE", "Tạo một mã QR", True, owner_id=user.id, note=f"Video: {video.title}; không gắn môn học/ mô đun."
                )
                record_webapp_experiment(
                    user.id, "TAO_QR_RIENG", elapsed, operations_count=1, success=True,
                    note=f"Video: {video.title}; không gắn môn học/ mô đun", processing_seconds=qr.processing_seconds
                )
                db.session.commit()
                flash("Đã tạo mã QR động thành công.", "success")
            return redirect(url_for("qr_page"))

        selected_course_id = request.args.get("course_id", type=int)
        # Bộ lọc cũ course_id=0 (Chưa gán) đã bỏ khỏi giao diện.
        # Redirect các đường dẫn lưu trước đây sang Tất cả để bộ lọc phản ánh đúng danh sách.
        if selected_course_id == 0:
            return redirect(url_for("qr_page"))
        source = request.args.get("source", "all")
        if source not in {"all", "own", "shared"}:
            abort(400)
        courses = Course.query.filter(Course.active.is_(True), or_(
            Course.owner_id == user.id, Course.id.in_(shared_qr_course_ids(user.id))
        )).order_by(Course.name, Course.id).all()
        selected_course = None
        if selected_course_id is not None and selected_course_id < 0:
            abort(404)
        if selected_course_id and selected_course_id > 0:
            selected_course = next((c for c in courses if c.id == selected_course_id), None)
            if not selected_course:
                abort(403)
        all_qrs = (QrCode.query.filter(readable_qr_scope(user.id, source), QrCode.active.is_(True))
                   .order_by(QrCode.created_at.desc()).all())
        # Bộ lọc kho QR chỉ liệt kê môn còn QR đang hoạt động.
        # Không thay đổi danh mục môn học hoặc liên kết gán học liệu.
        active_qr_course_ids = {q.course_id for q in all_qrs if q.course_id is not None}
        courses = [c for c in courses if c.id in active_qr_course_ids]
        if selected_course_id is not None and selected_course_id not in active_qr_course_ids:
            return redirect(url_for("qr_page"))
        if selected_course_id is None:
            qrs = all_qrs
        else:
            qrs = [q for q in all_qrs if q.course_id == selected_course_id]
        # Đồng bộ tên QR theo đúng tiêu đề nguồn hiện tại: video hoặc playlist.
        title_changed = False
        for existing_qr in all_qrs:
            if not qr_managed_by_user(existing_qr, user):
                continue
            if existing_qr.is_playlist:
                if existing_qr.playlist and existing_qr.playlist.title:
                    exact_title = existing_qr.playlist.title[:255]
                else:
                    exact_title = existing_qr.title
            else:
                target = existing_qr.current_target
                exact_title = target.video.title[:255] if target and target.video and target.video.title else existing_qr.title
            if existing_qr.title != exact_title:
                existing_qr.title = exact_title
                title_changed = True
        if title_changed:
            db.session.commit()

        qr_needs_review = set()
        for q in qrs:
            if qr_managed_by_user(q, user) and q.course_id and not q.is_playlist:
                target = active_video_for_qr(q)
                if target and (not video_accessible_to_lecturer(target, user) or
                               not CourseVideo.query.filter_by(course_id=q.course_id, video_id=target.id).first()):
                    qr_needs_review.add(q.id)
        # Danh sách video thay thế vẫn cần cho nút Đổi video đích trong Kho mã QR.
        videos = visible_video_query(user).filter(
            Video.is_available.is_(True), Video.privacy_status != "private",
            Video.embeddable.isnot(False)
        ).order_by(Video.title).all()
        replacement_playlists = visible_playlist_query(user).order_by(Playlist.title).all()
        return render_template(
            "qr.html", qr_needs_review=qr_needs_review, qrs=qrs, videos=videos, courses=courses,
            replacement_playlists=replacement_playlists,
            selected_course=selected_course, selected_course_id=selected_course_id,
            source=source, managed_qr_ids={q.id for q in qrs if qr_managed_by_user(q, user)},
            own_qr_count=QrCode.query.filter(managed_qr_scope(user.id), QrCode.active.is_(True)).count(),
            total_qrs=len(all_qrs),
            # Các QR đã ngừng sử dụng vẫn được giữ trong PostgreSQL để tra cứu lịch sử,
            # nhưng không được tính vào tổng QR hiện có trên giao diện.
            inactive_qr_count=QrCode.query.filter(
                managed_qr_scope(user.id), QrCode.active.is_(False)).count(),
            filtered_qr_count=len(qrs),
            playlist_qr_count=sum(1 for q in all_qrs if q.is_playlist),
            video_qr_count=sum(1 for q in all_qrs if not q.is_playlist),
        )

    @app.post("/qr/playlist")
    @login_required
    def create_playlist_qr():
        user = current_user()
        link_id = request.form.get("course_playlist_id", type=int)
        link = db.session.get(CoursePlaylist, link_id) if link_id else None
        if not link or not link.active or not link.course.active or not course_owned_by_user(link.course, user):
            abort(403)
        if not link.playlist or not link.playlist.is_available:
            flash("Playlist hiện không còn khả dụng trên YouTube. Hãy đồng bộ lại kênh hoặc chọn playlist khác.", "warning")
            return redirect(url_for("qr_page"))
        if link.playlist.channel.user_id != user.id and not (link.qr and link.qr.active):
            flash("Playlist này thuộc kênh của giảng viên trước, không thể tạo QR mới khi chưa kết nối nguồn. Các QR cũ vẫn hoạt động.", "warning")
            return redirect(url_for("qr_page"))
        qr, was_created = create_qr_for_course_playlist(link.course, link.playlist, user, link)
        record_functional_test(
            "QR_PLAYLIST_SINGLE", "Tạo mã QR cho một playlist", True, owner_id=user.id,
            note=f"Môn học/ mô đun: {link.course.name}; playlist: {link.playlist.title}; tạo mới: {was_created}."
        )
        db.session.commit()
        flash("Đã tạo mã QR playlist thành công." if was_created else "Playlist này đã có mã QR trong môn học/ mô đun; hệ thống không tạo trùng.", "success" if was_created else "info")
        return redirect(url_for("qr_page"))


    def qr_action_destination(qr, fallback="qr"):
        """Redirect back to originating library row, never to a supplied external URL."""
        if request.form.get("return_to") == "videos":
            row = request.form.get("library_row", "")
            if re.fullmatch(r"(?:video|playlist)-[0-9]+", row):
                return videos_library_return(row, request.form.get("return_query", ""))
        return url_for("qr_page")

    @app.post("/qr/<int:qr_id>/retarget-playlist")
    @login_required
    def qr_retarget_playlist(qr_id):
        """Thay playlist đích cho QR cũ, giữ slug và toàn bộ nhật ký quét/xem.

        Tuyệt đối không sửa youtube_playlist_id của playlist cũ: playlist và
        các phiên xem trước đó cần được giữ làm chứng cứ lịch sử.
        """
        qr = db.session.get(QrCode, qr_id) or abort(404)
        user = current_user()
        if not qr_managed_by_user(qr, user):
            abort(403)
        if not qr.active or not qr.is_playlist or not qr.course_id:
            abort(404)
        playlist_id = request.form.get("playlist_id", type=int)
        replacement = (visible_playlist_query(user).filter(Playlist.id == playlist_id).first()
                       if playlist_id else None)
        if replacement is None:
            flash("Playlist thay thế không khả dụng hoặc không thuộc kênh YouTube đang kết nối.", "warning")
            return redirect(qr_action_destination(qr))
        old_playlist = qr.playlist
        if old_playlist and old_playlist.id == replacement.id:
            flash("Playlist được chọn đang là đích hiện tại; mã QR không thay đổi.", "info")
            return redirect(qr_action_destination(qr))
        if not replacement.video_links:
            flash("Playlist thay thế chưa có video học liệu được đồng bộ. Hãy kiểm tra playlist và đồng bộ lại YouTube.", "warning")
            return redirect(qr_action_destination(qr))
        course = qr.course
        if not course or not course.active or not course_owned_by_user(course, user):
            abort(403)
        old_link = CoursePlaylist.query.filter_by(qr_id=qr.id).first()
        if old_link and old_link.course_id != course.id:
            abort(409)
        new_link = CoursePlaylist.query.filter_by(
            course_id=course.id, playlist_id=replacement.id).first()
        if new_link and new_link.qr_id and new_link.qr_id != qr.id:
            assigned = db.session.get(QrCode, new_link.qr_id)
            if assigned and assigned.active:
                flash("Playlist thay thế đã có mã QR riêng trong môn học/mô đun này. Hãy chọn playlist khác để tránh trùng.", "warning")
                return redirect(qr_action_destination(qr))
        existing_qr = (QrCode.query.filter(
            QrCode.course_id == course.id, QrCode.playlist_id == replacement.id,
            QrCode.target_type == "playlist", QrCode.active.is_(True), QrCode.id != qr.id
        ).first())
        if existing_qr:
            flash("Playlist mới đang được sử dụng bởi một mã QR khác của môn học/mô đun.", "warning")
            return redirect(qr_action_destination(qr))

        old_title = old_playlist.title if old_playlist else qr.title
        old_id = old_playlist.id if old_playlist else None
        if not new_link:
            new_link = CoursePlaylist(course_id=course.id, playlist_id=replacement.id,
                                      added_by=user.id, active=True)
            db.session.add(new_link)
            db.session.flush()
        else:
            new_link.active = True
        # Chỉ gỡ liên kết QR; dữ liệu playlist cũ vẫn tồn tại, không xóa
        # thông tin lịch sử hay thay đổi những mã QR thuộc môn học khác.
        if old_link and old_link.id != new_link.id:
            old_link.qr_id = None
            old_link.active = False
        new_link.qr_id = qr.id
        qr.playlist_id = replacement.id
        qr.title = (replacement.title or qr.title)[:255]
        db.session.add(EditHistory(
            entity_kind="qr_playlist", entity_id=qr.id, field="playlist_target",
            old_value=f"{old_id or ''} | {old_title}"[:500],
            new_value=f"{replacement.id} | {replacement.title}"[:500], changed_by=user.id,
        ))
        # Cập nhật video kế thừa từ playlist của môn học đích. Các ScanLog,
        # WatchSession, lịch sử tạo QR và QR.slug hoàn toàn không bị thay đổi.
        reconcile_course_videos_from_playlists(course, user)
        record_functional_test(
            "QR_PLAYLIST_RETARGET", "Đổi playlist đích của mã QR", True,
            owner_id=user.id,
            note=f"Mã QR {qr.slug}; playlist cũ: {old_title}; playlist mới: {replacement.title}.",
        )
        db.session.commit()
        flash("Đã đổi playlist đích. Mã QR và đường dẫn đã phát hành được giữ nguyên; lịch sử quét/xem không thay đổi.", "success")
        return redirect(qr_action_destination(qr))

    @app.post("/qr/<int:qr_id>/retarget")
    @login_required
    def qr_retarget(qr_id):
        qr = db.session.get(QrCode, qr_id) or abort(404)
        user = current_user()
        if not qr_managed_by_user(qr, user):
            abort(403)
        if not qr.active:
            abort(404)
        if qr.is_playlist:
            flash("Mã QR playlist tự cập nhật theo nội dung playlist sau mỗi lần đồng bộ YouTube; không đổi video đích theo cách này.", "info")
            return redirect(qr_action_destination(qr))
        video_id = request.form.get("video_id", type=int)
        video = visible_video_query(user).filter(Video.id == video_id).first() if video_id else None
        if not video:
            abort(403)
        if not video_is_usable(video):
            flash("Video mới chưa đủ điều kiện sử dụng.", "warning")
            return redirect(qr_action_destination(qr))
        linked = CourseVideo.query.filter_by(qr_id=qr.id).first()
        if qr.course_id and not linked:
            course = db.session.get(Course, qr.course_id)
            if not course or course.owner_id != user.id:
                abort(403)
            target_link = CourseVideo.query.filter_by(course_id=course.id, video_id=video.id).first()
            if not target_link:
                target_link = CourseVideo(course_id=course.id, video_id=video.id,
                                          added_by=user.id, manual_added=True)
                db.session.add(target_link)
                db.session.flush()
            if target_link.qr_id and target_link.qr_id != qr.id:
                flash("Video đích đã có QR riêng ở môn học này.", "warning")
                return redirect(qr_action_destination(qr))
            target_link.manual_added = True
            target_link.qr_id = qr.id
            linked = target_link
        if linked and linked.video_id != video.id:
            duplicate = CourseVideo.query.filter_by(course_id=linked.course_id, video_id=video.id).first()
            if duplicate and duplicate.id != linked.id:
                if duplicate.qr_id and duplicate.qr_id != qr.id:
                    flash("Video mới đã có một mã QR khác trong cùng môn học/ mô đun; không thể tạo liên kết trùng.", "warning")
                    return redirect(qr_action_destination(qr))
                db.session.delete(duplicate)
                db.session.flush()
            linked.video_id = video.id
            linked.manual_added = True  # GV đã chọn đích thủ công; không tự xóa khi playlist thay đổi.
        now = utcnow()
        old = qr.current_target
        if old:
            old.active_to = now
        db.session.add(QrTargetHistory(qr_id=qr.id, video_id=video.id, active_from=now, changed_by=user.id))
        qr.title = (video.title or qr.title)[:255]
        record_functional_test(
            "QR_RETARGET", "Đổi video đích của mã QR", True, owner_id=user.id,
            note=f"QR {qr.slug}; video mới: {video.title}."
        )
        db.session.commit()
        flash("Đã đổi video đích. Mã QR và đường dẫn không thay đổi.", "success")
        return redirect(qr_action_destination(qr))

    @app.post("/qr/<int:qr_id>/delete")
    @login_required
    def delete_qr(qr_id):
        """Ngừng sử dụng một QR nhưng giữ log/lịch sử để phục vụ nghiên cứu."""
        qr = db.session.get(QrCode, qr_id) or abort(404)
        user = current_user()
        if not qr_managed_by_user(qr, user):
            abort(403)
        if not qr.active:
            flash("Mã QR này đã được xóa khỏi danh sách sử dụng.", "info")
            return redirect(qr_action_destination(qr))
        ensure_research_comparison_schema()
        qr.active = False
        reconcile_deleted_qr_measurements([qr.id])
        # Gỡ liên kết hiện hành để video trong môn học/ mô đun có thể tạo một QR mới nếu cần.
        for link in CourseVideo.query.filter_by(qr_id=qr.id).all():
            link.qr_id = None
        for link in CoursePlaylist.query.filter_by(qr_id=qr.id).all():
            link.qr_id = None
        db.session.commit()
        flash(
            f"Đã xóa mã QR “{qr.title}” khỏi danh sách sử dụng. Lịch sử quét/xem trước đây vẫn được giữ nguyên.",
            "success",
        )
        return redirect(qr_action_destination(qr))

    @app.post("/qr/delete-all")
    @login_required
    def delete_all_qrs():
        user = current_user()
        # Reset toàn bộ QR và số đo liên quan trong phạm vi quản lý hiện tại,
        # kể cả QR đã ngừng hoạt động từ các lần xóa trước.
        ensure_research_comparison_schema()
        qrs = QrCode.query.filter(managed_qr_scope(user.id)).all()
        qr_ids = [q.id for q in qrs]
        qr_set = set(qr_ids)
        course_ids = {r[0] for r in db.session.query(Course.id).filter(
            Course.owner_id == user.id).all()}
        pairs = ResearchComparisonPair.query.filter(or_(
            ResearchComparisonPair.lecturer_id == user.id,
            ResearchComparisonPair.course_id.in_(course_ids),
        )).all()
        removed_pairs = 0
        for pair in pairs:
            linked = set(research_created_qr_ids(pair)) | set(research_saved_qr_ids(pair))
            if linked.intersection(qr_set) or (
                pair.lecturer_id == user.id and pair.course_id in course_ids
                and (pair.measurement_started_at is not None
                     or pair.webapp_operations is not None
                     or pair.webapp_seconds is not None)
            ):
                db.session.delete(pair)
                removed_pairs += 1
        if qr_ids:
            watch_ids = [r[0] for r in db.session.query(WatchSession.id).filter(
                WatchSession.qr_id.in_(qr_ids)).all()]
            if watch_ids:
                WatchEvent.query.filter(WatchEvent.watch_session_id.in_(watch_ids)).delete(
                    synchronize_session=False)
            WatchSession.query.filter(WatchSession.qr_id.in_(qr_ids)).delete(synchronize_session=False)
            ScanLog.query.filter(ScanLog.qr_id.in_(qr_ids)).delete(synchronize_session=False)
            QrTargetHistory.query.filter(QrTargetHistory.qr_id.in_(qr_ids)).delete(synchronize_session=False)
            CourseVideo.query.filter(CourseVideo.qr_id.in_(qr_ids)).update(
                {CourseVideo.qr_id: None}, synchronize_session=False)
            CoursePlaylist.query.filter(CoursePlaylist.qr_id.in_(qr_ids)).update(
                {CoursePlaylist.qr_id: None}, synchronize_session=False)
            QrCode.query.filter(QrCode.id.in_(qr_ids)).delete(synchronize_session=False)
        # Bản ghi tổng hợp cũ không có QR ID; chỉ xóa số đo QR của tài khoản này.
        ExperimentRun.query.filter(
            ExperimentRun.owner_id == user.id,
            ExperimentRun.mode == "webapp",
            ExperimentRun.task_key.in_(list(RESEARCH_COMPARISON_TASK_MAP)),
        ).delete(synchronize_session=False)
        db.session.commit()
        session.pop("research_measurement_id", None)
        session.pop("research_measurement_nonce", None)
        flash(f"Đã xóa {len(qr_ids)} mã QR (kể cả mã cũ) và {removed_pairs} lượt đo liên quan. Có thể bắt đầu đo lại.", "success")
        return redirect(url_for("qr_page"))

    @app.post("/qr/delete-course/<int:course_id>")
    @login_required
    def delete_course_qrs(course_id):
        """Xóa QR và số đo chỉ trong môn học được chọn; không bỏ gán học liệu."""
        user = current_user()
        course = db.session.get(Course, course_id) or abort(404)
        if not course.active or not course_owned_by_user(course, user):
            abort(403)
        ensure_research_comparison_schema()
        qrs = QrCode.query.filter(managed_qr_scope(user.id),
                                  QrCode.course_id == course.id).all()
        qr_ids = [q.id for q in qrs]
        qr_set = set(qr_ids)
        pairs = ResearchComparisonPair.query.filter(or_(ResearchComparisonPair.course_id == course.id,
            ResearchComparisonPair.lecturer_id == user.id)).all()
        removed_pairs = 0
        removed_pair_ids = set()
        for pair in pairs:
            linked = set(research_created_qr_ids(pair)) | set(research_saved_qr_ids(pair))
            breakdown = research_course_breakdown(pair)
            if len(breakdown) > 1 and linked.intersection(qr_set):
                remaining = QrCode.query.filter(
                    QrCode.id.in_(linked - qr_set), QrCode.active.is_(True)).first()
                if remaining is None:
                    db.session.delete(pair)
                    removed_pairs += 1
                else:
                    pair.active = False
                    pair.void_reason = "Đã xóa QR một môn trong lượt đo chung; không thể tách thời gian/thao tác."
                removed_pair_ids.add(pair.id)
                continue
            if pair.course_id != course.id:
                continue
            if linked.intersection(qr_set) or (
                pair.measurement_started_at is not None
                or pair.measurement_finished_at is not None
                or pair.webapp_operations is not None
                or pair.webapp_seconds is not None
            ):
                removed_pair_ids.add(pair.id)
                db.session.delete(pair)
                removed_pairs += 1
        if qr_ids:
            watch_ids = [r[0] for r in db.session.query(WatchSession.id).filter(
                WatchSession.qr_id.in_(qr_ids)).all()]
            if watch_ids:
                WatchEvent.query.filter(WatchEvent.watch_session_id.in_(watch_ids)).delete(
                    synchronize_session=False)
            WatchSession.query.filter(WatchSession.qr_id.in_(qr_ids)).delete(synchronize_session=False)
            ScanLog.query.filter(ScanLog.qr_id.in_(qr_ids)).delete(synchronize_session=False)
            QrTargetHistory.query.filter(QrTargetHistory.qr_id.in_(qr_ids)).delete(synchronize_session=False)
            CourseVideo.query.filter(CourseVideo.qr_id.in_(qr_ids)).update(
                {CourseVideo.qr_id: None}, synchronize_session=False)
            CoursePlaylist.query.filter(CoursePlaylist.qr_id.in_(qr_ids)).update(
                {CoursePlaylist.qr_id: None}, synchronize_session=False)
            QrCode.query.filter(QrCode.id.in_(qr_ids)).delete(synchronize_session=False)
        # ExperimentRun cũ không có course_id/QR ID: không xóa nhầm số liệu môn khác.
        course_name = course.name
        db.session.commit()
        if session.get("research_measurement_id") in removed_pair_ids:
            session.pop("research_measurement_id", None)
            session.pop("research_measurement_nonce", None)
        flash(f"Đã xóa {len(qr_ids)} mã QR và {removed_pairs} lượt đo liên quan của môn {course_name}.", "success")
        return redirect(url_for("qr_page"))

    @app.get("/qr/<int:qr_id>/png")
    @login_required
    def qr_png(qr_id):
        qr = db.session.get(QrCode, qr_id) or abort(404)
        user = current_user()
        if not qr_readable_by_user(qr, user):
            abort(403)
        if not qr.active:
            abort(404)
        img = generate_branded_qr(qr)
        bio = io.BytesIO()
        img.save(bio, format="PNG")
        bio.seek(0)
        return send_file(bio, mimetype="image/png", as_attachment=True, download_name=qr_download_name(qr))

    @app.get("/qr/download-all.zip")
    @login_required
    def qr_download_all():
        """Xuất ZIP đúng phạm vi đang lọc; khi xem tất cả, chia thư mục theo MH/MĐ.

        Tên thư mục có mã môn để tách được những môn có tên giống nhau.
        Chỉ QR được quản lý theo phân quyền hiện hành mới có trong ZIP.
        """
        user = current_user()
        selected = request.args.get("course_id", type=int)
        if request.args.get("course_id") not in (None, "") and selected is None:
            abort(400)
        if selected is not None and selected < 0:
            abort(404)
        source = request.args.get("source", "all")
        if source not in {"all", "own", "shared"}:
            abort(400)
        course = None
        if selected and selected > 0:
            course = db.session.get(Course, selected) or abort(404)
            if not course.active or not (course_owned_by_user(course, user) or shared_qr_course_ids(user.id).filter(Course.id == course.id).first()):
                abort(403)
        qry = QrCode.query.filter(readable_qr_scope(user.id, source), QrCode.active.is_(True))
        if selected is not None:
            qry = qry.filter(QrCode.course_id == selected if selected > 0 else QrCode.course_id.is_(None))
        qrs = qry.order_by(QrCode.course_id, QrCode.created_at, QrCode.id).all()
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "files": [{"id": q.id, "measurable": qr_managed_by_user(q, user)} for q in qrs]})
        bio = io.BytesIO()
        used_names = set()
        with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as zf:
            for q in qrs:
                # Có thể lọc tất cả: các môn được nhóm theo mã môn, QR chưa gán tách riêng.
                folder = (safe_filename(f"{q.course.code}_{q.course.name}")
                          if q.course else "Chua_gan_mon_hoc")
                img = generate_branded_qr(q)
                png = io.BytesIO()
                img.save(png, format="PNG")
                name = f"{folder}/{qr_download_name(q)}"
                if name in used_names:
                    stem, ext = os.path.splitext(name)
                    name = f"{stem}_{q.slug}{ext}"
                used_names.add(name)
                zf.writestr(name, png.getvalue())
        bio.seek(0)
        filename = (f"Ma_QR_{safe_filename(course.code)}.zip" if course else
                    "Ma_QR_chua_gan_mon.zip" if selected == 0 else "Ma_QR_theo_mon_hoc.zip")
        return send_file(bio, mimetype="application/zip", as_attachment=True, download_name=filename)

    @app.get("/q/<slug>")
    def public_qr(slug):
        qr = QrCode.query.filter_by(slug=slug).first_or_404()
        if not qr.active:
            return render_template("viewer_error.html", qr=qr,
                message="Mã QR này đã ngừng sử dụng. Vui lòng liên hệ giảng viên để nhận học liệu mới."), 410
        signed_in_user = current_user()

        # "Mở thử" dành cho GV/Quản trị viên đã đăng nhập: bỏ qua màn hình nhận diện
        # và không ghi lượt quét/thời lượng xem vào dữ liệu thực nghiệm.
        preview_mode = bool(
            request.args.get("preview") == "1"
            and signed_in_user
            and (signed_in_user.role == "admin" or qr_readable_by_user(qr, signed_in_user))
        )
        tracking_enabled = not preview_mode

        if preview_mode:
            pcode = signed_in_user.lecturer_code or "XEM-THU"
            role = "GV"
            class_code = None
            viewer_identity = "Chế độ xem thử"
        elif signed_in_user and signed_in_user.lecturer_code:
            # Quản trị viên đồng thời là GV. Lượt quét của GV không đưa vào thống kê SV.
            if not signed_in_user.lecturer_code:
                return render_template("viewer_error.html", qr=qr,
                                       message="Vui lòng hoàn tất thông tin giảng viên để được cấp mã định danh tự động."), 403
            pcode = signed_in_user.lecturer_code
            role = "GV"
            class_code = None
            viewer_identity = pcode
            session["participant_code"] = pcode
            session["participant_role"] = "GV"
            session["participant_class_code"] = ""
        elif signed_in_user and signed_in_user.role == "admin":
            # Quản trị viên kiểm tra QR nhưng không tạo dữ liệu người học giả.
            pcode = "QUAN-TRI"
            role = "GV"
            class_code = None
            viewer_identity = "Quản trị viên"
            tracking_enabled = False
        else:
            # Mỗi lượt mở QR mới cần SV tự chọn lớp và tên để hạn chế dùng nhầm
            # phiên người xem trên thiết bị dùng chung. Bước chuyển về từ biểu mẫu
            # nhận diện được đánh dấu một lần trong phiên, không dùng cho QR khác.
            session_code = session.get("participant_code") if session.get("participant_role") == "SV" else None
            just_identified = (session.pop("identified_for_qr", None) == slug)
            resolved_class = None
            if session_code and just_identified:
                school_class = SchoolClass.query.filter_by(code=session.get("participant_class_code"), active=True).first()
                student = Student.query.filter_by(student_code=normalize_student_code(session_code)).first()
                if school_class and student:
                    _, resolved_class, resolve_error = validate_student_selection_for_qr(
                        qr, school_class.id, student.id, school_class.name)
                    if resolve_error:
                        session_code = None
                else:
                    session_code = None
            else:
                session_code = None
            if not session_code:
                session["identify_next"] = url_for("public_qr", slug=slug)
                session["identify_qr_slug"] = slug
                message = session.pop("identify_error", None)
                classes = eligible_classes_for_qr(qr)
                class_choices = [{"id": cls.id, "name": cls.name} for cls in classes]
                return render_template("identify.html", qr=qr, message=message,
                                       class_choices=class_choices)
            pcode = normalize_student_code(session_code)
            role = "SV"
            class_code = resolved_class.code
            viewer_identity = pcode
            session["participant_class_code"] = class_code
            session["participant_qr_slug"] = slug

        if qr.is_playlist:
            playlist = qr.playlist
            links = PlaylistVideo.query.filter_by(playlist_id=playlist.id).order_by(PlaylistVideo.position.asc().nullslast(), PlaylistVideo.id).all() if playlist else []
            videos = [link.video for link in links if video_is_usable(link.video)]
            unavailable_count = max(0, len(links) - len(videos))
            success = bool(playlist and playlist.is_available and videos)
            if tracking_enabled:
                cutoff = utcnow() - timedelta(seconds=30)
                existing = ScanLog.query.filter(
                    ScanLog.participant_code == pcode,
                    ScanLog.qr_id == qr.id,
                    ScanLog.scanned_at >= cutoff,
                ).first()
                if not existing:
                    db.session.add(ScanLog(
                        participant_code=pcode, role=role, class_code=class_code,
                        course_id=qr.course_id, qr_id=qr.id, video_id=None, success=success,
                    ))
                    record_functional_test(
                        "QR_PLAYLIST_SCAN", "Quét mã QR playlist và mở học liệu", success, owner_id=(qr.course.owner_id if qr.course else qr.owner_id),
                        note=(f"{playlist.title if playlist else qr.title} – "
                              f"{qr.course.name if qr.course else 'Chưa xác định môn học/mô đun'}"),
                        participant_code=pcode if role == "SV" else None,
                        participant_class_code=class_code if role == "SV" else None,
                    )
                    db.session.commit()
            if not playlist:
                return render_template("viewer_error.html", qr=qr, message="Mã QR playlist chưa có playlist đích. Vui lòng liên hệ giảng viên phụ trách."), 404
            if not playlist.is_available:
                return render_template("viewer_error.html", qr=qr, message="Playlist đích đã bị xóa hoặc không còn khả dụng trên YouTube. Mã QR vẫn được giữ nguyên để giảng viên xử lý trong hệ thống."), 409
            if not videos:
                return render_template("viewer_error.html", qr=qr, message="Playlist hiện chưa có video nào đủ điều kiện phát trong trang học liệu. Vui lòng liên hệ giảng viên phụ trách."), 409
            return render_template(
                "playlist_viewer.html", qr=qr, playlist=playlist, videos=videos,
                unavailable_count=unavailable_count, preview_mode=preview_mode,
                tracking_enabled=tracking_enabled, viewer_identity=viewer_identity,
                student_viewer=(role == "SV"),
            )

        video = active_video_for_qr(qr)
        success = bool(video and video.is_available and video.embeddable is not False and video.privacy_status != "private")
        if tracking_enabled:
            cutoff = utcnow() - timedelta(seconds=30)
            existing = ScanLog.query.filter(
                ScanLog.participant_code == pcode,
                ScanLog.qr_id == qr.id,
                ScanLog.scanned_at >= cutoff,
            ).first()
            if not existing:
                db.session.add(ScanLog(
                    participant_code=pcode, role=role, class_code=class_code,
                    course_id=qr.course_id,
                    qr_id=qr.id,
                    video_id=video.id if video else None,
                    success=success,
                ))
                record_functional_test(
                    "QR_SCAN", "Quét mã QR và mở học liệu", success, owner_id=(qr.course.owner_id if qr.course else qr.owner_id),
                    note=(f"{video.title if video else qr.title} – "
                          f"{qr.course.name if qr.course else 'Chưa xác định môn học/mô đun'}"),
                    participant_code=pcode if role == "SV" else None,
                    participant_class_code=class_code if role == "SV" else None,
                )
                db.session.commit()

        if not video:
            return render_template("viewer_error.html", qr=qr, message="Mã QR chưa được gán video đích. Vui lòng liên hệ giảng viên phụ trách."), 404
        if not success:
            if not video.is_available:
                message = "Video đích đã bị xóa hoặc không còn tồn tại trên YouTube. Mã QR vẫn được giữ nguyên để giảng viên có thể thay video mới mà không phải phát hành lại mã QR."
            elif video.privacy_status == "private":
                message = "Video đích hiện đang ở chế độ riêng tư. Mã QR vẫn được giữ nguyên; giảng viên cần đổi quyền video hoặc cập nhật video thay thế."
            elif video.embeddable is False:
                message = "Video đích hiện không cho phép phát nhúng. Mã QR vẫn được giữ nguyên; giảng viên có thể cập nhật một video thay thế phù hợp."
            else:
                message = f"Video hiện không thể phát trong trang học liệu ({video.status_label}). Mã QR vẫn được giữ nguyên để có thể cập nhật video đích."
            return render_template("viewer_error.html", qr=qr, message=message), 409
        return render_template(
            "viewer.html", qr=qr, video=video, preview_mode=preview_mode,
            tracking_enabled=tracking_enabled, viewer_identity=viewer_identity,
            student_viewer=(role == "SV"),
        )


    @app.get("/q/<slug>/students")
    def qr_class_students(slug):
        """Chỉ trả họ tên, mã SV đang học của một lớp được gán cho QR hợp lệ."""
        qr = QrCode.query.filter_by(slug=slug, active=True).first_or_404()
        class_id = request.args.get("class_id", type=int)
        allowed_ids = {row.id for row in eligible_classes_for_qr(qr)}
        if not class_id or class_id not in allowed_ids:
            response = jsonify({"students": [], "error": "Lớp không thuộc học liệu được giao."})
            response.status_code = 400
        else:
            school_class = db.session.get(SchoolClass, class_id)
            students = current_students_in_class(school_class)
            response = jsonify({"students": [
                {"id": student.id, "name": student.full_name,
                 "short_code": (re.sub(r"\D", "", student.student_code) or student.student_code)[-3:]}
                for student in students
            ]})
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/identify")
    def identify():
        nxt = session.get("identify_next") or url_for("index")
        slug = session.get("identify_qr_slug")
        qr = QrCode.query.filter_by(slug=slug, active=True).first() if slug else None
        if not qr:
            session["identify_error"] = "Không xác định được mã QR đang truy cập. Vui lòng quét lại mã QR."
            return redirect(nxt)
        class_id = request.form.get("school_class_id", type=int)
        student_id = request.form.get("student_id", type=int)
        class_name = request.form.get("class_name", "")
        if not class_id or not student_id:
            session["identify_error"] = "Vui lòng chọn tên lớp và họ tên sinh viên trong danh sách."
            return redirect(nxt)
        student, school_class, error = validate_student_selection_for_qr(
            qr, class_id, student_id, class_name)
        if error:
            session["identify_error"] = error
            return redirect(nxt)
        session["participant_code"] = student.student_code
        session["participant_role"] = "SV"
        session["participant_class_code"] = school_class.code
        session["participant_qr_slug"] = slug
        session["identified_for_qr"] = slug
        session.pop("identify_qr_slug", None)
        session.pop("identify_error", None)
        session.pop("identify_next", None)
        return redirect(nxt)

    @app.post("/participant/reset")
    def participant_reset():
        for k in ("participant_code", "participant_role", "participant_class_code",
                  "participant_qr_slug", "identified_for_qr"):
            session.pop(k, None)
        return redirect(request.referrer or url_for("index"))

    @app.post("/api/watch/start")
    def watch_start():
        data = request.get_json(silent=True) or {}
        slug = data.get("slug")
        qr = QrCode.query.filter_by(slug=slug, active=True).first_or_404()
        if not session.get("participant_code"):
            return jsonify({"error": "missing_participant_or_video"}), 400
        if session.get("participant_role") == "SV" and session.get("participant_qr_slug") != slug:
            return jsonify({"error": "Vui lòng xác nhận lại lớp và tên sinh viên cho mã QR này."}), 403

        if session.get("participant_role") == "SV" and not SchoolClass.query.filter_by(
                active=True, code=session.get("participant_class_code")).first():
            return jsonify({"error": "Lớp không còn hoạt động."}), 403
        if qr.is_playlist:
            video_id = data.get("video_id")
            try:
                video_id = int(video_id)
            except (TypeError, ValueError):
                return jsonify({"error": "missing_playlist_video"}), 400
            link = (PlaylistVideo.query
                    .filter_by(playlist_id=qr.playlist_id, video_id=video_id)
                    .first())
            video = link.video if link else None
            if not video_is_usable(video):
                return jsonify({"error": "invalid_playlist_video"}), 400
        else:
            video = active_video_for_qr(qr)
            if not video:
                return jsonify({"error": "missing_participant_or_video"}), 400

        ws = WatchSession(
            session_key=secrets.token_urlsafe(24),
            participant_code=session["participant_code"],
            role=session.get("participant_role", "SV"),
            class_code=session.get("participant_class_code"),
            course_id=qr.course_id,
            qr_id=qr.id,
            video_id=video.id,
            duration_seconds=max(youtube_duration_seconds(video.duration_iso), safe_watch_number(data.get("duration"))),
        )
        db.session.add(ws)
        db.session.commit()
        # Cung cấp ngay trạng thái đã đạt trước đây để lần mở sau không làm tụt cấp.
        best_completed = False
        if ws.role == "SV":
            best_completed = db.session.query(best_watch_completed_expr(
                ws.participant_code, ws.video_id,
                current_app.config["COMPLETION_THRESHOLD"],
            )).scalar()
        return jsonify({"session_key": ws.session_key, "completed": bool(best_completed)})


    @app.post("/api/watch/event")
    def watch_event():
        data = request.get_json(silent=True) or {}
        key = data.get("session_key")
        ws = WatchSession.query.filter_by(session_key=key).first_or_404()
        if session.get("participant_code") != ws.participant_code:
            abort(403)
        event_type = (data.get("event_type") or "heartbeat").lower()[:24]
        state = (data.get("state") or "unknown").lower()[:16]
        position = safe_watch_number(data.get("position"))
        # Video đã đồng bộ có thời lượng tin cậy từ YouTube; có thể trình phát
        # chưa tải xong metadata khi gửi sự kiện đầu tiên nên trả về duration=0.
        source_duration = youtube_duration_seconds(ws.video.duration_iso if ws.video else None)
        duration = max(safe_watch_number(data.get("duration")),
                       safe_watch_number(ws.duration_seconds), source_duration)
        now = utcnow()
        counted = apply_watch_event(
            ws, event_type, state, position, duration, now,
            current_app.config["HEARTBEAT_SECONDS"],
            current_app.config["COMPLETION_THRESHOLD"],
        )

        db.session.add(WatchEvent(
            watch_session_id=ws.id,
            event_type=event_type,
            player_state=state,
            position=position,
            duration=duration,
            counted_seconds=counted,
        ))
        db.session.commit()
        # completed của một phiên giữ nguyên làm bằng chứng; trạng thái trả về
        # là thành tích TỐT NHẤT của SV ở video, kể cả lần xem lại chỉ một đoạn.
        best_completed = ws.completed
        if ws.role == "SV":
            best_completed = db.session.query(best_watch_completed_expr(
                ws.participant_code, ws.video_id,
                current_app.config["COMPLETION_THRESHOLD"],
            )).scalar()
        return jsonify({
            "ok": True,
            "estimated_watch_seconds": round(ws.estimated_watch_seconds, 1),
            "max_position": round(ws.max_position, 1),
            "completion_percent": round(ws.completion_percent, 1),
            "completed": bool(best_completed),
            "session_completed": ws.completed,
        })

    @app.get("/api/analytics/students")
    @login_required
    def analytics_student_options():
        """Danh sách chọn SV phụ thuộc môn/lớp; không trả về mã HSSV đầy đủ."""
        user = current_user()
        course_id = request.args.get("course_id", type=int)
        class_code = (request.args.get("class_code") or "").strip()
        students = analytics_students_for_filters(user, course_id, class_code).all()
        return jsonify({"students": [
            {"id": st.id, "label": f"{st.full_name} ({student_code_tail(st.student_code)})"}
            for st in students
        ]})

    @app.get("/analytics")
    @login_required
    def analytics():
        """Hoạt động GV/Quản trị viên và một bảng tổng hợp lượt quét - xem của SV.

        Không nhân bản dữ liệu trong PostgreSQL; đối chiếu phiên xem với lượt quét
        gần nhất trước thời điểm bắt đầu phiên của cùng SV, lớp và QR.
        """
        user = current_user()
        export_section = (request.args.get("export_xlsx") or "").strip()
        if export_section not in {"", "system", "lecturers", "scans", "videos"}:
            abort(400)
        course_q = Course.query.filter(Course.active.is_(True))
        qr_q = QrCode.query.filter(QrCode.active.is_(True), QrCode.course_id.in_(select(Course.id).where(Course.active.is_(True))))
        if user.role != "admin":
            course_q = course_q.filter(Course.owner_id == user.id)
            qr_q = qr_q.filter(managed_qr_scope(user.id))
        course_options = course_q.order_by(Course.name).all()
        qr_options = qr_q.order_by(QrCode.course_id, QrCode.title).all()
        if user.role == "admin":
            class_options = SchoolClass.query.filter(SchoolClass.active.is_(True)).order_by(SchoolClass.name).all()
        else:
            class_options = (SchoolClass.query.join(CourseClass, CourseClass.school_class_id == SchoolClass.id)
                .join(Course, CourseClass.course_id == Course.id)
                .filter(Course.owner_id == user.id, Course.active.is_(True),
                        CourseClass.active.is_(True), SchoolClass.active.is_(True))
                .distinct().order_by(SchoolClass.name).all())
        class_name_map = {c.code: c.name for c in SchoolClass.query.all()}
        for legacy in ClassGroup.query.all():
            class_name_map.setdefault(legacy.code, legacy.name)

        # Bộ lọc theo môn, lớp, học liệu và TÊN sinh viên; mã SV/QR đầy đủ chỉ dùng nội bộ.
        course_id = request.args.get("course_id", type=int)
        class_code = (request.args.get("class_code") or "").strip()
        qr_id = request.args.get("qr_id", type=int)
        status = (request.args.get("status") or "all").strip()
        if status not in {"all", "not_scanned", "not_completed", "roster_not_completed", "unwatched", "completed", "failed"}:
            status = "all"
        selected_course = next((c for c in course_options if c.id == course_id), None)
        selected_qr = next((q for q in qr_options if q.id == qr_id), None)
        selected_class = next((c for c in class_options if c.code == class_code), None)
        sv_page = max(1, request.args.get("sv_page", default=1, type=int))
        if class_code and not selected_class:
            # Không cho dùng mã lớp tùy ý ngoài quyền người dùng.
            class_code = "__unauthorized__"

        # Bộ chọn SV chỉ gồm các em đang học đúng môn/lớp được chọn:
        # môn -> lớp được gán môn; lớp -> SV của lớp; cả hai -> giao hai điều kiện.
        # Kiểm tra quyền GV ngay trong truy vấn, chỉ hiển thị 3 số cuối mã SV.
        student_options = analytics_students_for_filters(user, course_id, class_code).all()
        student_id = request.args.get("student_id", type=int)
        selected_student = next((st for st in student_options if st.id == student_id), None)
        selected_student_code = selected_student.student_code if selected_student else None
        # ID không thuộc phạm vi được phép: không trả về dữ liệu.
        invalid_student = student_id is not None and selected_student is None
        # Truy vấn tại máy chủ: chỉ tải 10 dòng đang xem, không đưa toàn bộ
        # nhật ký toàn trường vào bộ nhớ hay vào trang HTML.
        test_period = (request.args.get("sys_period") or "30").strip()
        test_feature = (request.args.get("sys_feature") or "").strip()
        test_result = (request.args.get("sys_result") or "all").strip()
        sys_actor_id = request.args.get("sys_actor", type=int)
        if user.role != "admin" and sys_actor_id is not None and sys_actor_id != user.id:
            abort(403)
        test_search = ""  # Không còn tra cứu theo học liệu ở mục hoạt động hệ thống.
        actor_query = User.query.filter(User.id.in_(
            db.session.query(FunctionalTestRun.owner_id).filter(
                FunctionalTestRun.source == "automatic",
                FunctionalTestRun.participant_code.is_(None),
                ~FunctionalTestRun.case_code.in_(["QR_SCAN", "QR_PLAYLIST_SCAN"]),
                ~historical_oauth_denial_clause(FunctionalTestRun),
                FunctionalTestRun.owner_id.isnot(None)
            )))
        if user.role != "admin":
            actor_query = actor_query.filter(User.id == user.id)
        system_actors = actor_query.order_by(User.name, User.email).all()
        test_from = (request.args.get("sys_from") or "").strip()
        test_to = (request.args.get("sys_to") or "").strip()
        test_page = max(1, request.args.get("sys_page", 1, type=int))
        test_query = FunctionalTestRun.query.filter_by(source="automatic").filter(
            FunctionalTestRun.participant_code.is_(None),
            ~FunctionalTestRun.case_code.in_(["QR_SCAN", "QR_PLAYLIST_SCAN"]),
            # Các lượt GV từ chối cấp quyền ở bản cũ đã bị ghi nhầm là
            # "Không đạt". Giữ bản ghi gốc để kiểm toán, chỉ loại khỏi KPI.
            ~historical_oauth_denial_clause(FunctionalTestRun),
        )
        if user.role != "admin":
            test_query = test_query.filter(FunctionalTestRun.owner_id == user.id)
        now = utcnow()
        if test_period == "today":
            test_query = test_query.filter(FunctionalTestRun.created_at >= datetime.combine(now.date(), datetime.min.time()))
        elif test_period in {"7", "30"}:
            test_query = test_query.filter(FunctionalTestRun.created_at >= now - timedelta(days=int(test_period)))
        elif test_period == "custom":
            try:
                if test_from:
                    test_query = test_query.filter(FunctionalTestRun.created_at >= datetime.combine(date.fromisoformat(test_from), datetime.min.time()))
                if test_to:
                    test_query = test_query.filter(FunctionalTestRun.created_at < datetime.combine(date.fromisoformat(test_to) + timedelta(days=1), datetime.min.time()))
            except ValueError:
                flash("Ngày lọc không hợp lệ; vui lòng chọn lại.", "warning")
        elif test_period != "all":
            test_period = "30"
            test_query = test_query.filter(FunctionalTestRun.created_at >= now - timedelta(days=30))
        if test_feature:
            test_query = test_query.filter(FunctionalTestRun.case_name == test_feature)
        if test_result == "pass":
            test_query = test_query.filter(FunctionalTestRun.passed.is_(True))
        elif test_result == "fail":
            test_query = test_query.filter(FunctionalTestRun.passed.is_(False))
        if sys_actor_id is not None:
            test_query = test_query.filter(FunctionalTestRun.owner_id == sys_actor_id)
        tests_total = test_query.count()
        tests_pass = test_query.filter(FunctionalTestRun.passed.is_(True)).count()
        tests_fail = tests_total - tests_pass
        test_rate = round(100 * tests_pass / tests_total, 1) if tests_total else None
        test_pages = max(1, (tests_total + 4) // 5)
        test_page = min(test_page, test_pages)
        test_sorted = test_query.order_by(FunctionalTestRun.created_at.desc(), FunctionalTestRun.id.desc())
        tests = (test_sorted.all() if export_section == "system" else
                 test_sorted.offset((test_page - 1) * 5).limit(5).all())
        test_page_numbers = list(range(max(1, test_page-2), min(test_pages, test_page+2)+1))
        test_feature_options = [row[0] for row in db.session.query(FunctionalTestRun.case_name)
                                .filter(FunctionalTestRun.source == "automatic", FunctionalTestRun.participant_code.is_(None),
                                        ~FunctionalTestRun.case_code.in_(["QR_SCAN", "QR_PLAYLIST_SCAN"]),
                                        ~historical_oauth_denial_clause(FunctionalTestRun))
                                .distinct().order_by(FunctionalTestRun.case_name).all()]
        test_rows = [{"test": t, "actor": (f"{t.owner.name or 'Giảng viên'} ({t.owner.email})" if t.owner else "Chưa xác định"),
                      "evidence": t.note or "—"} for t in tests]
        test_filter_args = {"sys_period": test_period, "sys_feature": test_feature,
                            "sys_result": test_result, "sys_actor": sys_actor_id or "",
                            "sys_from": test_from, "sys_to": test_to}

        # Không tính bản ghi quét mã hoặc xem video của SV vào hoạt động hệ thống.
        # Hai loại sự kiện này chỉ xuất hiện trong mục 2.
        
        pending_rows, pending_notice, participant_stats = [], "", None
        if status in {"not_scanned", "roster_not_completed"}:
            selected_class = next((c for c in class_options if c.code == class_code), None)
            if not selected_class or not selected_qr:
                pending_notice = "Vui lòng chọn lớp và tên học liệu để xác định chính xác danh sách sinh viên chưa tham gia."
            elif not selected_qr.course_id:
                pending_notice = "Học liệu chưa thuộc môn học/mô đun nên chưa xác định được danh sách lớp áp dụng."
            elif selected_course and selected_qr.course_id != selected_course.id:
                pending_notice = "Học liệu không thuộc môn học/mô đun đang chọn."
            elif not CourseClass.query.filter_by(course_id=selected_qr.course_id,
                                                  school_class_id=selected_class.id, active=True).first():
                pending_notice = "Lớp chưa được gán cho môn học/mô đun của học liệu đã chọn."
            else:
                today = utcnow().date()
                roster = (db.session.query(Student).join(ClassEnrollment, ClassEnrollment.student_id == Student.id)
                          .filter(ClassEnrollment.school_class_id == selected_class.id,
                                  ClassEnrollment.started_on <= today,
                                  or_(ClassEnrollment.ended_on.is_(None), ClassEnrollment.ended_on > today))
                          .distinct().order_by(Student.student_code).all())
                roster_codes = [s.student_code for s in roster]
                valid_scan_codes = set()
                completed_pairs = set()
                if roster_codes:
                    roster_scans = db.session.query(ScanLog.participant_code).filter(
                        ScanLog.role == "SV", ScanLog.qr_id == selected_qr.id,
                        ScanLog.class_code == selected_class.code, ScanLog.course_id == selected_qr.course_id,
                        ScanLog.success.is_(True), ScanLog.participant_code.in_(roster_codes))
                    roster_watches = db.session.query(WatchSession.participant_code, WatchSession.video_id).filter(
                        WatchSession.role == "SV", current_teaching_pair(WatchSession), WatchSession.video_id.isnot(None),
                        valid_watch_completion_expr(current_app.config["COMPLETION_THRESHOLD"]), WatchSession.participant_code.in_(roster_codes))
                    valid_scan_codes = {r[0] for r in roster_scans.distinct().all()}
                    completed_pairs = {(r[0], r[1]) for r in roster_watches.distinct().all()}
                target_video_names = {}
                if selected_qr.is_playlist:
                    for pv in PlaylistVideo.query.filter_by(playlist_id=selected_qr.playlist_id).all():
                        if video_is_usable(pv.video):
                            target_video_names[pv.video_id] = pv.video.title
                    target_video_ids = list(target_video_names)
                else:
                    video = active_video_for_qr(selected_qr)
                    target_video_ids = [video.id] if video and video_is_usable(video) else []
                    if target_video_ids:
                        target_video_names[video.id] = video.title
                complete_count = sum(1 for code in roster_codes
                                     if code in valid_scan_codes and target_video_ids
                                     and all((code, vid) in completed_pairs for vid in target_video_ids))
                participant_stats = {"roster": len(roster), "scanned": len(valid_scan_codes),
                                     "not_scanned": len(roster) - len(valid_scan_codes),
                                     "completed": complete_count,
                                     "not_completed": max(0, len(valid_scan_codes) - complete_count),
                                     "video_total": len(target_video_ids)}
                if status == "roster_not_completed" and not target_video_ids:
                    pending_notice = "Học liệu hiện không có video khả dụng; chưa thể xác định tình trạng hoàn thành."
                else:
                    for student in roster:
                        if invalid_student or (selected_student_code and student.student_code != selected_student_code):
                            continue
                        scanned = student.student_code in valid_scan_codes
                        count_completed = sum((student.student_code, vid) in completed_pairs for vid in target_video_ids)
                        if status == "not_scanned" and not scanned:
                            pending_rows.append({"student": student, "class_name": selected_class.name,
                                                 "course_name": selected_qr.course.name if selected_qr.course else "—",
                                                 "qr_title": selected_qr.title, "status": "Chưa quét thành công"})
                        elif status == "roster_not_completed" and scanned and count_completed < len(target_video_ids):
                            missing = [target_video_names[vid] for vid in target_video_ids
                                       if (student.student_code, vid) not in completed_pairs]
                            pending_rows.append({"student": student, "class_name": selected_class.name,
                                                 "course_name": selected_qr.course.name if selected_qr.course else "—",
                                                 "qr_title": selected_qr.title,
                                                 "missing_videos": missing,
                                                 "status": f"Đã hoàn thành {count_completed}/{len(target_video_ids)} video"})

        # Bốn chỉ số mục 2 lấy từ nhật ký QR gốc, tính trên TOÀN bộ dữ liệu
        # theo môn/lớp/học liệu/SV được chọn, không chỉ 10 dòng của trang hiện tại.
        # Không cộng tổng trên bảng SV–video: 1 lượt playlist có thể mở nhiều video.
        student_metrics = student_scan_metrics(
            user, course_id=course_id if selected_course else None,
            class_code=class_code, qr_id=qr_id if selected_qr else None,
            student_code=selected_student_code,
            invalid_scope=(invalid_student or (bool(course_id) and not selected_course)
                           or (bool(qr_id) and not selected_qr)),
        )

        # A. Chi tiết từng mã QR: mỗi ScanLog.id chỉ đóng góp 1 vào tổng.
        invalid_scope = (invalid_student or (bool(course_id) and not selected_course)
                         or (bool(qr_id) and not selected_qr))
        qr_breakdown = student_qr_breakdown_query(
            user, course_id=course_id if selected_course else None,
            class_code=class_code, qr_id=qr_id if selected_qr else None,
            student_code=selected_student_code, invalid_scope=invalid_scope,
        )
        # Chỉ bảng chi tiết QR được giới hạn theo kết quả thất bại khi chọn
        # "Mở QR thất bại"; bốn ô tổng luôn phản ánh tất cả lượt QR trong phạm vi.
        if status == "failed":
            qr_breakdown = qr_breakdown.having(
                func.sum(case((ScanLog.success.is_(False), 1), else_=0)) > 0)
        qr_total = qr_breakdown.order_by(None).count()
        qr_page = max(1, request.args.get("qr_page", 1, type=int))
        qr_pages = max(1, (qr_total + 9) // 10)
        qr_page = min(qr_page, qr_pages)
        qr_sorted = student_qr_ordered_query(qr_breakdown, db.engine.dialect.name)
        qr_selection = (qr_sorted.all() if export_section == "scans" else
                        qr_sorted.offset((qr_page - 1)*10).limit(10).all())
        qr_student_codes = {r[0] for r in qr_selection}
        qr_students = {st.student_code: st.full_name for st in Student.query.filter(
            Student.student_code.in_(qr_student_codes)).all()} if qr_student_codes else {}
        qr_rows = []
        for code, cls, assigned_course_id, qr_key, total, success, failure, course, qr in qr_selection:
            qr_rows.append({
                "student": f"{qr_students.get(code, 'Chưa có hồ sơ SV')} ({student_code_tail(code)})",
                "class_name": class_name_map.get(cls, cls or "—"),
                "course_name": course.name if course else "—",
                "qr_title": qr.title if qr else f"Mã QR #{qr_key}",
                "total": int(total or 0), "successful": int(success or 0),
                "unsuccessful": int(failure or 0),
            })
        qr_page_numbers = list(range(max(1, qr_page - 2), min(qr_pages, qr_page + 2) + 1))

        # B. Video: chỉ WatchSession có ghi nhận phát thực mới tăng số lần mở.
        # ScanLog không được phân bổ thành các số lượt ở bảng video.
        sv_query = student_video_activity_query(
            user, current_app.config["COMPLETION_THRESHOLD"],
            course_id=course_id if selected_course else None,
            class_code=class_code, qr_id=qr_id if selected_qr else None,
            student_code=selected_student_code, invalid_scope=invalid_scope,
        )
        # Bốn ô video thuộc phạm vi môn/lớp/QR/SV, không phụ thuộc trạng thái
        # đang xem, phân trang hay số dòng QR.
        video_metrics = student_video_activity_metrics(sv_query)
        sv_rows = []
        sv_total = 0
        sv_pages = 1
        if status in {"not_scanned", "roster_not_completed"}:
            pending_rows.sort(key=lambda row: (
                row["class_name"].casefold(), row["course_name"].casefold(),
                vietnamese_student_sort_key(row["student"].full_name),
                row["student"].student_code,
            ))
            sv_total = len(pending_rows)
            sv_pages = max(1, (sv_total + 9) // 10)
            sv_page = min(sv_page, sv_pages)
            displayed_pending = pending_rows if export_section == "videos" else pending_rows[(sv_page - 1)*10:sv_page*10]
            for r in displayed_pending:
                code = r["student"].student_code
                sv_rows.append({
                    "student": f"{r['student'].full_name} ({student_code_tail(code)})",
                    "class_name": r["class_name"], "course_name": r["course_name"],
                    "media_name": ", ".join(r.get("missing_videos") or []) or r["qr_title"],
                    "open_count": "—", "watch_time": "—", "watch_status": r["status"],
                })
        else:
            video_columns = sv_query.column_descriptions
            started_expr = video_columns[5]["expr"]
            completed_expr = video_columns[6]["expr"]
            if status == "not_completed":
                sv_query = sv_query.filter(started_expr > 0, completed_expr == 0)
            elif status == "completed":
                sv_query = sv_query.filter(completed_expr > 0)
            elif status == "unwatched":
                sv_query = sv_query.filter(started_expr == 0)
            elif status == "failed":
                # Không gán một lượt quét lỗi của playlist cho từng video:
                # lỗi quét được hiển thị duy nhất trong bảng A.
                sv_query = sv_query.filter(literal(False))
            sv_total = sv_query.order_by(None).count()
            sv_pages = max(1, (sv_total + 9) // 10)
            sv_page = min(sv_page, sv_pages)
            video_sorted = student_video_ordered_query(
                sv_query, db.engine.dialect.name, class_index=7)
            selection = (video_sorted.all() if export_section == "videos" else
                         video_sorted.offset((sv_page - 1)*10).limit(10).all())
            codes = {r[0] for r in selection}
            students = {x.student_code: x.full_name for x in Student.query.filter(
                Student.student_code.in_(codes)).all()} if codes else {}
            for code, media_id, stamp, opened, seconds, started, completed, class_ref, course, qr, video in selection:
                secs = max(0, round(safe_watch_number(seconds)))
                watch_time = (f"{secs//3600:02d}:{(secs//60)%60:02d}:{secs%60:02d}"
                              if secs >= 3600 else f"{secs//60:02d}:{secs%60:02d}")
                sv_rows.append({
                    "student": f"{students.get(code, 'Chưa có hồ sơ SV')} ({student_code_tail(code)})",
                    "class_name": class_name_map.get(class_ref, class_ref or "—"),
                    "course_name": course.name if course else "—",
                    "media_name": video.title if video else "Video không còn hồ sơ",
                    "open_count": int(opened or 0), "watch_time": watch_time,
                    "watch_status": "Hoàn thành" if completed else (
                        "Chưa hoàn thành" if started else "Chưa xem"),
                })
        sv_page_numbers = list(range(max(1, sv_page-2), min(sv_pages, sv_page+2)+1))
        # Hai bộ lọc có tham số độc lập để chuyển trang hoặc lọc mục nào
        # thì mục kia không mất lựa chọn hiện tại.
        all_args = request.args.to_dict(flat=True)
        sys_args = {k:v for k,v in all_args.items() if k.startswith("sys_")}
        sv_args = {k:v for k,v in all_args.items() if not k.startswith("sys_")}
        sys_nav = {**all_args, **test_filter_args}
        sv_nav = dict(all_args)
        # Thống kê GV luôn dựa trên phân công hiện hành, không lấy 5 dòng nhật ký.
        # Chỉ truy vấn khi render phần thống kê hoặc xuất riêng danh sách GV.
        lecturer_rows = (lecturer_usage_rows(user, current_app.config["COMPLETION_THRESHOLD"], utcnow().date())
                         if user.role == "admin" and export_section in {"", "lecturers"} else [])
        if export_section == "lecturers" and user.role != "admin":
            abort(403)
        if export_section:
            # Tạo Excel tại máy chủ, tuyệt đối không phụ thuộc 10 dòng đang hiển thị.
            # Mọi truy vấn ở trên đều đã áp dụng bộ lọc và giới hạn quyền người dùng.
            if export_section == "system":
                headers = ["STT", "Thời gian", "Chức năng", "Người thực hiện", "Kết quả", "Minh chứng / Ghi chú"]
                records = [
                    (i, r["test"].created_at.strftime("%d/%m/%Y %H:%M:%S") if r["test"].created_at else "",
                     r["test"].case_name, r["actor"], "Đạt" if r["test"].passed else "Không đạt",
                     r["evidence"])
                    for i, r in enumerate(test_rows, 1)
                ]
                title, filename = "1. Thống kê hoạt động của hệ thống", "Thong_ke_hoat_dong_he_thong.xlsx"
                filters = f"Thời gian: {test_period}; Chức năng: {test_feature or 'Tất cả'}; Kết quả: {test_result}"
            elif export_section == "lecturers":
                headers = ["STT", "Giảng viên", "Email", "Số MH/MĐ", "Mã QR đã tạo", "Số video",
                           "Số lớp", "Tổng sĩ số", "SV đã quét QR", "SV quét thành công",
                           "SV hoàn thành xem video"]
                records = [(i, r["lecturer"], r["email"], r["courses"], r["qr"], r["videos"],
                            r["classes"], r["roster"], r["scanned"], r["successful"],
                            r["finished"]) for i, r in enumerate(lecturer_rows, 1)]
                title, filename = "1B. Thống kê khai thác theo giảng viên", "Thong_ke_theo_giang_vien.xlsx"
                filters = "Phân công giảng dạy hiện hành; toàn bộ thời gian"
            elif export_section == "scans":
                headers = ["STT", "Tên SV (Mã)", "Lớp", "MH/MĐ", "Học liệu / mã QR đã quét",
                           "Số lượt quét", "Quét thành công", "Quét không thành công"]
                records = [(i, r["student"], r["class_name"], r["course_name"], r["qr_title"],
                            r["total"], r["successful"], r["unsuccessful"])
                           for i, r in enumerate(qr_rows, 1)]
                title, filename = "2A. Thống kê lượt quét mã QR", "Thong_ke_luot_quet_QR.xlsx"
                filters = f"MH/MĐ: {course_id or 'Tất cả'}; Lớp: {class_code or 'Tất cả'}; Học liệu: {qr_id or 'Tất cả'}; Tình trạng: {status}"
            else:
                headers = ["STT", "Tên SV (Mã)", "Lớp", "MH/MĐ", "Tên học liệu số",
                           "Số lần mở video", "Thời lượng xem", "Trạng thái"]
                records = [(i, r["student"], r["class_name"], r["course_name"], r["media_name"],
                            r["open_count"], r["watch_time"], r["watch_status"])
                           for i, r in enumerate(sv_rows, 1)]
                title, filename = "2B. Thống kê hoạt động khai thác video", "Thong_ke_khai_thac_video.xlsx"
                filters = f"MH/MĐ: {course_id or 'Tất cả'}; Lớp: {class_code or 'Tất cả'}; Học liệu: {qr_id or 'Tất cả'}; Tình trạng: {status}"
            output = make_analytics_workbook(title, headers, records, filters)
            return send_file(output, as_attachment=True, download_name=filename,
                             mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             max_age=0)
        return render_template("analytics.html",
            course_options=course_options, class_options=class_options,
            qr_options=qr_options, status=status, pending_notice=pending_notice,
            participant_stats=participant_stats, student_metrics=student_metrics,
            video_metrics=video_metrics, qr_rows=qr_rows, qr_total=qr_total,
            qr_page=qr_page, qr_pages=qr_pages, qr_page_numbers=qr_page_numbers,
            sv_rows=sv_rows, sv_total=sv_total,
            sv_page=sv_page, sv_pages=sv_pages, sv_page_numbers=sv_page_numbers,
            sv_nav=sv_nav, sys_nav=sys_nav, sys_args=sys_args, sv_args=sv_args,
            student_options=student_options, student_id=student_id,
            student_code_tail=student_code_tail,
            test_rows=test_rows, tests_total=tests_total, tests_pass=tests_pass,
            tests_fail=tests_fail, test_rate=test_rate, test_page=test_page,
            test_pages=test_pages, test_page_numbers=test_page_numbers,
            test_period=test_period, test_feature=test_feature,
            test_feature_options=test_feature_options, test_result=test_result,
            system_actors=system_actors, sys_actor_id=sys_actor_id,
            test_search=test_search, test_from=test_from, test_to=test_to,
            test_filter_args=test_filter_args, lecturer_rows=lecturer_rows)

    @app.get("/exports/scans.csv")
    @login_required
    def export_scans():
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["Mã lượt quét", "Mã sinh viên", "Mã lớp", "Môn học/ mô đun", "Mã QR", "Mã video YouTube", "Thời gian quét", "Thành công"])
        user = current_user()
        q = ScanLog.query.join(QrCode, ScanLog.qr_id == QrCode.id).filter(ScanLog.role == "SV")
        if user.role != "admin":
            q = q.filter(managed_qr_scope(user.id))
        for s in q.order_by(ScanLog.scanned_at).all():
            w.writerow([s.id, s.participant_code, s.class_code, s.course.code if s.course else "", s.qr.slug if s.qr else "", s.video.youtube_video_id if s.video else "", s.scanned_at.isoformat(), int(s.success)])
        return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=scan_logs.csv"})

    @app.get("/exports/watch.csv")
    @login_required
    def export_watch():
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["Mã phiên xem", "Mã sinh viên", "Mã lớp", "Mã QR", "Mã video YouTube", "Thời gian bắt đầu", "Thời lượng xem ước tính", "Vị trí xa nhất", "Thời lượng video", "Tỷ lệ hoàn thành (phiên)", "Đã hoàn thành (phiên)", "Trạng thái tốt nhất (SV–video)"])
        user = current_user()
        q = WatchSession.query.join(QrCode, WatchSession.qr_id == QrCode.id).filter(WatchSession.role == "SV")
        if user.role != "admin":
            q = q.filter(managed_qr_scope(user.id))
        sessions = q.order_by(WatchSession.started_at).all()
        best_status = best_video_statuses(
            [(s.participant_code, s.video_id) for s in sessions],
            current_app.config["COMPLETION_THRESHOLD"])
        for s in sessions:
            w.writerow([s.session_key, s.participant_code, s.class_code, s.qr.slug if s.qr else "", s.video.youtube_video_id if s.video else "", s.started_at.isoformat(), round(s.estimated_watch_seconds, 2), round(s.max_position, 2), round(s.duration_seconds, 2), round(100 * s.estimated_watch_seconds / s.duration_seconds, 2) if s.duration_seconds > 0 else 0,
                        int(valid_watch_completion(s, current_app.config["COMPLETION_THRESHOLD"])),
                        best_status.get((s.participant_code, s.video_id), "Chưa xem")])
        return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=watch_sessions.csv"})


    @app.get("/classes/teaching")
    @login_required
    def teaching_classes_page():
        """GV bộ môn được tải danh sách ban đầu của lớp đang dạy, khi chưa có SV."""
        user = current_user()
        taught = (SchoolClass.query.join(CourseClass, CourseClass.school_class_id == SchoolClass.id)
                 .join(Course, Course.id == CourseClass.course_id)
                 .filter(or_(CourseClass.assigned_lecturer_id == user.id,
                             and_(CourseClass.assigned_lecturer_id.is_(None), Course.owner_id == user.id)),
                         Course.active.is_(True),
                         CourseClass.active.is_(True), SchoolClass.active.is_(True))
                 .distinct().order_by(SchoolClass.name).all())
        class_rows = []
        for cls in taught:
            taught_courses = (Course.query.join(CourseClass, CourseClass.course_id == Course.id)
                .filter(CourseClass.school_class_id == cls.id, CourseClass.active.is_(True),
                        or_(CourseClass.assigned_lecturer_id == user.id,
                             and_(CourseClass.assigned_lecturer_id.is_(None), Course.owner_id == user.id)),
                         Course.active.is_(True))
                .order_by(Course.name).all())
            pending = sorted((e for e in cls.enrollments
                              if e.started_on > utcnow().date() and (not e.ended_on or e.ended_on > e.started_on)),
                             key=lambda e: (e.started_on, e.student.full_name))
            class_rows.append({"class": cls, "current_size": class_size_at(cls), "pending": pending,
                               "course_names": [c.name for c in taught_courses],
                               "can_remove": any(c.owner_id == user.id for c in taught_courses),
                               "has_assigned_courses": any(c.owner_id != user.id for c in taught_courses),
                               "student_rows": sorted(
                                   {e.student.id: e.student for e in cls.enrollments
                                    if enrollment_active_on(e, utcnow().date())}.values(),
                                   key=lambda st: (st.full_name.casefold(), st.student_code)),
                               "can_correct": can_correct_teaching_roster(user, cls),
                               "can_seed": can_seed_school_class(user, cls)})
        return render_template("classes.html", class_rows=class_rows, lecturers=[],
                               status_labels=STUDENT_STATUS_LABELS, today=utcnow().date(),
                               own_classes=True, teaching_only=True)

    @app.post("/classes/<int:class_id>/lifecycle")
    @login_required
    def manage_class_state(class_id):
        actor = current_user()
        if actor.role != "admin":
            abort(403)
        if request.form.get("mode") not in ("archive", "restore", "purge"):
            abort(400)
        try:
            message = change_class_state(actor, class_id, request.form)
            db.session.commit()
            flash(message, "success")
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Class lifecycle transaction failed")
            flash("Không thể lưu thay đổi. Dữ liệu được giữ nguyên.", "danger")
        return redirect(url_for("classes_page"))

    @app.post("/teaching-classes/<int:class_id>/remove")
    @login_required
    def remove_my_teaching_class(class_id):
        """Detach teaching links only."""
        user = current_user()
        if db.engine.dialect.name == "postgresql":
            db.session.execute(text("LOCK TABLE school_classes, course_classes, class_enrollments, "
                                    "homeroom_changes, course_class_transfers, participants, scan_logs, "
                                    "watch_sessions, error_logs, functional_test_runs IN SHARE ROW EXCLUSIVE MODE"))
        cls = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        links = (CourseClass.query.join(Course, Course.id == CourseClass.course_id)
                 .filter(CourseClass.school_class_id == cls.id,
                         CourseClass.active.is_(True), Course.active.is_(True),
                         Course.owner_id == user.id,
                         or_(CourseClass.assigned_lecturer_id.is_(None),
                             CourseClass.assigned_lecturer_id == user.id))
                 .with_for_update(of=CourseClass).all())
        if not links:
            abort(403)
        for link in links:
            audit_edit(user, "course_class", link.id, "active", "True", "False")
            link.active = False
        db.session.commit()
        flash(f"Đã gỡ lớp khỏi {len(links)} môn học/mô đun. Lớp và dữ liệu vẫn được giữ lại.", "success")
        return redirect(url_for("teaching_classes_page"))

    @app.get("/my-classes")
    @login_required
    def my_classes_page():
        """Giao diện GVCN cho cả Quản trị viên đang kiêm giảng viên."""
        user = current_user()
        classes = SchoolClass.query.filter_by(homeroom_teacher_id=user.id, active=True).order_by(SchoolClass.name).all()
        if not classes:
            flash("Tài khoản của bạn chưa khai báo lớp chủ nhiệm.", "info")
            return redirect(url_for("index"))
        today = utcnow().date()
        rows = []
        for cls in classes:
            latest = {}
            for e in sorted(cls.enrollments, key=lambda x: (x.started_on, x.id)):
                latest[e.student_id] = e
            student_rows = []
            for e in latest.values():
                key, reference = student_current_status_in_class(e.student, cls, today)
                student_rows.append({"student": e.student, "status_key": key,
                                     "status_label": STUDENT_STATUS_LABELS.get(key, "Khác"), "reference": reference})
            student_rows.sort(key=lambda x: ((x["student"].full_name or "").casefold(), x["student"].student_code))
            rows.append({"class": cls, "current_size": class_size_at(cls, today), "student_rows": student_rows})
        return render_template("classes.html", class_rows=rows, lecturers=[],
                               status_labels=STUDENT_STATUS_LABELS, today=today, own_classes=True)

    @app.get("/classes")
    @login_required
    def classes_page():
        user = current_user()
        today = utcnow().date()
        class_rows = []

        if user.role == "admin":
            assignments = {}
            for cid, subject, name, email in class_assignments():
                assignments.setdefault(cid, []).append((subject, name or email or "Chưa giao"))
            archives = {}
            for entry, author in (db.session.query(EditHistory, User)
                    .outerjoin(User, User.id == EditHistory.changed_by)
                    .filter(EditHistory.entity_kind == "school_class", EditHistory.field == "archive")
                    .order_by(EditHistory.id)):
                archives[entry.entity_id] = (entry.changed_at.strftime("%d/%m/%Y"),
                                              (author.name or author.email) if author else "—", entry.new_value)
            for cls in SchoolClass.query.order_by(SchoolClass.name).all():
                class_rows.append(dict({"class": cls}, current_size=class_size_at(cls, today),
                                       subjects=assignments.get(cls.id, []), archived=archives.get(cls.id)))
            lecturers = User.query.order_by(User.name, User.email).all()
        else:
            classes = SchoolClass.query.filter_by(homeroom_teacher_id=user.id, active=True).order_by(SchoolClass.name).all()
            if not classes:
                flash("Tài khoản của bạn hiện chưa được giao chủ nhiệm lớp nào.", "info")
                return redirect(url_for("index"))
            for school_class in classes:
                latest_by_student = {}
                for e in sorted(school_class.enrollments, key=lambda x: (x.started_on, x.id)):
                    latest_by_student[e.student_id] = e
                student_rows = []
                for student_id, latest in latest_by_student.items():
                    student = latest.student
                    status_key, ref = student_current_status_in_class(student, school_class, today)
                    student_rows.append({
                        "student": student,
                        "status_key": status_key,
                        "status_label": STUDENT_STATUS_LABELS.get(status_key, "Khác"),
                        "reference": ref,
                    })
                student_rows.sort(key=lambda x: ((x["student"].full_name or "").casefold(), x["student"].student_code))
                class_rows.append({
                    "class": school_class,
                    "current_size": class_size_at(school_class, today),
                    "student_rows": student_rows,
                })
            lecturers = []

        return render_template(
            "classes.html", class_rows=class_rows, lecturers=lecturers,
            status_labels=STUDENT_STATUS_LABELS, today=today,
        )

    @app.post("/classes/<int:class_id>/rename")
    @login_required
    def rename_school_class(class_id):
        user = current_user()
        school_class = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        if not can_manage_school_class(user, school_class):
            abort(403)
        new_name = re.sub(r"\s+", " ", (request.form.get("class_name") or "").strip())
        if not new_name or len(new_name) > 255:
            flash("Tên lớp không hợp lệ.", "warning")
        elif (other := shared_class_by_name(new_name)) and other.id != school_class.id:
            flash("Tên lớp này đã có trong hệ thống. Hãy chọn lớp có sẵn để tránh trùng dữ liệu.", "warning")
        else:
            audit_edit(user, "school_class", school_class.id, "name", school_class.name, new_name)
            school_class.name = new_name
            db.session.commit()
            flash("Đã cập nhật tên lớp; mã lớp, danh sách SV và thống kê giữ nguyên.", "success")
        return redirect(url_for("my_classes_page") if school_class.homeroom_teacher_id == user.id else url_for("classes_page"))

    @app.post("/admin/classes/create")
    @login_required
    def create_school_class():
        user = current_user()
        if user.role != "admin":
            flash("Bạn không có quyền thực hiện thao tác này.", "warning")
            return redirect(url_for("index"))
        name = (request.form.get("class_name") or "").strip()
        homeroom_id = request.form.get("homeroom_teacher_id", type=int)
        if not name:
            flash("Vui lòng nhập tên lớp.", "warning")
            return redirect(url_for("classes_page"))
        if shared_class_by_name(name):
            flash("Lớp đã có trên hệ thống; không tạo trùng.", "warning")
            return redirect(url_for("classes_page"))
        teacher = db.session.get(User, homeroom_id) if homeroom_id else None
        if teacher and teacher.role not in {"lecturer", "admin"}:
            teacher = None
        school_class = SchoolClass(code=f"TMP-{secrets.token_hex(8)}", name=name[:255], homeroom_teacher_id=teacher.id if teacher else None)
        db.session.add(school_class)
        db.session.flush()
        assign_auto_school_class_code(school_class)
        db.session.commit()
        flash(f"Đã tạo lớp “{name}”. Mã lớp {school_class.code} được hệ thống tự động tạo.", "success")
        return redirect(url_for("classes_page"))

    @app.post("/admin/classes/<int:class_id>/homeroom")
    @login_required
    def assign_homeroom_teacher(class_id):
        user = current_user()
        if user.role != "admin":
            flash("Bạn không có quyền thực hiện thao tác này.", "warning")
            return redirect(url_for("index"))
        school_class = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        teacher_id = request.form.get("homeroom_teacher_id", type=int)
        teacher = db.session.get(User, teacher_id) if teacher_id else None
        if teacher and teacher.role not in {"lecturer", "admin"}:
            flash("Tài khoản được chọn không phải là giảng viên.", "warning")
            return redirect(url_for("classes_page"))
        effective_text = (request.form.get("effective_date") or "").strip()
        try:
            effective = date.fromisoformat(effective_text) if effective_text else utcnow().date()
        except ValueError:
            flash("Ngày chuyển giao không hợp lệ.", "warning")
            return redirect(url_for("classes_page"))
        if effective > utcnow().date():
            flash("Vui lòng chọn ngày có hiệu lực không muộn hơn hôm nay để chuyển giao ngay.", "warning")
            return redirect(url_for("classes_page"))
        if school_class.homeroom_teacher_id != (teacher.id if teacher else None):
            db.session.add(HomeroomChange(school_class_id=school_class.id,
                         previous_teacher_id=school_class.homeroom_teacher_id,
                         new_teacher_id=teacher.id if teacher else None,
                         effective_on=effective, changed_by=user.id))
        school_class.homeroom_teacher_id = teacher.id if teacher else None
        db.session.commit()
        flash(f"Đã cập nhật giảng viên chủ nhiệm cho lớp “{school_class.name}”.", "success")
        return redirect(url_for("classes_page"))

    @app.get("/classes/student-template.xlsx")
    @login_required
    def student_excel_template():
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Danh sách sinh viên"
        ws.append(["Mã sinh viên", "Họ và tên"])
        ws.append(["MSSV001", "Nguyễn Văn A"])
        bio = io.BytesIO()
        wb.save(bio)
        bio.seek(0)
        return send_file(bio, as_attachment=True, download_name="Mau_danh_sach_sinh_vien.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    def read_students_from_excel(upload):
        if not upload or not upload.filename.lower().endswith(".xlsx"):
            raise ValueError("Vui lòng chọn tệp Excel .xlsx.")
        raw = upload.read(5 * 1024 * 1024 + 1)
        if len(raw) > 5 * 1024 * 1024:
            raise ValueError("Tệp Excel vượt quá 5 MB.")
        return roster_strict_excel(io.BytesIO(raw))

    def add_student_to_school_class(school_class, code, name, effective_date):
        student = Student.query.filter_by(student_code=code).first()
        if not student:
            student = Student(student_code=code, full_name=name)
            db.session.add(student)
            db.session.flush()
        # Không tự ghi đè tên đã được GVCN hiệu chỉnh bởi lần tải Excel khác.
        for e in active_enrollments_for_student(student, effective_date):
            if e.school_class_id == school_class.id:
                return "already"
            return f"other:{e.school_class.name}"
        for future in student.enrollments:
            if (future.school_class.active and future.started_on > effective_date
                    and (not future.ended_on or future.ended_on > future.started_on)):
                return f"other:{future.school_class.name} từ {future.started_on:%d/%m/%Y}"
        db.session.add(ClassEnrollment(school_class_id=school_class.id, student_id=student.id, started_on=effective_date))
        return "added"

    def roster_access(cls, user):
        return can_correct_teaching_roster(user, cls) or (
            cls.active and CourseClass.query.join(Course).filter(
                CourseClass.school_class_id == cls.id, CourseClass.active.is_(True),
                Course.active.is_(True), or_(CourseClass.assigned_lecturer_id == user.id,
                and_(CourseClass.assigned_lecturer_id.is_(None), Course.owner_id == user.id))).first() is not None)

    def roster_current(cls):
        return {e.student.student_code: e.student for e in cls.enrollments
                if enrollment_active_on(e, utcnow().date())}

    def roster_strict_excel(upload):
        from openpyxl import load_workbook
        wb = load_workbook(upload, read_only=True, data_only=False)
        try:
            ws = wb.active
            def header(v):
                return re.sub(r"[^a-z0-9]+", " ", "".join(
                    c for c in unicodedata.normalize("NFD", str(v or "").lower())
                    if unicodedata.category(c) != "Mn")).strip()
            indexes = None
            result = {}
            for n, cells in enumerate(ws.iter_rows(max_col=50), 1):
                if n > 10020:
                    raise ValueError("Tệp vượt quá giới hạn 10.000 dòng.")
                vals = [c.value for c in cells]
                if indexes is None:
                    if n > 20:
                        raise ValueError("Không tìm thấy tiêu đề Mã sinh viên và Họ và tên.")
                    hs = [header(v) for v in vals]
                    ci = next((i for i,h in enumerate(hs) if h in {"ma sinh vien","ma sv","mssv","student code"}), None)
                    ni = next((i for i,h in enumerate(hs) if h in {"ho va ten","ho ten","ten sinh vien","full name"}), None)
                    if ci is not None and ni is not None:
                        indexes = (ci, ni)
                    continue
                ci, ni = indexes
                raw, name = vals[ci], vals[ni]
                if all(v is None or str(v).strip() == "" for v in vals):
                    continue
                if cells[ci].data_type == "f" or cells[ni].data_type == "f":
                    raise ValueError(f"Dòng {n}: không dùng công thức ở cột mã hoặc họ tên.")
                code = normalize_student_code(raw)
                name = re.sub(r"\s+", " ", str(name or "").strip())
                if not code or len(str(raw).strip()) > 64 or not 2 <= len(name) <= 255:
                    raise ValueError(f"Dòng {n}: mã hoặc họ tên không hợp lệ.")
                if code in result:
                    raise ValueError(f"Dòng {n}: trùng mã {code}.")
                result[code] = name
            if not result:
                raise ValueError("Danh sách mới không được để trống.")
            return result
        finally:
            wb.close()

    def roster_plan(cls, desired):
        current = roster_current(cls)
        removed = sorted(set(current) - set(desired))
        added = sorted(set(desired) - set(current))
        renamed = sorted(c for c in set(current) & set(desired)
                         if current[c].full_name != desired[c])
        blockers = []
        for code in removed:
            st = current[code]
            if len(st.enrollments) != 1 or st.enrollments[0].ended_on is not None:
                blockers.append(f"{code}: có lịch sử hoặc liên kết lớp khác.")
                continue
            if any(model.query.filter(getattr(model, field) == code).first()
                   for model, field in ((Participant,"participant_code"), (ScanLog,"participant_code"),
                   (WatchSession,"participant_code"), (FunctionalTestRun,"participant_code"),
                   (ErrorLog,"actor_student_code"))):
                blockers.append(f"{code}: đã có lịch sử sử dụng.")
        for code in added:
            st = Student.query.filter_by(student_code=code).first()
            if st and any(e.school_class.active and (e.ended_on is None or e.ended_on > utcnow().date()) for e in st.enrollments):
                blockers.append(f"{code}: đã có liên kết lớp hiện tại hoặc tương lai.")
            elif st and st.full_name != desired[code]:
                blockers.append(f"{code}: họ tên khác hồ sơ đã có.")
        for code in renamed:
            if any(e.school_class_id != cls.id for e in current[code].enrollments):
                blockers.append(f"{code}: họ tên liên quan hồ sơ lớp khác.")
        return current, added, removed, renamed, blockers

    def roster_lock():
        if db.engine.dialect.name == "postgresql":
            db.session.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.session.execute(text("LOCK TABLE school_classes, course_classes, class_enrollments, "
                                    "students, participants, scan_logs, watch_sessions, functional_test_runs, "
                                    "error_logs IN SHARE ROW EXCLUSIVE MODE"))

    def roster_fingerprint(cls, current):
        import hashlib
        data = [(c, s.id, s.full_name, sorted((e.id, e.started_on.isoformat(),
                 e.ended_on.isoformat() if e.ended_on else "") for e in s.enrollments))
                for c,s in sorted(current.items())]
        return hashlib.sha256(json.dumps([cls.id, data], ensure_ascii=False).encode()).hexdigest()

    @app.get("/classes/<int:class_id>/roster.xlsx")
    @login_required
    def export_class_roster(class_id):
        cls = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        if not roster_access(cls, current_user()):
            abort(403)
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Danh sách sinh viên"
        ws.append(["Mã sinh viên", "Họ và tên"])
        for code, st in sorted(roster_current(cls).items()):
            ws.append([code, st.full_name])
            for cell in ws[ws.max_row]:
                cell.data_type = "s"
        ws.column_dimensions["A"].width = 24
        ws.column_dimensions["B"].width = 42
        bio = io.BytesIO()
        wb.save(bio)
        bio.seek(0)
        return send_file(bio, as_attachment=True, download_name=f"{cls.code}_danh_sach.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.post("/classes/<int:class_id>/roster/replace")
    @login_required
    def replace_class_roster(class_id):
        user = current_user()
        cls = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        if not can_correct_teaching_roster(user, cls):
            abort(403)
        # Preview and commit both parse the actual uploaded file; no student data
        # is stored in client-side sessions. The confirmation binds file and roster hashes.
        import hashlib
        from itsdangerous import URLSafeTimedSerializer
        signer = URLSafeTimedSerializer(current_app.secret_key, salt="roster-replace-v1")
        try:
            upload = request.files.get("student_file")
            if not upload or not upload.filename.lower().endswith(".xlsx"):
                raise ValueError("Vui lòng chọn file Excel .xlsx.")
            raw = upload.read(5 * 1024 * 1024 + 1)
            if len(raw) > 5 * 1024 * 1024:
                raise ValueError("File Excel vượt quá 5 MB.")
            desired = roster_strict_excel(io.BytesIO(raw))
            token = request.form.get("confirmation", "")
            if token:
                roster_lock()
                db.session.expire_all()
                cls = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
                if not can_correct_teaching_roster(user, cls):
                    abort(403)
            current, added, removed, renamed, blockers = roster_plan(cls, desired)
            proof = [user.id, cls.id, hashlib.sha256(raw).hexdigest(), roster_fingerprint(cls, current)]
            if not token:
                return jsonify(ok=not blockers, current=len(current), total=len(desired),
                               added=added, removed=removed, renamed=renamed,
                               kept=len(set(current)&set(desired))-len(renamed),
                               blockers=blockers, confirmation=signer.dumps(proof) if not blockers else "")
            if signer.loads(token, max_age=600) != proof:
                raise ValueError("Danh sách đã thay đổi hoặc file không khớp. Vui lòng xem trước lại.")
            if blockers:
                raise ValueError("Không thể thay thế: " + "; ".join(blockers[:10]))
            for code in removed:
                st = current[code]
                audit_edit(user, "student", st.id, "roster_removed", cls.code, code)
                # Remove only the erroneous enrollment, retaining master identity.
                db.session.delete(st.enrollments[0])
            for code in renamed:
                st = current[code]
                audit_edit(user, "student", st.id, "full_name", st.full_name, desired[code])
                st.full_name = desired[code]
            for code in added:
                if add_student_to_school_class(cls, code, desired[code], utcnow().date()) != "added":
                    raise ValueError(f"Không thể thêm {code}.")
            db.session.commit()
            return jsonify(ok=True, message=f"Đã cập nhật: thêm {len(added)}, loại {len(removed)}, sửa tên {len(renamed)}. Sĩ số {len(desired)}.")
        except Exception as exc:
            db.session.rollback()
            from werkzeug.exceptions import HTTPException
            if isinstance(exc, HTTPException):
                raise
            current_app.logger.warning("Roster replacement rejected: %s", type(exc).__name__)
            return jsonify(ok=False, message=str(exc) if isinstance(exc, ValueError) else
                           "Không thể xử lý. Vui lòng kiểm tra file và xem trước lại."), 400

    @app.post("/classes/<int:class_id>/students/upload")
    @login_required
    def upload_class_students(class_id):
        user = current_user()
        school_class = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        if not can_seed_school_class(user, school_class):
            flash("Chỉ GVCN được cập nhật danh sách đã có. GV dạy lớp chỉ được nhập danh sách ban đầu nếu lớp chưa có SV.", "warning")
            return redirect(url_for("my_classes_page") if SchoolClass.query.filter_by(homeroom_teacher_id=user.id).first() else url_for("teaching_classes_page"))
        destination = class_management_url(user, school_class).replace("#lop-", f"?uploaded={class_id}#lop-")
        try:
            effective_text = (request.form.get("effective_date") or "").strip()
            today = utcnow().date()
            effective_date = date.fromisoformat(effective_text) if effective_text else today
            rows = read_students_from_excel(request.files.get("student_file"))
            roster_lock()
            db.session.expire_all()
            school_class = SchoolClass.query.filter_by(id=class_id, active=True).first()
            if not school_class or not can_seed_school_class(user, school_class):
                raise ValueError("Lớp hoặc quyền nhập đã thay đổi. Hãy kiểm tra danh sách trước khi nhập lại.")
            added = already = 0
            conflicts = []
            for code, name in rows.items():
                result = add_student_to_school_class(school_class, code, name, effective_date)
                if result == "added":
                    added += 1
                elif result == "already":
                    already += 1
                else:
                    conflicts.append(f"{code} — {result.split(':',1)[1]}")
            db.session.commit()
            msg = (f"Lớp {school_class.code} · Đọc {len(rows)} SV, thêm {added}, "
                   f"đã có {already}, vướng lịch học {len(conflicts)}.")
            if effective_date > today and (added or already):
                msg += f" Danh sách có hiệu lực từ {effective_date:%d/%m/%Y}. SV chờ hiệu lực chưa tính vào sĩ số đang học."
            else:
                msg += f" Sĩ số đang học {class_size_at(school_class, today)}."
            flash(msg, "success" if added else "warning")
            if conflicts:
                flash("Không thêm vì trùng thời gian học. " + " • ".join(conflicts[:8]), "warning")
        except ValueError as exc:
            db.session.rollback()
            flash(f"Chưa nhập danh sách. {exc}", "warning")
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Excel roster import failed for class %s", class_id)
            flash("Không thể nhập danh sách. Kiểm tra tệp .xlsx và thử lại.", "danger")
        return redirect(destination)

    @app.post("/classes/<int:class_id>/students/add")
    @login_required
    def add_class_student(class_id):
        user = current_user()
        school_class = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        if not can_seed_school_class(user, school_class):
            flash("Chỉ GVCN được cập nhật danh sách đã có. GV dạy lớp chỉ được nhập danh sách ban đầu nếu lớp chưa có SV.", "warning")
            return redirect(url_for("my_classes_page") if SchoolClass.query.filter_by(homeroom_teacher_id=user.id).first() else url_for("teaching_classes_page"))
        code = normalize_student_code(request.form.get("student_code", ""))
        name = (request.form.get("full_name") or "").strip()
        effective_text = (request.form.get("effective_date") or "").strip()
        if not code or not name:
            flash("Vui lòng nhập mã sinh viên và họ tên.", "warning")
            return redirect(class_management_url(user, school_class))
        try:
            effective_date = date.fromisoformat(effective_text) if effective_text else utcnow().date()
            result = add_student_to_school_class(school_class, code, name, effective_date)
            if result.startswith("other:"):
                raise ValueError(f"Sinh viên đang thuộc lớp {result.split(':',1)[1]} tại ngày hiệu lực. Hãy cập nhật trạng thái ở lớp cũ trước.")
            db.session.commit()
            flash("Đã bổ sung sinh viên vào lớp." if result == "added" else "Sinh viên đã có trong lớp ở thời điểm này.", "success" if result == "added" else "info")
        except Exception as exc:
            db.session.rollback()
            flash(f"Không thêm được sinh viên: {exc}", "danger")
        return redirect(class_management_url(user, school_class))

    @app.post("/teaching-classes/<int:class_id>/students/<int:student_id>/correct")
    @login_required
    def correct_teaching_student(class_id, student_id):
        user = current_user()
        if db.engine.dialect.name == "postgresql":
            db.session.execute(text("LOCK TABLE school_classes, course_classes, class_enrollments, "
                                    "students, participants, scan_logs, watch_sessions, functional_test_runs, "
                                    "error_logs IN SHARE ROW EXCLUSIVE MODE"))
        cls = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        if not can_correct_teaching_roster(user, cls):
            abort(403)
        student = db.session.get(Student, student_id) or abort(404)
        enrollments = ClassEnrollment.query.filter_by(student_id=student_id).all()
        here = [e for e in enrollments if e.school_class_id == class_id]
        if not any(enrollment_active_on(e, utcnow().date()) for e in here):
            abort(404)
        action = request.form.get("action")
        old_code = student.student_code
        has_history = any(model.query.filter(getattr(model, field) == old_code).first()
                          for model, field in ((Participant, "participant_code"),
                          (ScanLog, "participant_code"), (WatchSession, "participant_code"),
                          (FunctionalTestRun, "participant_code"), (ErrorLog, "actor_student_code")))
        shared = len(enrollments) != 1 or any(e.ended_on is not None for e in here)
        if action == "remove":
            if has_history or shared:
                flash("Không xóa SV có lịch sử hoặc liên kết khác. Liên hệ GVCN/quản trị viên để xử lý.", "warning")
            else:
                audit_edit(user, "student", student.id, "roster_removed", cls.code, old_code)
                db.session.delete(student)
                db.session.commit()
                flash("Đã xóa sinh viên nhập nhầm khỏi danh sách.", "success")
        elif action == "edit":
            code = normalize_student_code(request.form.get("student_code", ""))
            name = re.sub(r"\s+", " ", (request.form.get("full_name") or "").strip())
            if not code or len(code) > 64 or not 2 <= len(name) <= 255:
                flash("Mã hoặc họ tên sinh viên không hợp lệ.", "warning")
            elif shared:
                flash("Sinh viên có lịch sử lớp khác; liên hệ GVCN để chỉnh sửa.", "warning")
            elif code != old_code and (has_history or Student.query.filter_by(student_code=code).first()):
                flash("Không đổi mã đã có lịch sử hoặc trùng mã sinh viên khác.", "warning")
            else:
                audit_edit(user, "student", student.id, "student_code", old_code, code)
                audit_edit(user, "student", student.id, "full_name", student.full_name, name)
                student.student_code = code
                student.full_name = name
                db.session.commit()
                flash("Đã cập nhật thông tin sinh viên.", "success")
        else:
            abort(400)
        return redirect(url_for("teaching_classes_page") + f"#lop-{class_id}")

    @app.post("/classes/<int:class_id>/students/<int:student_id>/edit")
    @login_required
    def edit_student_name(class_id, student_id):
        user = current_user()
        school_class = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        student = db.session.get(Student, student_id) or abort(404)
        if school_class.homeroom_teacher_id != user.id:
            abort(403)
        if not ClassEnrollment.query.filter_by(school_class_id=class_id, student_id=student_id).first():
            abort(404)
        name = re.sub(r"\s+", " ", (request.form.get("full_name") or "").strip())
        if len(name) < 2 or len(name) > 255:
            flash("Họ tên sinh viên không hợp lệ.", "warning")
        else:
            audit_edit(user, "student", student.id, "full_name", student.full_name, name)
            student.full_name = name
            db.session.commit()
            flash("Đã sửa họ tên sinh viên. Mã SV và lịch sử quét/xem giữ nguyên.", "success")
        return redirect(url_for("my_classes_page") + f"#lop-{class_id}")

    @app.post("/classes/<int:class_id>/students/<int:student_id>/status")
    @login_required
    def change_student_status(class_id, student_id):
        user = current_user()
        school_class = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        student = db.session.get(Student, student_id) or abort(404)
        if not can_manage_school_class(user, school_class):
            flash("Bạn chỉ được cập nhật sinh viên của lớp mình chủ nhiệm.", "warning")
            return redirect(url_for("classes_page"))
        status = (request.form.get("status") or "").strip()
        effective_text = (request.form.get("effective_date") or "").strip()
        note = (request.form.get("note") or "").strip()
        if status not in STUDENT_STATUS_LABELS:
            flash("Vui lòng chọn trạng thái hợp lệ.", "warning")
            return redirect(class_management_url(user, school_class))
        try:
            effective_date = date.fromisoformat(effective_text) if effective_text else utcnow().date()
            active_here = next((e for e in student.enrollments if e.school_class_id == school_class.id and enrollment_active_on(e, effective_date)), None)
            if status == "dang_hoc":
                if active_here:
                    flash("Sinh viên đang ở trạng thái Đang học trong lớp tại ngày này.", "info")
                    return redirect(class_management_url(user, school_class))
                for e in active_enrollments_for_student(student, effective_date):
                    if e.school_class_id != school_class.id:
                        raise ValueError(f"Sinh viên đang thuộc lớp {e.school_class.name} tại ngày hiệu lực.")
                db.session.add(ClassEnrollment(school_class_id=school_class.id, student_id=student.id, started_on=effective_date, note=note or None))
            else:
                if not active_here:
                    raise ValueError("Không tìm thấy khoảng thời gian sinh viên đang học tại lớp ở ngày hiệu lực đã chọn.")
                if effective_date < active_here.started_on:
                    raise ValueError("Ngày thay đổi không được trước ngày sinh viên bắt đầu vào lớp.")
                active_here.ended_on = effective_date
                active_here.end_status = status
                if note:
                    active_here.note = note
            db.session.commit()
            flash(f"Đã cập nhật trạng thái sinh viên thành “{STUDENT_STATUS_LABELS[status]}” từ ngày {effective_date.strftime('%d/%m/%Y')}.", "success")
        except Exception as exc:
            db.session.rollback()
            flash(f"Không cập nhật được trạng thái: {exc}", "danger")
        return redirect(class_management_url(user, school_class))

    @app.post("/classes/<int:class_id>/students/<int:student_id>/delete")
    @login_required
    def delete_class_student(class_id, student_id):
        """Xóa một SV được nhập nhầm/thừa khỏi lớp và loại bỏ số liệu thống kê phát sinh từ SV đó trong lớp.

        Đây là thao tác xóa dữ liệu sai, không dùng cho các trường hợp bảo lưu/nghỉ học/chuyển lớp.
        Với biến động thật của sĩ số phải dùng chức năng Thay đổi trạng thái để giữ lịch sử theo thời gian.
        """
        user = current_user()
        school_class = SchoolClass.query.filter_by(id=class_id, active=True).first_or_404()
        student = db.session.get(Student, student_id) or abort(404)

        # Chỉ GVCN của chính lớp được xóa SV khỏi danh sách. Quản trị viên không thao tác
        # danh sách chi tiết SV trên giao diện quản trị lớp.
        if school_class.homeroom_teacher_id != user.id:
            flash("Bạn chỉ được xóa sinh viên khỏi lớp mình đang chủ nhiệm.", "warning")
            return redirect(url_for("classes_page"))

        enrollments = ClassEnrollment.query.filter_by(
            school_class_id=school_class.id, student_id=student.id
        ).all()
        if not enrollments:
            flash("Sinh viên không có trong danh sách của lớp này.", "warning")
            return redirect(class_management_url(user, school_class))

        code = student.student_code
        try:
            # Xóa toàn bộ dữ liệu quét/xem phát sinh dưới mã SV này trong chính lớp đang xóa.
            # Nhờ đó các chỉ số ở Tổng quan/Thống kê khai thác được tính lại ngay từ dữ liệu còn lại.
            watch_sessions = WatchSession.query.filter_by(
                participant_code=code, class_code=school_class.code
            ).all()
            watch_session_ids = [row.id for row in watch_sessions]
            watch_event_count = 0
            if watch_session_ids:
                watch_event_count = WatchEvent.query.filter(
                    WatchEvent.watch_session_id.in_(watch_session_ids)
                ).count()
                WatchEvent.query.filter(
                    WatchEvent.watch_session_id.in_(watch_session_ids)
                ).delete(synchronize_session=False)

            watch_count = len(watch_sessions)
            if watch_session_ids:
                WatchSession.query.filter(
                    WatchSession.id.in_(watch_session_ids)
                ).delete(synchronize_session=False)

            scan_count = ScanLog.query.filter_by(
                participant_code=code, class_code=school_class.code
            ).count()
            ScanLog.query.filter_by(
                participant_code=code, class_code=school_class.code
            ).delete(synchronize_session=False)
            # Bản ghi kiểm thử quét QR của SV nhập nhầm cũng phải được trừ khỏi nghiệm thu.
            FunctionalTestRun.query.filter_by(
                participant_code=code, participant_class_code=school_class.code
            ).delete(synchronize_session=False)

            # Xóa lịch sử SV thuộc lớp bị nhập nhầm.
            ClassEnrollment.query.filter_by(
                school_class_id=school_class.id, student_id=student.id
            ).delete(synchronize_session=False)

            # Nếu SV không còn thuộc bất kỳ lớp nào trong hệ thống thì xóa luôn hồ sơ SV và
            # dữ liệu nhận diện cũ còn sót lại. Nếu SV còn lịch sử ở lớp khác thì giữ hồ sơ đó.
            remaining_enrollment_count = ClassEnrollment.query.filter_by(student_id=student.id).count()
            removed_master = False
            if remaining_enrollment_count == 0:
                # Phòng trường hợp dữ liệu rất cũ chưa có class_code, xóa sạch log theo mã SV
                # vì hồ sơ SV này không còn được sử dụng ở bất kỳ lớp nào.
                remaining_watch_ids = [row.id for row in WatchSession.query.filter_by(participant_code=code).all()]
                if remaining_watch_ids:
                    WatchEvent.query.filter(WatchEvent.watch_session_id.in_(remaining_watch_ids)).delete(synchronize_session=False)
                    WatchSession.query.filter(WatchSession.id.in_(remaining_watch_ids)).delete(synchronize_session=False)
                ScanLog.query.filter_by(participant_code=code).delete(synchronize_session=False)
                FunctionalTestRun.query.filter_by(participant_code=code).delete(synchronize_session=False)
                Participant.query.filter_by(participant_code=code).delete(synchronize_session=False)
                db.session.delete(student)
                removed_master = True

            db.session.commit()
            extra = " Hồ sơ sinh viên cũng đã được xóa khỏi hệ thống vì không còn thuộc lớp nào khác." if removed_master else ""
            flash(
                f"Đã xóa sinh viên {code} khỏi lớp “{school_class.name}” và loại bỏ {scan_count} lượt quét, "
                f"{watch_count} phiên xem cùng dữ liệu sự kiện xem liên quan khỏi thống kê.{extra}",
                "success",
            )
        except Exception as exc:
            db.session.rollback()
            flash(f"Không xóa được sinh viên: {exc}", "danger")

        return redirect(class_management_url(user, school_class))

    @app.errorhandler(CSRFError)
    def research_csrf_error(error):
        if request.endpoint != "research_page" or request.form.get("form_type") != "manual_pair_cell":
            return error.get_response()
        user = current_user()
        if not user or request.form.get("actor_id") != str(user.id):
            return jsonify(ok=False, message="Phiên đã thay đổi. Hãy đăng nhập lại đúng tài khoản ở tab khác."), 401
        if user.role != "admin":
            return jsonify(ok=False, message="Chỉ quản trị viên được lưu số liệu."), 403
        # Issue a new token only. The next POST must still pass normal CSRF checks.
        response = jsonify(ok=False, refresh_csrf=generate_csrf(),
                           message="Mã xác thực không hợp lệ. Vui lòng thử lưu lại.")
        response.headers["Cache-Control"] = "no-store"
        return response, 400

    @app.route("/research", methods=["GET", "POST"])
    @login_required
    def research_page():
        user = current_user()
        is_cell = request.method == "POST" and request.form.get("form_type") == "manual_pair_cell"
        if is_cell:
            if not user or request.form.get("actor_id", str(user.id)) != str(user.id):
                return jsonify(ok=False, message="Vui lòng đăng nhập lại đúng tài khoản ở tab khác."), 401
            if user.role != "admin":
                return jsonify(ok=False, message="Chỉ quản trị viên được lưu số liệu."), 403
        if user.role != "admin":
            flash("Bạn không có quyền truy cập chức năng này. Chức năng chỉ dành cho Quản trị viên.", "warning")
            return redirect(url_for("index"))

        if not is_cell:
            ensure_research_comparison_schema()

        if request.method == "POST":
            form_type = request.form.get("form_type")
            try:
                if form_type == "manual_pair_cell":
                    key = request.form.get("row_key", "")
                    field = request.form.get("field", "")
                    if field not in MANUAL_RESEARCH_FIELDS:
                        raise ValueError("Ô số liệu không hợp lệ.")
                    # Serialize concurrent cell updates, including creation of a new row.
                    if db.engine.dialect.name == "postgresql":
                        db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})
                    row = next((r for r in manual_research_rows(user) if r["key"] == key), None)
                    if row is None:
                        raise ValueError("Giảng viên/học phần/nhiệm vụ không còn hợp lệ.")
                    parsed = manual_research_values({field: request.form.get("value", "")}, row["kind"])
                    values = dict(row["values"])
                    values[field] = parsed[field]
                    values["observer_id"] = user.id
                    values["updated_at"] = utcnow().isoformat()
                    save_research_setting(key, json.dumps(values, ensure_ascii=False))
                    db.session.flush()
                    rows = manual_research_rows(user)
                    groups = [manual_research_summary([r for r in rows if r["kind"] == kind])
                              for kind, label in RESEARCH_PAIR_KINDS]
                    totals = manual_research_summary(rows)
                    response = jsonify(ok=True, value=values[field], groups=groups, totals=totals)
                    db.session.commit()
                    return response
                elif form_type == "manual_pair_row":
                    key = request.form.get("row_key", "")
                    row = next((r for r in manual_research_rows(user) if r["key"] == key), None)
                    if row is None:
                        raise ValueError("Giảng viên/học phần/nhiệm vụ không còn hợp lệ.")
                    values = manual_research_values(request.form, row["kind"])
                    values["observer_id"] = user.id
                    values["updated_at"] = utcnow().isoformat()
                    save_research_setting(key, json.dumps(values, ensure_ascii=False))
                    flash("Đã lưu số liệu đối chứng.", "success")
                elif form_type == "survey_links":
                    save_research_setting("lecturer_form_url", request.form.get("lecturer_form_url"))
                    save_research_setting("student_form_url", request.form.get("student_form_url"))
                    save_research_setting("survey_results_url", request.form.get("survey_results_url"))
                    flash("Đã lưu liên kết Google Forms/Google Sheets.", "success")
                else:
                    raise ValueError("Biểu mẫu không hợp lệ.")
                db.session.commit()
            except Exception as exc:
                db.session.rollback()
                if form_type == "manual_pair_cell":
                    if isinstance(exc, ValueError):
                        return jsonify(ok=False, message=str(exc)), 400
                    current_app.logger.exception("Research cell save failed")
                    return jsonify(ok=False, message="Máy chủ chưa lưu được số liệu. Hãy thử lại."), 500
                flash(f"Không lưu được dữ liệu: {exc}", "danger")
            return redirect(url_for("research_page"))

        rows = manual_research_rows(user)
        summary_groups = [manual_research_summary([r for r in rows if r["kind"] == kind])
                          for kind, label in RESEARCH_PAIR_KINDS]
        survey_links = {key: research_setting(key) for key in
                        ("lecturer_form_url", "student_form_url", "survey_results_url")}
        return render_template("research.html", metrics=acceptance_metrics(user),
                               manual_rows=rows, summary_groups=summary_groups,
                               survey_links=survey_links)

    @app.get("/research/measurement")
    @login_required
    def research_measurement_page():
        # Địa chỉ cũ chuyển vào Kho học liệu; không còn giao diện đo riêng.
        return redirect(url_for("videos_page") + "#videos")

    def research_auto_status_payload(pair):
        if not pair:
            return {"active": False}
        complete = research_measurement_complete_qrs(pair)
        created_qrs = set(research_created_qr_ids(pair))
        confirmed_count = len(created_qrs.intersection(research_saved_qr_ids(pair)))
        return {
            "active": True, "id": pair.id, "code": pair.pair_code,
            "nonce": session.get("research_measurement_nonce", ""),
            "course_id": pair.course_id, "kind": normalize_kind(pair.task_kind),
            "shared": bool(research_course_breakdown(pair)),
            "actions": research_action_log(pair),
            "expected": pair.qr_count, "created": len(created_qrs),
            "saved": confirmed_count,
            "remaining": max(0, pair.qr_count - confirmed_count),
            "ready_to_save": complete, "operations": pair.measurement_operations,
            "video_count": pair.video_count, "playlist_count": pair.playlist_count,
        }

    @app.get("/research/auto/status")
    @login_required
    def research_auto_status():
        user = current_user()
        # Quản trị viên kiêm giảng viên vẫn được đo QR của học phần mình sở hữu.
        ensure_research_comparison_schema()
        payload = research_auto_status_payload(active_research_measurement(user.id))
        payload["pending"] = research_pending_payload(user)
        return jsonify(payload)

    def research_pending_payload(user):
        pairs = ResearchComparisonPair.query.filter_by(
            lecturer_id=user.id, active=True, measurement_finished_at=None
        ).filter(ResearchComparisonPair.measurement_started_at.isnot(None)).all()
        active_ids = {q.id: q.course_id for q in QrCode.query.filter(
            managed_qr_scope(user.id), QrCode.active.is_(True)).all()}
        pending = {"bulk": set(), "row": set()}
        for pair in pairs:
            style = pair.measurement_download_style
            if style not in pending:
                continue
            ids = research_pending_qr_ids(pair) & set(research_created_qr_ids(pair))
            ids -= set(research_saved_qr_ids(pair))
            pending[style].update(i for i in ids if i in active_ids and (str(active_ids[i]) in research_course_breakdown(pair) or active_ids[i] == pair.course_id))
        bulk = sorted(pending["bulk"])
        items = [{"style": "bulk", "ids": bulk[i:i+1000]} for i in range(0, len(bulk), 1000)]
        items.extend({"style": "row", "ids": [i]} for i in sorted(pending["row"] - pending["bulk"]))
        return items

    @app.post("/research/auto/cancel-pending")
    @login_required
    def research_auto_cancel_pending():
        user = current_user()
        ResearchComparisonPair.query.filter_by(
            lecturer_id=user.id, active=True, measurement_finished_at=None
        ).update({ResearchComparisonPair.measurement_pending_qr_ids: "[]"}, synchronize_session=False)
        db.session.commit()
        return jsonify({"ok": True, "pending": []})

    @app.post("/research/auto/start")
    @login_required
    def research_auto_start():
        """Kích hoạt lúc GV chọn chức năng+môn ở Kho học liệu, không có trang đo."""
        user = current_user()
        # Không loại tài khoản admin: admin có thể đồng thời tạo QR như giảng viên.
        ensure_research_comparison_schema()
        course_id = request.form.get("course_id", type=int)
        kind = (request.form.get("task_kind") or "").strip()
        if kind not in RESEARCH_PAIR_KIND_NAMES:
            abort(400)
        course = db.session.get(Course, course_id) if course_id else None
        if not course or not course.active or course.owner_id != user.id:
            abort(403)
        ongoing = ResearchComparisonPair.query.filter(
            ResearchComparisonPair.lecturer_id == user.id,
            ResearchComparisonPair.course_id == course_id,
            ResearchComparisonPair.active.is_(True),
            ResearchComparisonPair.measurement_started_at.isnot(None),
            ResearchComparisonPair.measurement_finished_at.is_(None)
        ).order_by(ResearchComparisonPair.created_at).first()
        if ongoing:
            pair = ongoing
        else:
            # Chọn cặp đo phù hợp khối lượng. Kiểu nhiệm vụ mới chỉ là
            # dự kiến khi gán/tạo; kiểu CHÍNH THỨC dựa vào nút tải sau cùng.
            count_hint = request.form.get("selected_count", type=int)
            scope = ResearchComparisonPair.query.filter(
                ResearchComparisonPair.lecturer_id == user.id,
                ResearchComparisonPair.course_id == course_id,
                ResearchComparisonPair.active.is_(True),
                ResearchComparisonPair.measurement_started_at.is_(None),
                ResearchComparisonPair.measurement_verified.is_(False),
            )
            if count_hint is not None and 2 <= count_hint <= 1000:
                scope = scope.filter(ResearchComparisonPair.qr_count == count_hint)
            pair = scope.filter(ResearchComparisonPair.task_kind == kind).order_by(
                ResearchComparisonPair.created_at, ResearchComparisonPair.id).first()
            if not pair:
                # Ví dụ: GV đã tích 2 video và tạo QR đồng loạt, nhưng sau đó
                # tải QR từng dòng. Nếu chỉ có cặp "từng QR" được giao,
                # vẫn phải đo từ LÚC TẠO (không bắt đầu trễ khi nhấn Tải).
                pair = scope.order_by(
                    ResearchComparisonPair.created_at, ResearchComparisonPair.id).first()
            if not pair:
                # Giảng viên KHÔNG cần chờ quản trị viên nhập số liệu thủ công.
                # Tạo một bản đo Web App riêng, khối lượng QR được xác định
                # khi sinh mã mới, loại thao tác xác định khi tải tệp.
                pair = ResearchComparisonPair(
                    pair_code="TN" + secrets.token_hex(8).upper(),
                    lecturer_id=user.id, course_id=course.id,
                    lecturer_name_snapshot=(user.name or user.email or "")[:255],
                    course_name_snapshot=(course.name or "")[:255],
                    task_kind=kind, video_count=0, playlist_count=0,
                    playlist_video_count=0, qr_count=0,
                    manual_operations=0, manual_seconds=0.0,
                    auto_discovered=True,
                )
                db.session.add(pair)
                db.session.flush()
            pair.measurement_started_at = utcnow()
            pair.measurement_start_source = "ui_preflight"
            pair.measurement_finished_at = None
            pair.measurement_saved_at = None
            pair.measurement_save_method = None
            pair.measurement_operations = 0
            pair.measurement_single_videos = 0
            pair.measurement_single_playlists = 0
            pair.measurement_bulk_videos = 0
            pair.measurement_qr_ids = "[]"
            pair.measurement_saved_qr_ids = "[]"
            pair.measurement_pending_qr_ids = "[]"
            pair.measurement_download_style = None
            pair.measurement_verified = False
            db.session.commit()
        session["research_measurement_id"] = pair.id
        session["research_measurement_nonce"] = secrets.token_hex(12)
        return jsonify(research_auto_status_payload(pair))

    @app.post("/research/measurement/progress")
    @login_required
    def research_measurement_progress():
        user = current_user()
        pair = active_research_measurement(user.id)
        if not pair:
            return jsonify({"ok": False, "reason": "not_active"}), 409
        value = request.form.get("operations_count", type=int)
        if value is None or value < 0 or value > 100000:
            abort(400)
        if not merge_research_actions(pair) and not research_action_log(pair):
            pair.measurement_operations = max(pair.measurement_operations or 0, value)
        pair.updated_at = utcnow()
        db.session.commit()
        return jsonify({"ok": True, "operations": pair.measurement_operations})

    @app.post("/research/auto/download-saved")
    @login_required
    def research_auto_download_saved():
        """Phân loại bằng NÚT TẢI thật, không dựa vào số checkbox đã chọn.

        - Tải QR ở từng dòng: từng video/playlist, kể cả đã chọn hàng loạt.
        - Tải tất cả QR với >=2 mã hợp lệ: hàng loạt.
        - Ghi hoàn tất CHỈ khi trình duyệt lưu đủ PNG được xác minh, hoặc
          người dùng xác nhận ZIP thủ công (giữ riêng, không tính KPI tự động).
        """
        user = current_user()
        style = request.form.get("download_style", "")
        method = request.form.get("save_method", "")
        if style not in {"row", "bulk"} or method not in {
            "directory_picker", "manual_confirmed", "not_verified"
        }:
            abort(400)
        try:
            posted = json.loads(request.form.get("qr_ids", "[]"))
        except (ValueError, TypeError):
            abort(400)
        if not isinstance(posted, list) or len(posted) > 1000 or not posted or any(
            not isinstance(v, int) or isinstance(v, bool) or v < 1 for v in posted
        ) or len(set(posted)) != len(posted):
            abort(400)
        if style == "row" and len(posted) != 1:
            abort(400)
        if method == "manual_confirmed" and request.form.get("user_confirmed") != "yes":
            abort(400)
        # Một tệp ZIP "Tải tất cả" có thể chứa mã tạo trước đó và thuộc
        # nhiều môn. Chỉ đối chiếu phần giao với QR MỚI của lượt đo hiện hành,
        # sau khi kiểm tra quyền của TOÀN BỘ danh sách được gửi.
        qr_map = {q.id: q for q in QrCode.query.filter(
            QrCode.id.in_(posted), QrCode.active.is_(True)).all()}
        if len(qr_map) != len(posted):
            return jsonify({"ok": True, "measured": False, "matched": 0,
                            "message": "Danh sách tải chứa QR không tồn tại hoặc đã ngừng hoạt động."})
        if not all(qr_managed_by_user(qr, user) for qr in qr_map.values()):
            abort(403)
        candidates = ResearchComparisonPair.query.filter(
            ResearchComparisonPair.lecturer_id == user.id,
            ResearchComparisonPair.active.is_(True),
            ResearchComparisonPair.measurement_started_at.isnot(None),
            ResearchComparisonPair.measurement_finished_at.is_(None),
        ).order_by(ResearchComparisonPair.id.desc()).with_for_update().all()
        groups = []
        claimed = set()
        for pair in candidates:
            created = research_created_qr_ids(pair)
            saved = set(research_saved_qr_ids(pair))
            matched = [qid for qid in posted if qid in created and qid not in claimed
                       and qid not in saved and qid in qr_map
                       and (str(qr_map[qid].course_id) in research_course_breakdown(pair)
                            or qr_map[qid].course_id == pair.course_id)]
            if matched:
                groups.append((pair, created, matched))
                claimed.update(matched)
        if not groups:
            # Confirmation retries after a verified save must be idempotent.
            finished = ResearchComparisonPair.query.filter(
                ResearchComparisonPair.lecturer_id == user.id,
                ResearchComparisonPair.active.is_(True),
                ResearchComparisonPair.measurement_finished_at.isnot(None),
            ).all()
            saved = set(qid for p in finished for qid in research_saved_qr_ids(p))
            if method != "not_verified" and set(posted).issubset(saved):
                return jsonify({"ok": True, "measured": True, "completed": True,
                                "matched": len(posted), "saved": len(posted),
                                "expected": len(posted), "remaining": 0,
                                "kind": "QR_TUNG_VIDEO_PLAYLIST" if style == "row" else "QR_VIDEO_HANG_LOAT",
                                "message": "Các mã QR này đã được xác nhận trước đó."})
            return jsonify({"ok": True, "measured": False, "matched": 0,
                            "message": "Không có QR mới thuộc lượt đo đang mở."})
        results = []
        for pair, created, matched in groups:
            result = apply_research_download(pair, created, matched, style, method, user, len(posted))
            results.append(result)
        db.session.commit()
        return jsonify({
            "ok": True, "measured": all(r.get("measured") for r in results),
            "matched": sum(r.get("matched", 0) for r in results),
            "saved": sum(r.get("saved", 0) for r in results),
            "expected": sum(r.get("expected", 0) for r in results),
            "remaining": sum(r.get("remaining", 0) for r in results),
            "completed": all(r.get("completed", False) for r in results),
            "kind": results[0]["kind"],
            "seconds": round(sum(r.get("seconds", 0) for r in results), 2),
            "operations": sum(r.get("operations", 0) for r in results),
            "verified": all(r.get("verified", False) for r in results),
            "message": " | ".join(r["message"] for r in results if r.get("message")),
        })

    def apply_research_download(pair, created, matched, style, method, user, downloaded):
        task_kind = "QR_VIDEO_HANG_LOAT" if style == "bulk" else "QR_TUNG_VIDEO_PLAYLIST"
        result = {"ok": True, "kind": task_kind, "measured": False,
                  "matched": len(matched), "downloaded": downloaded}
        # Không được đổi kiểu khi đã có mã QR được ghi là đã tải theo
        # một phương thức khác: tránh chuyển nhầm kết quả đo cũ.
        if pair.measurement_download_style and pair.measurement_download_style != style:
            return {
                **result, "message": "Đã bắt đầu tải theo cách khác; không trộn hai loại nhiệm vụ trong cùng lượt đo."
            }
        old_kind = normalize_kind(pair.task_kind)
        if pair.auto_discovered:
            # Việc tải QR mới là tiêu chí phân loại chính thức.
            # Nhóm hàng loạt đòi hỏi ít nhất 2 QR mới được ghi nhận.
            pair.task_kind = task_kind
            old_kind = task_kind
        if old_kind != task_kind:
            # Giảng viên có thể tích 2+ playlist/video, tạo QR cùng lúc rồi
            # lại bấm tải từng dòng. Khi đó phải dùng cặp đối chứng TỪNG QR,
            # không được ghi nhầm cặp HÀNG LOẠT đã tự khởi động.
            equivalent = ResearchComparisonPair.query.filter(
                ResearchComparisonPair.lecturer_id == user.id,
                ResearchComparisonPair.course_id == pair.course_id,
                ResearchComparisonPair.active.is_(True),
                ResearchComparisonPair.task_kind == task_kind,
                ResearchComparisonPair.qr_count == pair.qr_count,
                ResearchComparisonPair.video_count == pair.video_count,
                ResearchComparisonPair.playlist_count == pair.playlist_count,
                ResearchComparisonPair.playlist_video_count == pair.playlist_video_count,
                ResearchComparisonPair.measurement_started_at.is_(None),
                ResearchComparisonPair.measurement_verified.is_(False),
            ).order_by(ResearchComparisonPair.created_at, ResearchComparisonPair.id).first()
            if not equivalent:
                return {
                    **result,
                    "message": "Đã nhận diện thao tác tải đúng loại, nhưng chưa có cặp đối chứng phù hợp để chốt phép đo."
                }
            equivalent.measurement_started_at = pair.measurement_started_at
            equivalent.measurement_qr_ids = pair.measurement_qr_ids
            equivalent.measurement_operations = pair.measurement_operations
            equivalent.measurement_single_videos = pair.measurement_single_videos
            equivalent.measurement_single_playlists = pair.measurement_single_playlists
            equivalent.measurement_bulk_videos = pair.measurement_bulk_videos
            equivalent.measurement_saved_qr_ids = pair.measurement_saved_qr_ids or "[]"
            equivalent.measurement_pending_qr_ids = pair.measurement_pending_qr_ids or "[]"
            # Reset hoàn toàn cặp ban đầu: được sử dụng cho lần đo khác.
            pair.measurement_started_at = None
            pair.measurement_qr_ids = "[]"
            pair.measurement_saved_qr_ids = "[]"
            pair.measurement_pending_qr_ids = "[]"
            pair.measurement_download_style = None
            pair.measurement_operations = 0
            pair.measurement_single_videos = 0
            pair.measurement_single_playlists = 0
            pair.measurement_bulk_videos = 0
            pair = equivalent
            session["research_measurement_id"] = pair.id

        if pair.measurement_download_style and pair.measurement_download_style != style:
            return {
                **result, "message": "Không trộn tải từng dòng và tải tất cả trong cùng một lượt đo."
            }
        pair.measurement_download_style = style
        merge_research_actions(pair)
        if method == "not_verified":
            pair.measurement_pending_qr_ids = json.dumps(sorted(research_pending_qr_ids(pair) | set(matched)))
            reported_ops = request.form.get("operations_count", type=int)
            if not research_action_log(pair) and reported_ops is not None and 0 < reported_ops <= 100000:
                pair.measurement_operations = max(
                    pair.measurement_operations or 0, reported_ops
                )
            pair.updated_at = utcnow()
            return {
                **result, "message": "Đã ghi nhận yêu cầu tải "
                     f"{len(matched)}/{len(created)} QR của lượt đo; "
                     "đang chờ giảng viên xác nhận tệp đã lưu."
            }
        if not research_measurement_complete_qrs(pair):
                return {
                **result, "message": "Chưa tạo đủ QR mới theo khối lượng đối chứng."
            }
        saved = research_saved_qr_ids(pair)
        for qr_id in matched:
            if qr_id not in saved:
                saved.append(qr_id)
        pair.measurement_saved_qr_ids = json.dumps(saved)
        pair.measurement_pending_qr_ids = json.dumps(sorted(research_pending_qr_ids(pair) - set(saved)))
        if method == "manual_confirmed":
            pair.measurement_save_method = "manual_confirmed"
        reported_ops = request.form.get("operations_count", type=int)
        if not research_action_log(pair) and reported_ops is not None and 0 < reported_ops <= 100000:
            pair.measurement_operations = max(pair.measurement_operations or 0, reported_ops)
        pair.updated_at = utcnow()
        complete = set(saved) == set(created)
        result.update({"measured": True, "saved": len(saved), "expected": len(created),
                       "remaining": max(0, len(created) - len(saved)),
                       "completed": complete, "confirmation_method": method})
        if complete:
            ended = utcnow()
            started = pair.measurement_started_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            duration = (ended - started).total_seconds()
            if duration <= 0 or duration > 864000:
                return {**result, "completed": False,
                    "message": "Thời gian đo ngoài giới hạn, cần quản trị viên kiểm tra."}
            pair.webapp_seconds = round(duration, 2)
            pair.webapp_operations = max(1, pair.measurement_operations or 1)
            pair.measurement_finished_at = ended
            pair.measurement_saved_at = ended
            pair.measurement_save_method = pair.measurement_save_method or method
            pair.measurement_verified = (
                pair.measurement_save_method == "directory_picker"
                and pair.measurement_start_source != "server_fallback"
            )
            result.update({"seconds": pair.webapp_seconds, "operations": pair.webapp_operations,
                           "verified": pair.measurement_verified})
            if session.get("research_measurement_id") == pair.id:
                session.pop("research_measurement_id", None)
                session.pop("research_measurement_nonce", None)
        return result

    @app.get("/research/auto/files")
    @login_required
    def research_auto_files():
        pair = active_research_measurement(current_user().id)
        if not pair or not research_measurement_complete_qrs(pair):
            return jsonify({"ok": False, "reason": "incomplete"}), 409
        ids = research_created_qr_ids(pair)
        qrs = {qr.id:qr for qr in QrCode.query.filter(QrCode.id.in_(ids)).all()}
        return jsonify({"ok":True,"pair_id":pair.id,
                        "files":[{"id":i,"name":qr_download_name(qrs[i]),
                                  "url":url_for("qr_png", qr_id=i)} for i in ids]})

    @app.get("/research/auto/zip")
    @login_required
    def research_auto_zip():
        pair = active_research_measurement(current_user().id)
        if not pair or not research_measurement_complete_qrs(pair):
            abort(409)
        ids = research_created_qr_ids(pair)
        qrs = {qr.id:qr for qr in QrCode.query.filter(QrCode.id.in_(ids)).all()}
        memory = io.BytesIO()
        names = set()
        with zipfile.ZipFile(memory, "w", zipfile.ZIP_DEFLATED) as archive:
            for i in ids:
                qr = qrs[i]
                data = io.BytesIO()
                generate_branded_qr(qr).save(data, format="PNG")
                filename = qr_download_name(qr)
                if filename in names:
                    stem, ext = os.path.splitext(filename)
                    filename = f"{stem}_{qr.slug}{ext}"
                names.add(filename)
                archive.writestr(filename, data.getvalue())
        memory.seek(0)
        return send_file(memory, mimetype="application/zip",
                         as_attachment=True, download_name=f"QR_thuc_nghiem_{pair.pair_code}.zip")

    @app.post("/research/auto/complete")
    @login_required
    def research_auto_complete():
        """Hoàn tất CHỈ SAU lưu; fallback cần GV xác nhận đã giải nén đúng thư mục."""
        pair = active_research_measurement(current_user().id)
        if not pair or not research_measurement_complete_qrs(pair):
            return jsonify({"ok":False,"message":"Chưa đủ mã QR mới thuộc đúng học phần và nhiệm vụ."}), 409
        method = (request.form.get("save_method") or "").strip()
        if method not in {"directory_picker", "manual_confirmed"}:
            abort(400)
        if method == "manual_confirmed" and request.form.get("user_confirmed") != "yes":
            return jsonify({"ok":False,"message":"Cần xác nhận đã tải và lưu đủ tệp QR."}), 400
        raw_ids = request.form.get("saved_qr_ids", "")
        try:
            saved_ids = json.loads(raw_ids)
        except (TypeError, ValueError):
            abort(400)
        created_ids = research_created_qr_ids(pair)
        if not isinstance(saved_ids, list) or len(saved_ids) != len(created_ids) or (
            set(saved_ids) != set(created_ids)):
            return jsonify({"ok":False,"message":"Danh sách QR đã lưu không khớp mã QR được tạo mới."}), 400
        reported_ops = request.form.get("operations_count", type=int)
        if reported_ops is None or reported_ops < 1 or reported_ops > 100000:
            return jsonify({"ok":False,"message":"Chưa có số thao tác được ghi."}), 400
        finished_at = utcnow()
        started_at = pair.measurement_started_at
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=timezone.utc)
        elapsed = (finished_at - started_at).total_seconds()
        if elapsed <= 0 or elapsed > 864000:
            return jsonify({"ok":False,"message":"Thời gian đo vượt giới hạn; cần quản trị viên kiểm tra."}), 409
        pair.measurement_operations = max(pair.measurement_operations or 0, reported_ops)
        pair.webapp_operations = pair.measurement_operations
        pair.webapp_seconds = round(elapsed, 2)
        pair.measurement_finished_at = finished_at
        pair.measurement_saved_at = finished_at
        pair.measurement_save_method = method
        # Chỉ lượt lưu PNG trực tiếp qua API trình duyệt mới được tính
        # là đã xác minh. ZIP tự xác nhận giữ lại để kiểm tra, KHÔNG trộn
        # vào các tỷ lệ giảm thời gian/thao tác của báo cáo khoa học.
        pair.measurement_verified = method == "directory_picker"
        pair.updated_at = finished_at
        db.session.commit()
        session.pop("research_measurement_id", None)
        session.pop("research_measurement_nonce", None)
        return jsonify({"ok":True,"elapsed_seconds":pair.webapp_seconds,
                        "operations":pair.webapp_operations,"qr_count":pair.qr_count,
                        "save_method":method})

    @app.post("/research/comparison/<int:pair_id>/reset")
    @login_required
    def research_measurement_admin_reset(pair_id):
        user = current_user()
        if user.role != "admin":
            abort(403)
        pair = db.session.get(ResearchComparisonPair, pair_id) or abort(404)
        if not pair.active or pair.measurement_verified:
            flash("Chỉ đặt lại được lượt đo chưa hoàn thành.", "warning")
            return redirect(url_for("research_page") + "#cap-do-chi-tiet")
        reason = (request.form.get("reason") or "").strip()
        if len(reason) < 5:
            flash("Vui lòng ghi lý do đặt lại (từ 5 ký tự).", "warning")
            return redirect(url_for("research_page") + "#cap-do-chi-tiet")
        pair.measurement_started_at = None
        pair.measurement_start_source = None
        pair.measurement_finished_at = None
        pair.measurement_operations = 0
        pair.measurement_single_videos = 0
        pair.measurement_single_playlists = 0
        pair.measurement_bulk_videos = 0
        pair.measurement_verified = False
        pair.measurement_qr_ids = "[]"
        pair.measurement_saved_qr_ids = "[]"
        pair.measurement_pending_qr_ids = "[]"
        pair.measurement_download_style = None
        pair.measurement_save_method = None
        pair.measurement_saved_at = None
        pair.webapp_operations = None
        pair.webapp_seconds = None
        pair.note = ((pair.note or "") + f" | Đặt lại lượt đo: {reason}")[-2000:]
        pair.updated_at = utcnow()
        db.session.commit()
        flash("Đã đặt lại phiên đo. Dữ liệu thủ công vẫn giữ nguyên.", "success")
        return redirect(url_for("research_page") + "#cap-do-chi-tiet")

    @app.post("/research/comparison/<int:pair_id>/void")
    @login_required
    def research_pair_void(pair_id):
        user = current_user()
        if user.role != "admin":
            abort(403)
        pair = db.session.get(ResearchComparisonPair, pair_id) or abort(404)
        if not pair.active:
            return redirect(url_for("research_page") + "#cap-do-chi-tiet")
        reason = (request.form.get("void_reason") or "").strip()
        if len(reason) < 5:
            flash("Cần ghi lý do loại khỏi báo cáo (ít nhất 5 ký tự).", "warning")
            return redirect(url_for("research_page") + "#cap-do-chi-tiet")
        pair.active = False
        pair.void_reason = reason[:500]
        pair.updated_at = utcnow()
        db.session.commit()
        flash(f"Đã loại lượt đo {pair.pair_code} khỏi các phép tính; bản ghi vẫn được giữ.", "success")
        return redirect(url_for("research_page") + "#cap-do-chi-tiet")

    @app.get("/admin/organization")
    @login_required
    def organization_catalog_page():
        user = current_user()
        if user.role != "admin":
            abort(403)
        catalog = catalog_admin_statistics()
        return render_template("organization_catalog.html", catalog=catalog)

    @app.post("/admin/catalog/delete")
    @login_required
    def delete_shared_catalog():
        actor = current_user()
        if actor.role != "admin":
            abort(403)
        field = request.form.get("field", "")
        old = request.form.get("old_value", "")
        if request.form.get("confirmed") != "yes":
            abort(400)
        try:
            users, courses = apply_catalog_name_change(actor, field, old, "", remove=True)
            if (users, courses) != (request.form.get("users", type=int), request.form.get("courses", type=int)):
                raise ValueError("Danh mục đã thay đổi. Vui lòng kiểm tra lại trước khi xóa.")
            db.session.commit()
            flash(f"Đã gỡ tên “{old}” khỏi {users} hồ sơ giảng viên và {courses} môn học/mô đun.", "success")
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Admin catalog removal failed")
            flash("Chưa thể xóa tên. Dữ liệu cũ được giữ nguyên.", "danger")
        return redirect(url_for("organization_catalog_page"))

    @app.post("/admin/catalog/rename")
    @login_required
    def rename_shared_catalog():
        user = current_user()
        if user.role != "admin":
            abort(403)
        field = request.form.get("field", "")
        old = request.form.get("old_value", "")
        new = request.form.get("new_value", "")
        try:
            # No deletion without replacement: an alias is merged into the
            # canonical entry by changing all referencing User/Course values.
            changed_users, changed_courses = apply_catalog_name_change(user, field, old, new)
            db.session.commit()
            flash(f"Đã cập nhật {changed_users} hồ sơ giảng viên và {changed_courses} môn học/mô đun. "
                  "Tên trùng hoặc tên sai không còn là dòng riêng trong danh mục.", "success")
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "warning")
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Admin catalog rename failed")
            flash("Chưa thể cập nhật khoa/bộ môn. Dữ liệu cũ được giữ nguyên.", "danger")
        return redirect(url_for("organization_catalog_page"))

    @app.get("/admin/lecturers")
    @login_required
    def lecturers_page():
        user = current_user()
        if user.role != "admin":
            abort(403)

        users = User.query.order_by(User.role.desc(), User.name.asc(), User.email.asc()).all()
        rows = []
        for account in users:
            channels = YouTubeChannel.query.filter_by(user_id=account.id).order_by(YouTubeChannel.created_at.asc()).all()
            channel_names = [c.title.strip() for c in channels if (c.title or "").strip()]
            if account.role == "admin":
                position = ("Quản trị viên kiêm GVCN" if
                            SchoolClass.query.filter_by(homeroom_teacher_id=account.id, active=True).first()
                            else "Quản trị viên kiêm giảng viên")
            elif SchoolClass.query.filter_by(homeroom_teacher_id=account.id, active=True).first():
                position = "Giảng viên kiêm GVCN"
            else:
                position = "Giảng viên"
            rows.append({
                "user": account,
                "channel_name": " / ".join(channel_names) if channel_names else "Chưa đồng bộ kênh",
                "position": position,
            })

        return render_template("lecturers.html", rows=rows)

    @app.post("/admin/lecturers/<int:lecturer_id>/assign-code")
    @login_required
    def assign_lecturer_code_admin(lecturer_id):
        if current_user().role != "admin":
            abort(403)
        flash("Mã giảng viên được hệ thống cấp tự động sau khi người dùng hoàn tất khai báo lần đầu.", "info")
        return redirect(url_for("lecturers_page"))

    @app.post("/admin/lecturers/<int:lecturer_id>/professional-group")
    @login_required
    def update_lecturer_professional_group(lecturer_id):
        admin = current_user()
        if admin.role != "admin":
            abort(403)
        lecturer = db.session.get(User, lecturer_id) or abort(404)
        # Quản trị viên cũng là giảng viên; được cập nhật nhóm chuyên môn của mình.
        group = (request.form.get("professional_group") or "").strip()
        if group not in {"it", "other", ""}:
            flash("Nhóm chuyên môn không hợp lệ.", "warning")
            return redirect(url_for("lecturers_page"))
        lecturer.professional_group = group or None
        db.session.commit()
        label = {"it": "Công nghệ thông tin", "other": "Khác CNTT", "": "Chưa xác định"}.get(group, "Chưa xác định")
        flash(f"Đã cập nhật nhóm chuyên môn của {lecturer.name or lecturer.email}: {label}.", "success")
        return redirect(url_for("lecturers_page"))

    @app.post("/admin/lecturers/<int:lecturer_id>/delete")
    @login_required
    def delete_lecturer_account(lecturer_id):
        """Xóa dữ liệu thuộc GV khỏi thống kê, không phá dữ liệu dùng chung.

        Toàn bộ thao tác nằm trong một transaction. Những kênh/video đang phục vụ
        học liệu của người khác phải được bàn giao nguồn trước khi xóa.
        """
        admin = current_user()
        if admin.role != "admin":
            abort(403)
        lecturer = db.session.get(User, lecturer_id) or abort(404)
        if lecturer.role != "lecturer":
            flash("Không thể xóa tài khoản Quản trị viên.", "warning")
            return redirect(url_for("lecturers_page"))
        # Hai bước xác nhận trong giao diện: không dùng prompt() của trình duyệt.
        if (request.form.get("confirm_delete") or "") != "yes":
            flash("Chưa xác nhận xóa giảng viên; dữ liệu không thay đổi.", "warning")
            return redirect(url_for("lecturers_page"))
        delete_classes_choice = request.form.get("delete_classes")
        if delete_classes_choice not in {"yes", "no"}:
            flash("Cần chọn giữ hoặc xóa lớp; dữ liệu không thay đổi.", "warning")
            return redirect(url_for("lecturers_page"))
        delete_classes = delete_classes_choice == "yes"
        has_delegated_classes = (CourseClass.query.join(Course, CourseClass.course_id == Course.id)
            .filter(Course.owner_id == lecturer.id, Course.active.is_(True),
                    CourseClass.active.is_(True),
                    CourseClass.assigned_lecturer_id.isnot(None),
                    CourseClass.assigned_lecturer_id != lecturer.id).first())
        if has_delegated_classes:
            flash("Giảng viên đang là chủ môn có lớp đã bàn giao. Hãy bàn giao toàn bộ môn phù hợp trước khi xóa tài khoản.", "warning")
            return redirect(url_for("lecturers_page"))
        # Ngăn xóa nguồn video/playlist đang được giảng viên KHÁC sử dụng.
        # Môn đã bàn giao phải bảo toàn QR đã in và lịch sử.
        handed_off_qr = (QrCode.query.join(Course, Course.id == QrCode.course_id)
            .filter(QrCode.owner_id == lecturer.id, Course.owner_id != lecturer.id).first())
        handed_off_playlist = (CoursePlaylist.query.join(Course, Course.id == CoursePlaylist.course_id)
            .join(Playlist, Playlist.id == CoursePlaylist.playlist_id)
            .join(YouTubeChannel, YouTubeChannel.id == Playlist.channel_id)
            .filter(YouTubeChannel.user_id == lecturer.id, Course.owner_id != lecturer.id).first())
        handed_off_video = (CourseVideo.query.join(Course, Course.id == CourseVideo.course_id)
            .join(Video, Video.id == CourseVideo.video_id)
            .join(YouTubeChannel, YouTubeChannel.id == Video.channel_id)
            .filter(YouTubeChannel.user_id == lecturer.id, Course.owner_id != lecturer.id).first())
        playlist_owner = aliased(YouTubeChannel)
        video_owner = aliased(YouTubeChannel)
        shared_video = (db.session.query(PlaylistVideo.id)
            .join(Video, PlaylistVideo.video_id == Video.id)
            .join(video_owner, Video.channel_id == video_owner.id)
            .join(Playlist, Playlist.id == PlaylistVideo.playlist_id)
            .join(playlist_owner, Playlist.channel_id == playlist_owner.id)
            .filter(video_owner.user_id == lecturer.id,
                    playlist_owner.user_id != lecturer.id).first())
        external_derived_video = (CourseVideo.query.join(Course, Course.id == CourseVideo.course_id)
            .join(Playlist, Playlist.id == CourseVideo.source_playlist_id)
            .join(YouTubeChannel, YouTubeChannel.id == Playlist.channel_id)
            .filter(YouTubeChannel.user_id == lecturer.id, Course.owner_id != lecturer.id).first())
        external_historical_scan = (ScanLog.query.join(Course, Course.id == ScanLog.course_id)
            .join(Video, Video.id == ScanLog.video_id)
            .join(YouTubeChannel, YouTubeChannel.id == Video.channel_id)
            .filter(YouTubeChannel.user_id == lecturer.id, Course.owner_id != lecturer.id).first())
        external_historical_watch = (WatchSession.query.join(Course, Course.id == WatchSession.course_id)
            .join(Video, Video.id == WatchSession.video_id)
            .join(YouTubeChannel, YouTubeChannel.id == Video.channel_id)
            .filter(YouTubeChannel.user_id == lecturer.id, Course.owner_id != lecturer.id).first())
        external_playlist_qr = (QrCode.query.join(Playlist, QrCode.playlist_id == Playlist.id)
            .join(YouTubeChannel, Playlist.channel_id == YouTubeChannel.id)
            .filter(YouTubeChannel.user_id == lecturer.id, QrCode.owner_id != lecturer.id).first())
        external_video_qr = (QrTargetHistory.query.join(QrCode, QrTargetHistory.qr_id == QrCode.id)
            .join(Video, QrTargetHistory.video_id == Video.id)
            .join(YouTubeChannel, Video.channel_id == YouTubeChannel.id)
            .filter(YouTubeChannel.user_id == lecturer.id, QrCode.owner_id != lecturer.id).first())
        if (handed_off_qr or handed_off_playlist or handed_off_video or shared_video
                or external_playlist_qr or external_video_qr or external_derived_video
                or external_historical_scan or external_historical_watch):
            flash("Chưa thể xóa: học liệu nguồn của giảng viên này vẫn được người khác sử dụng. "
                  "Cần bàn giao hoặc gỡ liên kết học liệu dùng chung trước để không làm hỏng QR của người khác.", "warning")
            return redirect(url_for("lecturers_page"))
        try:
            display, email = lecturer.name or lecturer.email, lecturer.email
            summary = delete_lecturer_business_data(lecturer, delete_classes=delete_classes)
            # Xóa dữ liệu xác thực/công việc và mọi dấu vết gắn định danh người dùng.
            YouTubeSyncJob.query.filter_by(user_id=lecturer.id).delete(synchronize_session=False)
            OAuthAccount.query.filter_by(user_id=lecturer.id).delete(synchronize_session=False)
            ConnectedGoogleAccount.query.filter_by(user_id=lecturer.id).delete(synchronize_session=False)
            SurveyResult.query.filter_by(owner_id=lecturer.id).delete(synchronize_session=False)
            ExperimentRun.query.filter_by(owner_id=lecturer.id).delete(synchronize_session=False)
            # Xóa cặp đối chứng thuộc GV; giữ số đo của người khác nếu chỉ là quan sát viên.
            ResearchComparisonPair.query.filter_by(lecturer_id=lecturer.id).delete(synchronize_session=False)
            ResearchComparisonPair.query.filter_by(observer_id=lecturer.id).update(
                {ResearchComparisonPair.observer_id: None}, synchronize_session=False)
            FunctionalTestRun.query.filter_by(owner_id=lecturer.id).delete(synchronize_session=False)
            ErrorLog.query.filter(or_(ErrorLog.actor_user_id == lecturer.id,
                                      func.lower(ErrorLog.actor_email) == email.casefold())).delete(synchronize_session=False)
            EditHistory.query.filter_by(changed_by=lecturer.id).delete(synchronize_session=False)
            # Nhật ký liên quan dữ liệu của người khác giữ nguyên, bỏ tham chiếu tới tài khoản đã xóa.
            HomeroomChange.query.filter_by(previous_teacher_id=lecturer.id).update(
                {HomeroomChange.previous_teacher_id: None}, synchronize_session=False)
            HomeroomChange.query.filter_by(new_teacher_id=lecturer.id).update(
                {HomeroomChange.new_teacher_id: None}, synchronize_session=False)
            HomeroomChange.query.filter_by(changed_by=lecturer.id).update(
                {HomeroomChange.changed_by: None}, synchronize_session=False)
            CourseClassTransfer.query.filter_by(previous_lecturer_id=lecturer.id).update(
                {CourseClassTransfer.previous_lecturer_id: None}, synchronize_session=False)
            CourseClassTransfer.query.filter_by(new_lecturer_id=lecturer.id).update(
                {CourseClassTransfer.new_lecturer_id: None}, synchronize_session=False)
            CourseClassTransfer.query.filter_by(changed_by=lecturer.id).update(
                {CourseClassTransfer.changed_by: None}, synchronize_session=False)
            CourseClass.query.filter_by(assigned_lecturer_id=lecturer.id).update(
                {CourseClass.assigned_lecturer_id: None}, synchronize_session=False)
            CourseTransfer.query.filter_by(previous_owner_id=lecturer.id).update(
                {CourseTransfer.previous_owner_id: None}, synchronize_session=False)
            CourseTransfer.query.filter_by(new_owner_id=lecturer.id).update(
                {CourseTransfer.new_owner_id: None}, synchronize_session=False)
            CourseTransfer.query.filter_by(changed_by=lecturer.id).update(
                {CourseTransfer.changed_by: None}, synchronize_session=False)
            CourseClass.query.filter_by(added_by=lecturer.id).update(
                {CourseClass.added_by: None}, synchronize_session=False)
            CourseVideo.query.filter_by(added_by=lecturer.id).update(
                {CourseVideo.added_by: None}, synchronize_session=False)
            CoursePlaylist.query.filter_by(added_by=lecturer.id).update(
                {CoursePlaylist.added_by: None}, synchronize_session=False)
            QrTargetHistory.query.filter_by(changed_by=lecturer.id).update(
                {QrTargetHistory.changed_by: None}, synchronize_session=False)
            # Không chạy ORM cascade từ một User đã từng load relations trong phiên.
            User.query.filter_by(id=lecturer.id).delete(synchronize_session=False)
            db.session.commit()
            class_message = (f"đã xóa {summary['classes']} lớp độc lập"
                             if delete_classes else "đã giữ nguyên danh sách lớp và sinh viên")
            flash(f"Đã xóa giảng viên {display} ({email}): {summary['courses']} môn học, "
                  f"{summary['qrs']} mã QR; {class_message}. "
                  "Dữ liệu riêng, thống kê và nhật ký lỗi đã được dọn; "
                  "lớp và học liệu dùng chung với giảng viên khác được bảo vệ.", "success")
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Không thể xóa giảng viên %s", lecturer_id)
            flash("Không thể hoàn tất việc xóa; dữ liệu không bị xóa một phần. "
                  "Vui lòng kiểm tra liên kết dữ liệu hoặc nhật ký Render.", "danger")
        return redirect(url_for("lecturers_page"))

    def delete_lecturer_business_data(lecturer: User, *, delete_classes: bool = False):
        """Xóa dữ liệu riêng GV, bảo toàn lớp nếu chọn Không; chỉ xóa lớp độc lập nếu Có."""
        uid = lecturer.id
        course_ids = [r[0] for r in db.session.query(Course.id).filter(Course.owner_id == uid).all()]
        # QR đã bàn giao sang môn của người khác phải thuộc chủ môn mới và không bị xóa.
        owned_other_qrs = (QrCode.query.join(Course, Course.id == QrCode.course_id)
            .filter(QrCode.owner_id == uid, Course.owner_id != uid).all())
        for qr in owned_other_qrs:
            qr.owner_id = qr.course.owner_id
        db.session.flush()
        qr_condition = QrCode.owner_id == uid
        if course_ids:
            qr_condition = or_(qr_condition, QrCode.course_id.in_(course_ids))
        qr_ids = [r[0] for r in db.session.query(QrCode.id).filter(qr_condition).all()]
        # Lớp GV đã dạy hoặc chủ nhiệm; chỉ xóa nếu không còn môn của GV khác áp dụng.
        affected_classes = {r[0] for r in db.session.query(CourseClass.school_class_id)
                            .filter(CourseClass.course_id.in_(course_ids)).all()} if course_ids else set()
        affected_classes.update(r[0] for r in db.session.query(SchoolClass.id)
                                .filter(SchoolClass.homeroom_teacher_id == uid).all())
        channel_ids = [r[0] for r in db.session.query(YouTubeChannel.id)
                       .filter(YouTubeChannel.user_id == uid).all()]
        # Nhật ký theo cả mã QR và course_id để không sót bản ghi QR đã ngừng hoạt động.
        if qr_ids or course_ids:
            scan_scope = []
            watch_scope = []
            if qr_ids:
                scan_scope.append(ScanLog.qr_id.in_(qr_ids))
                watch_scope.append(WatchSession.qr_id.in_(qr_ids))
            if course_ids:
                scan_scope.append(ScanLog.course_id.in_(course_ids))
                watch_scope.append(WatchSession.course_id.in_(course_ids))
            scan_filter = or_(*scan_scope)
            watch_filter = or_(*watch_scope)
            watch_ids = [r[0] for r in db.session.query(WatchSession.id).filter(watch_filter).all()]
            if watch_ids:
                WatchEvent.query.filter(WatchEvent.watch_session_id.in_(watch_ids)).delete(synchronize_session=False)
            WatchSession.query.filter(watch_filter).delete(synchronize_session=False)
            ScanLog.query.filter(scan_filter).delete(synchronize_session=False)
        if qr_ids:
            QrTargetHistory.query.filter(QrTargetHistory.qr_id.in_(qr_ids)).delete(synchronize_session=False)
            CourseVideo.query.filter(CourseVideo.qr_id.in_(qr_ids)).update(
                {CourseVideo.qr_id: None}, synchronize_session=False)
            CoursePlaylist.query.filter(CoursePlaylist.qr_id.in_(qr_ids)).update(
                {CoursePlaylist.qr_id: None}, synchronize_session=False)
            QrCode.query.filter(QrCode.id.in_(qr_ids)).delete(synchronize_session=False)
        if course_ids:
            # Số đo đối chứng theo môn đã xóa không còn hợp lệ.
            ResearchComparisonPair.query.filter(
                ResearchComparisonPair.course_id.in_(course_ids)).delete(synchronize_session=False)
            owned_links = [row[0] for row in db.session.query(CourseClass.id).filter(CourseClass.course_id.in_(course_ids)).all()]
            if owned_links:
                CourseClassTransfer.query.filter(CourseClassTransfer.course_class_id.in_(owned_links)).delete(synchronize_session=False)
            CourseTransfer.query.filter(CourseTransfer.course_id.in_(course_ids)).delete(synchronize_session=False)
            Participant.query.filter(Participant.course_id.in_(course_ids)).delete(synchronize_session=False)
            CourseVideo.query.filter(CourseVideo.course_id.in_(course_ids)).delete(synchronize_session=False)
            CoursePlaylist.query.filter(CoursePlaylist.course_id.in_(course_ids)).delete(synchronize_session=False)
            CourseClass.query.filter(CourseClass.course_id.in_(course_ids)).delete(synchronize_session=False)
            ClassGroup.query.filter(ClassGroup.course_id.in_(course_ids)).delete(synchronize_session=False)
            EditHistory.query.filter(EditHistory.entity_kind.in_(['course','Course']),
                                     EditHistory.entity_id.in_(course_ids)).delete(synchronize_session=False)
            Course.query.filter(Course.id.in_(course_ids)).delete(synchronize_session=False)
        # Lớp dùng chung: giữ nếu còn môn đang có GV khác dạy hoặc GVCN khác.
        SchoolClass.query.filter(SchoolClass.homeroom_teacher_id == uid).update(
            {SchoolClass.homeroom_teacher_id: None}, synchronize_session=False)
        # Bulk UPDATE không đồng bộ đối tượng đã load trong SQLAlchemy Session.
        # Expire để kiểm tra lớp theo DB thực tế, tránh giữ nhầm lớp mồ côi.
        db.session.expire_all()
        removed_classes = []
        for class_id in sorted(affected_classes):
            school_class = db.session.get(SchoolClass, class_id)
            if not school_class:
                continue
            still_taught = (db.session.query(CourseClass.id).join(Course, Course.id == CourseClass.course_id)
                .filter(CourseClass.school_class_id == class_id, CourseClass.active.is_(True),
                        Course.active.is_(True)).first())
            if still_taught or school_class.homeroom_teacher_id:
                continue
            removed_classes.append((class_id, school_class.code))
        if not delete_classes:
            # Giữ nguyên danh mục lớp + danh sách sinh viên khi chọn không xóa lớp.
            removed_classes = []
        if removed_classes:
            ids = [r[0] for r in removed_classes]
            class_codes = [r[1] for r in removed_classes]
            orphan_candidates = {r[0] for r in db.session.query(ClassEnrollment.student_id)
                                 .filter(ClassEnrollment.school_class_id.in_(ids)).all()}
            HomeroomChange.query.filter(HomeroomChange.school_class_id.in_(ids)).delete(synchronize_session=False)
            ClassEnrollment.query.filter(ClassEnrollment.school_class_id.in_(ids)).delete(synchronize_session=False)
            CourseClass.query.filter(CourseClass.school_class_id.in_(ids)).delete(synchronize_session=False)
            SchoolClass.query.filter(SchoolClass.id.in_(ids)).delete(synchronize_session=False)
            # Lịch sử xác định bằng mã lớp: các lớp không còn GV không tồn tại trong báo cáo.
            # Các scan/watch có course_id hoặc qr_id đã xóa ở trên; dọn phần dữ liệu mồ côi theo lớp.
            dangling_watch_ids = [r[0] for r in db.session.query(WatchSession.id)
                .filter(WatchSession.class_code.in_(class_codes)).all()]
            if dangling_watch_ids:
                WatchEvent.query.filter(WatchEvent.watch_session_id.in_(dangling_watch_ids)).delete(synchronize_session=False)
            WatchSession.query.filter(WatchSession.class_code.in_(class_codes)).delete(synchronize_session=False)
            ScanLog.query.filter(ScanLog.class_code.in_(class_codes)).delete(synchronize_session=False)
            FunctionalTestRun.query.filter(FunctionalTestRun.participant_class_code.in_(class_codes)).delete(synchronize_session=False)
            ErrorLog.query.filter(ErrorLog.actor_class_code.in_(class_codes)).delete(synchronize_session=False)
            for sid in orphan_candidates:
                student = db.session.get(Student, sid)
                if not student or ClassEnrollment.query.filter_by(student_id=sid).first():
                    continue
                # Hồ sơ SV vẫn tham gia một môn độc lập khác -> không xóa.
                if Participant.query.filter_by(participant_code=student.student_code).first():
                    continue
                Student.query.filter_by(id=sid).delete(synchronize_session=False)
        # Xóa các kênh do GV kết nối sau khi đã đảm bảo không còn dùng chung.
        if channel_ids:
            playlist_ids = [r[0] for r in db.session.query(Playlist.id).filter(Playlist.channel_id.in_(channel_ids)).all()]
            video_ids = [r[0] for r in db.session.query(Video.id).filter(Video.channel_id.in_(channel_ids)).all()]
            if playlist_ids:
                PlaylistVideo.query.filter(PlaylistVideo.playlist_id.in_(playlist_ids)).delete(synchronize_session=False)
                HubEvent.query.filter(HubEvent.channel_id.in_(channel_ids)).delete(synchronize_session=False)
                HubSubscription.query.filter(HubSubscription.channel_id.in_(channel_ids)).delete(synchronize_session=False)
                Playlist.query.filter(Playlist.id.in_(playlist_ids)).delete(synchronize_session=False)
            if video_ids:
                PlaylistVideo.query.filter(PlaylistVideo.video_id.in_(video_ids)).delete(synchronize_session=False)
                Video.query.filter(Video.id.in_(video_ids)).delete(synchronize_session=False)
            HubEvent.query.filter(HubEvent.channel_id.in_(channel_ids)).delete(synchronize_session=False)
            HubSubscription.query.filter(HubSubscription.channel_id.in_(channel_ids)).delete(synchronize_session=False)
            YouTubeChannel.query.filter(YouTubeChannel.id.in_(channel_ids)).delete(synchronize_session=False)
        return {'courses': len(course_ids), 'qrs': len(qr_ids), 'classes': len(removed_classes)}

    @app.post("/admin/lecturers/<int:lecturer_id>/reset-data")
    @login_required
    def reset_lecturer_data(lecturer_id):
        # Giữ tương thích với liên kết cũ. Từ v3.9, quản lý/xóa GV thực hiện tại trang Giảng viên.
        if current_user().role != "admin":
            abort(403)
        flash("Chức năng quản lý giảng viên đã được chuyển sang giao diện Giảng viên.", "info")
        return redirect(url_for("lecturers_page"))

    def reset_business_code_sequences():
        """Đặt lại bộ đếm ID của các bảng dùng ID để sinh mã nghiệp vụ.

        Không đặt lại sequence users vì tài khoản quản trị hiện tại được giữ lại;
        mã GV được cấp bằng bộ đếm riêng trong allocate_lecturer_code().
        """
        table_names = [Course.__tablename__, SchoolClass.__tablename__, ClassGroup.__tablename__]
        dialect = db.engine.dialect.name
        if dialect == "postgresql":
            for table_name in table_names:
                db.session.execute(text(
                    "SELECT setval(pg_get_serial_sequence(:table_name, 'id'), 1, false)"
                ), {"table_name": table_name})
        elif dialect == "sqlite":
            for table_name in table_names:
                db.session.execute(text("DELETE FROM sqlite_sequence WHERE name = :name"), {"name": table_name})

    @app.post("/admin/reset-all-data")
    @login_required
    def reset_all_data():
        user = current_user()
        if user.role != "admin":
            abort(403)
        try:
            admin_id = user.id
            # Xóa toàn bộ dữ liệu nghiệp vụ/thử nghiệm nhưng giữ tài khoản + phiên OAuth
            # của chính quản trị viên đang thao tác để không phải đăng nhập lại.
            # Tất cả tài khoản GV bị xóa nên toàn bộ mã GV đã cấp cũng được làm mới từ đầu.
            keep_models = {User, OAuthAccount}
            for _, model in reversed(backup_table_specs()):
                if model in keep_models:
                    continue
                db.session.execute(model.__table__.delete())
            OAuthAccount.query.filter(OAuthAccount.user_id != admin_id).delete(synchronize_session=False)
            User.query.filter(User.id != admin_id).delete(synchronize_session=False)
            user.lecturer_code = None
            user.profile_completed = False
            user.professional_group = None
            user.faculty_name = None
            user.department_name = None
            reset_business_code_sequences()
            db.session.commit()
            session["user_id"] = admin_id
            session.permanent = True
            flash("Đã xóa toàn bộ dữ liệu đã lưu, toàn bộ mã GV đã cấp và đặt lại bộ đếm mã nghiệp vụ. Mã GV, mã lớp và mã môn học/ mô đun mới sẽ được tạo lại từ đầu; phiên quản trị hiện tại vẫn được giữ.", "success")
            return redirect(url_for("profile_setup"))
        except Exception as exc:
            db.session.rollback()
            flash(f"Không thể xóa toàn bộ dữ liệu: {exc}", "danger")
            return redirect(url_for("index"))

    @app.route("/admin/data", methods=["GET", "POST"])
    @login_required
    def data_management():
        user = current_user()
        if user.role != "admin":
            abort(403)

        if request.method == "POST":
            upload = request.files.get("backup_file")
            confirm = (request.form.get("confirm") or "").strip()
            if not upload or not upload.filename:
                flash("Vui lòng chọn tệp sao lưu ZIP do chính hệ thống tạo.", "warning")
                return redirect(url_for("data_management"))
            if confirm != "KHÔI PHỤC":
                flash("Vui lòng nhập chính xác KHÔI PHỤC để xác nhận thao tác.", "warning")
                return redirect(url_for("data_management"))
            try:
                admin_email = user.email
                restore_from_zip(upload.stream)
                # Sau restore, user hiện tại có thể đã đổi ID hoặc không còn trong bộ dữ liệu khôi phục.
                restored_admin = User.query.filter_by(email=admin_email).first()
                record_functional_test(
                    "RESTORE", "Khôi phục dữ liệu từ bản sao lưu", True,
                    owner_id=(restored_admin.id if restored_admin else None), note=upload.filename or ""
                )
                db.session.commit()
                session.clear()
                flash("Khôi phục dữ liệu thành công. Vui lòng đăng nhập lại.", "success")
                return redirect(url_for("index"))
            except Exception as exc:
                db.session.rollback()
                db.session.add(ErrorLog(module="restore", action="Khôi phục dữ liệu", course_module="Hệ thống", actor_user_id=user.id, message="Khôi phục bản sao lưu thất bại", details=str(exc)))
                record_functional_test("RESTORE", "Khôi phục dữ liệu từ bản sao lưu", False, owner_id=user.id, note=str(exc))
                db.session.commit()
                flash(f"Khôi phục thất bại: {exc}", "danger")
                return redirect(url_for("data_management"))

        summary = {
            "videos": db.session.query(Video.id).join(YouTubeChannel).filter(
                Video.uploader_channel_id == YouTubeChannel.channel_id).count(),
            "courses": Course.query.filter_by(active=True).count(),
            "qrs": QrCode.query.filter_by(active=True).count(),
            "scans": ScanLog.query.count(),
        }
        return render_template("data_management.html", summary=summary)

    @app.get("/admin/backup.zip")
    @login_required
    def backup_zip():
        user = current_user()
        if user.role != "admin":
            abort(403)
        try:
            bio = build_backup_zip()
            record_functional_test("BACKUP", "Tạo bản sao lưu ZIP", True, owner_id=user.id)
            db.session.commit()
            return send_file(bio, mimetype="application/zip", as_attachment=True, download_name=f"sao_luu_ma_qr_{utcnow().date().isoformat()}.zip")
        except Exception as exc:
            db.session.rollback()
            record_functional_test("BACKUP", "Tạo bản sao lưu ZIP", False, owner_id=user.id, note=str(exc))
            db.session.commit()
            raise

    @app.route("/admin/restore", methods=["GET", "POST"])
    @login_required
    def restore_backup():
        # Giữ tương thích với liên kết cũ; giao diện quản trị mới dùng /admin/data.
        if current_user().role != "admin":
            abort(403)
        if request.method == "POST":
            flash("Giao diện khôi phục đã được chuyển sang mục Sao lưu & khôi phục.", "info")
        return redirect(url_for("data_management"))

    @app.get("/errors")
    @login_required
    def error_logs_page():
        if current_user().role != "admin":
            abort(403)
        logs = ErrorLog.query.order_by(ErrorLog.created_at.desc()).limit(300).all()
        action_fallback = {
            "oauth": "Đăng nhập hệ thống",
            "youtube": "Đồng bộ kênh/video",
            "websub": "Đồng bộ video",
            "reconcile": "Đồng bộ video",
            "restore": "Khôi phục dữ liệu",
            "backup": "Sao lưu dữ liệu",
            "qr": "Tạo/điều chỉnh mã QR",
            "scan": "Quét mã QR",
            "viewer": "Phát video",
        }
        student_codes = {e.actor_student_code for e in logs if e.actor_student_code}
        class_codes = {e.actor_class_code for e in logs if e.actor_class_code}
        student_by_code = {s.student_code: s for s in Student.query.filter(Student.student_code.in_(student_codes)).all()} if student_codes else {}
        class_by_code = {c.code: c for c in SchoolClass.query.filter(SchoolClass.code.in_(class_codes)).all()} if class_codes else {}
        error_rows = []
        for e in logs:
            actor = "Chưa xác định được email"
            if (e.module or "").lower() in {"websub", "reconcile"}:
                actor = (f"Hệ thống tự động xử lý – {e.actor_email}" if e.actor_email
                         else "Hệ thống tự động xử lý")
            elif e.actor_user_id:
                teacher = e.actor or db.session.get(User, e.actor_user_id)
                actor = (f"{teacher.name} ({e.actor_email or teacher.email})" if teacher
                         else f"Tài khoản đã xóa ({e.actor_email})" if e.actor_email
                         else "Tài khoản đã xóa")
            elif e.actor_email:
                actor = e.actor_email
            elif e.actor_student_code:
                st = student_by_code.get(e.actor_student_code)
                cl = class_by_code.get(e.actor_class_code)
                digits = re.sub(r"\D", "", e.actor_student_code)
                short = (digits or e.actor_student_code)[-3:]
                actor = f"{st.full_name if st else 'Sinh viên'} ({short} – {cl.name if cl else (e.actor_class_code or 'Chưa rõ lớp')})"
            elif (e.module or "").lower() == "oauth":
                actor = "Chưa xác định được email đăng nhập"
            elif (e.module or "").lower() in {"system", "youtube_api"}:
                actor = "Hệ thống xử lý (chưa xác định tài khoản)"
            error_rows.append({
                "log": e, "actor_name": actor,
                "action": e.action or action_fallback.get((e.module or "").lower(), "Xử lý hệ thống"),
                "course_module": e.course_module or "Hệ thống",
            })
        return render_template("errors.html", error_rows=error_rows)

    @app.post("/tasks/reconcile")
    @csrf.exempt
    def task_reconcile():
        key = request.headers.get("X-Task-Key") or request.args.get("key")
        if not secrets.compare_digest(str(key or ""), str(current_app.config["RECONCILE_KEY"])):
            abort(403)
        total = 0
        results = []
        for user in User.query.all():
            if not user.oauth_account:
                continue
            try:
                count = reconcile_user(user)
                total += count
                results.append({"user": user.email, "videos": count, "ok": True})
            except Exception as exc:
                friendly = _friendly_sync_error(exc)
                db.session.add(ErrorLog(
                    module="reconcile", action="Đối soát video tự động", course_module="Hệ thống",
                    actor_user_id=user.id, actor_email=user.email,
                    message="Đối soát video chưa thành công", reason=str(friendly),
                    details=safe_error_diagnostic(exc)))
                db.session.commit()
                results.append({"user": user.email, "ok": False, "error": str(exc)})
        return jsonify({"ok": True, "total_videos": total, "results": results})



BACKUP_VERSION = "4.4"

def backup_table_specs():
    """Thứ tự từ bảng cha đến bảng con, dùng chung cho sao lưu, khôi phục, xóa sạch."""
    return [
        ("users", User),
        ("oauth_accounts", OAuthAccount),
        ("connected_google_accounts", ConnectedGoogleAccount),
        ("youtube_sync_jobs", YouTubeSyncJob),
        ("youtube_channels", YouTubeChannel),
        ("playlists", Playlist),
        ("videos", Video),
        ("playlist_videos", PlaylistVideo),
        ("courses", Course),
        ("course_transfers", CourseTransfer),
        ("class_groups", ClassGroup),
        ("school_classes", SchoolClass),
        ("homeroom_changes", HomeroomChange),
        ("students", Student),
        ("class_enrollments", ClassEnrollment),
        ("course_classes", CourseClass),
        ("course_class_transfers", CourseClassTransfer),
        ("participants", Participant),
        ("qr_codes", QrCode),
        ("course_videos", CourseVideo),
        ("course_playlists", CoursePlaylist),
        ("qr_target_history", QrTargetHistory),
        ("scan_logs", ScanLog),
        ("watch_sessions", WatchSession),
        ("watch_events", WatchEvent),
        ("hub_subscriptions", HubSubscription),
        ("hub_events", HubEvent),
        ("error_logs", ErrorLog),
        ("experiment_runs", ExperimentRun),
        ("functional_test_runs", FunctionalTestRun),
        ("research_settings", ResearchSetting),
        ("survey_results", SurveyResult),
        ("edit_history", EditHistory),
    ]

def build_backup_zip():
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as zf:
        manifest = {
            "product": current_app.config.get("APP_NAME", "TẠO MÃ QR TỰ ĐỘNG TỪ VIDEO YOUTUBE"),
            "backup_version": BACKUP_VERSION,
            "created_at": utcnow().isoformat(),
            "warning": "OAuth token được lưu ở dạng mã hóa; không chia sẻ tệp backup công khai."
        }
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for name, model in backup_table_specs():
            data = [serialize_model(row) for row in model.query.all()]
            zf.writestr(f"{name}.json", json.dumps(data, ensure_ascii=False, indent=2, default=str))
    bio.seek(0)
    return bio

def restore_from_zip(fileobj):
    raw = fileobj.read()
    if len(raw) > 50 * 1024 * 1024:
        raise ValueError("Tệp backup vượt quá 50 MB.")
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        names = set(zf.namelist())
        if "manifest.json" not in names:
            raise ValueError("Không có manifest.json; đây không phải backup hợp lệ.")
        manifest = json.loads(zf.read("manifest.json"))
        if manifest.get("backup_version") not in {"2.0", "2.1", "3.0", "4.3", BACKUP_VERSION}:
            raise ValueError("Phiên bản backup không tương thích.")
        payload = {}
        for name, model in backup_table_specs():
            fn = f"{name}.json"
            if fn not in names:
                # Các bảng bổ sung ở phiên bản sau là tùy chọn để backup cũ vẫn khôi phục được.
                if name in {"research_settings", "course_playlists", "school_classes", "students", "class_enrollments", "course_classes", "connected_google_accounts", "homeroom_changes", "edit_history", "course_transfers", "course_class_transfers", "youtube_sync_jobs"}:
                    payload[name] = []
                    continue
                raise ValueError(f"Thiếu {fn} trong backup.")
            rows = json.loads(zf.read(fn))
            columns = {c.name: c for c in model.__table__.columns}
            cleaned = []
            for row in rows:
                item = {}
                for k, v in row.items():
                    col = columns.get(k)
                    if not col:
                        continue
                    if v is not None and isinstance(v, str):
                        if isinstance(col.type, DateTime):
                            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
                        elif col.type.__class__.__name__ == "Date":
                            v = date.fromisoformat(v[:10])
                    item[k] = v
                cleaned.append(item)
            payload[name] = cleaned

    # Xóa theo thứ tự ngược để tôn trọng khóa ngoại, sau đó chèn lại theo thứ tự cha -> con.
    for _, model in reversed(backup_table_specs()):
        db.session.execute(model.__table__.delete())
    db.session.flush()
    for name, model in backup_table_specs():
        rows = payload[name]
        if rows:
            db.session.execute(model.__table__.insert(), rows)
    db.session.commit()
    migrate_legacy_classes()

    # Đồng bộ lại sequence PostgreSQL sau khi khôi phục ID tường minh.
    if db.engine.dialect.name == "postgresql":
        for _, model in backup_table_specs():
            table = model.__tablename__
            if "id" in model.__table__.columns:
                db.session.execute(text(
                    f"SELECT setval(pg_get_serial_sequence('{table}','id'), COALESCE((SELECT MAX(id) FROM {table}), 1), (SELECT MAX(id) IS NOT NULL FROM {table}))"
                ))
        db.session.commit()

def acceptance_metrics(user):
    """Tính chỉ tiêu nghiệm thu.

    Khi người dùng là quản trị viên, số liệu được tổng hợp trên toàn hệ thống để
    phản ánh thực nghiệm của nhiều giảng viên/bộ môn. Nhánh người dùng thường vẫn
    được giữ để hàm có thể tái sử dụng khi cần.
    """
    scan_q = ScanLog.query.join(QrCode, ScanLog.qr_id == QrCode.id)
    if user.role != "admin":
        scan_q = scan_q.filter(managed_qr_scope(user.id))
    scans_total = scan_q.count()
    scans_success = scan_q.filter(ScanLog.success.is_(True)).count()
    scan_rate = round(100 * scans_success / scans_total, 1) if scans_total else None

    # Nghiệm thu phải nhất quán với Thống kê khai thác: chỉ loại
    # các lượt từ chối quyền YouTube có chứng cứ, không đổi kết quả gốc.
    tests_q = FunctionalTestRun.query.filter(
        FunctionalTestRun.source == "automatic",
        ~historical_oauth_denial_clause(FunctionalTestRun),
    )
    if user.role != "admin":
        tests_q = tests_q.filter(FunctionalTestRun.owner_id == user.id)
    tests_total = tests_q.count()
    tests_pass = tests_q.filter(FunctionalTestRun.passed.is_(True)).count()
    test_rate = round(100 * tests_pass / tests_total, 1) if tests_total else None

    login_q = tests_q.filter(FunctionalTestRun.case_code == "AUTH_LOGIN")
    login_total = login_q.count()
    login_pass = login_q.filter(FunctionalTestRun.passed.is_(True)).count()
    login_rate = round(100 * login_pass / login_total, 1) if login_total else None

    sync_q = tests_q.filter(FunctionalTestRun.case_code == "YT_SYNC")
    sync_total = sync_q.count()
    sync_pass = sync_q.filter(FunctionalTestRun.passed.is_(True)).count()
    sync_rate = round(100 * sync_pass / sync_total, 1) if sync_total else None

    exp_q = ExperimentRun.query if user.role == "admin" else ExperimentRun.query.filter_by(owner_id=user.id)
    comparison_keys = list(RESEARCH_COMPARISON_TASK_MAP.keys())
    manual = exp_q.filter(ExperimentRun.mode == "manual", ExperimentRun.success.is_(True), ExperimentRun.task_key.in_(comparison_keys)).all()
    webapp = exp_q.filter(ExperimentRun.mode == "webapp", ExperimentRun.success.is_(True), ExperimentRun.task_key.in_(comparison_keys)).all()
    # Chỉ so sánh các nhiệm vụ có dữ liệu ở CẢ hai phía để tránh trộn các công việc khác nhau.
    # Không trộn nhóm ghi sự kiện backend cũ vào so sánh thủ công - Web App.
    # Chỉ tính các lượt ghép cặp cùng giảng viên/học phần/loại QR/khối lượng.
    paired_query = ResearchComparisonPair.query.filter_by(active=True)
    if user.role != "admin":
        paired_query = paired_query.filter_by(lecturer_id=user.id)
    paired_totals = manual_research_summary(manual_research_rows(user))

    qr_perf_q = QrCode.query.filter(QrCode.processing_seconds.isnot(None))
    if user.role != "admin":
        qr_perf_q = qr_perf_q.filter(managed_qr_scope(user.id))
    qr_perf = [q.processing_seconds for q in qr_perf_q.all() if q.processing_seconds is not None]
    processing_values = qr_perf or [x.system_processing_seconds for x in webapp if x.system_processing_seconds is not None]
    avg_processing = sum(processing_values) / len(processing_values) if processing_values else None

    reduction_ops = paired_totals["ops_reduction"]
    reduction_time = paired_totals["time_reduction"]

    # Khảo sát được thu bằng Google Forms và thống kê trong Google Sheets để tránh nhập tay từng phiếu.
    # Web App chỉ liên kết tới nguồn khảo sát; hai chỉ tiêu hài lòng được đánh giá từ Sheets khi nghiệm thu.
    lecturer_sat = None
    student_sat = None

    participant_base = db.session.query(ScanLog.participant_code).join(QrCode, ScanLog.qr_id == QrCode.id)
    if user.role != "admin":
        participant_base = participant_base.filter(managed_qr_scope(user.id))
    # Chỉ tính GV đã thực sự tạo môn học/QR hoặc gán học liệu, không tính đăng nhập
    # quản trị thuần túy. Mỗi GV được tính tối đa một lần kể cả kiêm Admin/GVCN.
    # Sinh viên tham gia được tính theo mã SV thực tế đã quét QR.
    if user.role == "admin":
        teacher_ids = {x[0] for x in db.session.query(Course.owner_id).all()}
        teacher_ids.update(x[0] for x in db.session.query(QrCode.owner_id).all())
        participating_lecturers_q = User.query.filter(User.profile_completed.is_(True), User.id.in_(teacher_ids))
        gv_count = participating_lecturers_q.count()
        gv_non_it_count = participating_lecturers_q.filter(User.professional_group == "other").count()
    else:
        gv_count = 1
        gv_non_it_count = 1 if user.professional_group == "other" else 0
    sv_count = participant_base.filter(ScanLog.role == "SV").distinct().count()

    # Tính cả video tuyển chọn có thể sử dụng trong playlist do GV quản lý,
    # không chỉ video do chính kênh giảng viên đăng tải.
    if user.role == "admin":
        video_q = Video.query.filter(or_(
            Video.id.in_(db.session.query(PlaylistVideo.video_id)),
            Video.id.in_(db.session.query(Video.id).join(YouTubeChannel)
                         .filter(Video.uploader_channel_id == YouTubeChannel.channel_id))))
    else:
        video_q = visible_video_query(user)

    course_q = Course.query.filter_by(active=True) if user.role == "admin" else Course.query.filter_by(owner_id=user.id, active=True)
    course_count = course_q.count()

    # Chỉ tiêu nghiệm thu yêu cầu số bộ môn, vì vậy đếm tên bộ môn duy nhất.
    # Dữ liệu cũ chưa có department_name được phép dùng unit_name làm giá trị dự phòng.
    department_rows = course_q.with_entities(Course.department_name, Course.unit_name).all()
    department_keys = set()
    for department, legacy_unit in department_rows:
        department = (department or legacy_unit or "").strip()
        if department:
            department_keys.add(department.casefold())
    department_count = len(department_keys)

    metrics = [
        metric("Đăng nhập vào hệ thống", login_rate, "=", 100, "%"),
        metric("Đồng bộ video thành công", sync_rate, "=", 100, "%"),
        metric("Tỷ lệ QR quét thành công", scan_rate, ">=", 98, "%"),
        metric("Thời gian xử lý hệ thống trung bình/video", round(avg_processing, 2) if avg_processing is not None else None, "<=", 5, " giây"),
        metric("Giảm số thao tác so với thủ công", reduction_ops, ">=", 30, "%"),
        metric("Giảm tổng thời gian so với thủ công", reduction_time, ">=", 30, "%"),
        metric("Tỷ lệ ca kiểm thử chức năng đạt", test_rate, ">=", 95, "%"),
        metric("Số môn học/ mô đun thực nghiệm", course_count, ">=", 3, ""),
        metric("Số bộ môn", department_count, ">=", 2, ""),
        metric("Số sinh viên tham gia", sv_count, ">=", 50, ""),
        metric("Số video/tình huống kiểm thử", video_q.count(), ">=", 100, ""),
        metric("Mức hài lòng giảng viên", lecturer_sat, ">=", 80, "%", external=True),
        metric("Mức hài lòng sinh viên", student_sat, ">=", 80, "%", external=True),
    ]
    gv_metric = metric("Số giảng viên tham gia", gv_count, ">=", 3, "")
    gv_metric["target_display"] = ">= 3 (GV CN khác CNTT: >= 1)"
    gv_metric["value_display"] = f"{gv_count} ({gv_non_it_count})"
    gv_metric["passed"] = gv_count >= 3 and gv_non_it_count >= 1
    metrics.insert(9, gv_metric)
    return metrics


def metric(name, value, op, target, suffix, external=False):
    passed = None
    if value is not None:
        if op == ">=":
            passed = value >= target
        elif op == "<=":
            passed = value <= target
        elif op == "=":
            passed = value == target
        else:
            passed = None
    return {"name": name, "value": value, "op": op, "target": target, "suffix": suffix, "passed": passed, "external": external}


def serialize_model(obj):
    out = {}
    for col in obj.__table__.columns:
        value = getattr(obj, col.name)
        if hasattr(value, "isoformat"):
            value = value.isoformat()
        out[col.name] = value
    return out
