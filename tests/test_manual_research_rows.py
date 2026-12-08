"""Manual observation workflow: two rows per lecturer/course, blank until saved."""
import ast
import os
from pathlib import Path
import pytest
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[1]

def test_syntax():
    ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
    env = Environment(loader=FileSystemLoader(str(ROOT / "templates")))
    for path in (ROOT / "templates").glob("*.html"):
        env.parse(path.read_text(encoding="utf-8"))

def test_manual_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", os.getenv("TEST_POSTGRES_DATABASE_URL") or "sqlite:///" + str(tmp_path / "manual.sqlite"))
    monkeypatch.setenv("AUTO_CREATE_DB", "0")
    monkeypatch.setenv("SECRET_KEY", "test-only")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "")
    import app as web
    from models import db, User, Course, ResearchSetting, ResearchComparisonPair
    app = web.create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, SESSION_COOKIE_SECURE=False)
    with app.app_context():
        db.create_all()
        admin = User(name="Admin", email="admin@local.test", role="admin", profile_completed=True)
        teacher = User(name="Teacher", email="teacher@local.test", role="lecturer", profile_completed=True)
        db.session.add_all([admin, teacher])
        db.session.flush()
        db.session.add_all([Course(name="Python", code="HP1", owner_id=teacher.id),
                            Course(name="Toán rời rạc", code="HP2", owner_id=teacher.id)])
        db.session.commit()
        aid, tid = admin.id, teacher.id
        rows = web.manual_research_rows(admin)
        assert len(rows) == 4
        assert all(not r["values"] for r in rows)
        key = rows[0]["key"]
        assert web.manual_research_summary(rows)["time_reduction"] is None
    form = dict(form_type="manual_pair_row", row_key=key, qr_count="10",
                manual_operations="100", webapp_operations="20",
                manual_seconds="200", webapp_seconds="50")
    with app.test_client() as client:
        with client.session_transaction() as ss:
            ss["user_id"] = aid
        page = client.get("/research")
        assert page.status_code == 200
        assert page.data.count(b'data-row-key=') == 20
        assert b'name="row_key"' not in page.data
        cell = dict(form_type="manual_pair_cell", row_key=key, field="qr_count", value="10")
        response = client.post("/research", data=cell)
        assert response.status_code == 200 and response.json["ok"]
        assert response.json["totals"]["paired_count"] == 0
        response = client.post("/research", data=dict(cell, field="manual_operations", value="100"))
        assert response.status_code == 200
        with app.app_context():
            values = next(r["values"] for r in web.manual_research_rows() if r["key"] == key)
            assert values["qr_count"] == 10 and values["manual_operations"] == 100
        assert client.post("/research", data=dict(cell, value="-1")).status_code == 400
        assert client.post("/research", data=form).status_code == 302
        with app.app_context():
            rows = web.manual_research_rows()
            summary = web.manual_research_summary(rows)
            assert summary["paired_count"] == 1
            assert summary["ops_reduction"] == 80.0
            assert summary["time_reduction"] == 75.0
            assert ResearchComparisonPair.query.count() == 0
        assert client.get("/research").status_code == 200
        assert client.post("/research", data=dict(form, webapp_seconds="nan")).status_code == 302
        with app.app_context():
            assert web.manual_research_summary(web.manual_research_rows())["time_reduction"] == 75.0
        assert client.post("/research", data=dict(form, webapp_seconds="")).status_code == 302
        with app.app_context():
            assert web.manual_research_summary(web.manual_research_rows())["paired_count"] == 0
        assert client.post("/research", data=form).status_code == 302
        with client.session_transaction() as ss:
            ss["user_id"] = tid
        assert client.get("/research").status_code == 302
        assert client.post("/research", data=dict(form, webapp_seconds="1")).status_code == 302
        assert client.post("/research/auto/start", data={}).status_code == 410
        with app.app_context():
            assert web.manual_research_summary(web.manual_research_rows())["time_reduction"] == 75.0
            assert ResearchSetting.query.filter_by(key=key).count() == 1
