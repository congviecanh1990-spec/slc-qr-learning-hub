/* Đo đối chứng ngay trong Kho học liệu.
   Nhiệm vụ được PHÂN LOẠI BẰNG NÚT TẢI QR THỰC TẾ, không bằng checkbox.
   Tải ở từng dòng -> từng QR; lưu tất cả >=2 QR -> hàng loạt.
   Không đọc/ghi đường dẫn cá nhân. Với tải native của Chrome, chỉ chốt
   sau khi GV xác nhận đã lưu; giữ tách biệt dữ liệu tự xác nhận và
   dữ liệu hệ thống kiểm chứng độc lập. */
(() => {
  'use strict';
  const api=window.researchMeasurement;
  if(!api)return;
  const measurementPage=Boolean(document.getElementById('videos')||document.getElementById('qr-course-filter'));
  const csrf=document.querySelector('meta[name="csrf-token"]')?.content||'';
  const status=document.getElementById('researchQrStatus');
  let active=null,ops=0,lastSent=-1,preflight=null,confirming=false;
  const draftKey='slc-shared-qr-draft-v2:'+api.userId;
  const logKey=id=>'slc-qr-action-log-v2:'+api.userId+':'+id;
  let draft=null,actions=[];
  try{draft=JSON.parse(sessionStorage.getItem(draftKey)||'null');}catch(_){}
  if(draft && (Date.now()-draft.started>7200000 || Date.now()<draft.started || !Array.isArray(draft.actions)))draft=null;
  function saveDraft(){try{if(draft)sessionStorage.setItem(draftKey,JSON.stringify(draft));else sessionStorage.removeItem(draftKey);}catch(_){}}
  function action(label){return {id:crypto.randomUUID?.()||Date.now().toString(36)+'_'+Math.random().toString(36).slice(2),label:label.slice(0,160),at:Date.now()};}
  function trackDraft(label){
    if(active)return;
    if(!draft)draft={started:Date.now(),actions:[]};
    draft.actions.push(action(label));saveDraft();
  }
  function attachShared(form){
    if(!draft&&!active)trackDraft('Tạo mã QR');
    const fields={research_shared:1,research_elapsed_ms:draft?Math.max(0,Date.now()-draft.started):0,research_ops:draft?.actions.length||ops||1,research_actions:JSON.stringify(active?actions:draft?.actions||[])};
    for(const [name,value] of Object.entries(fields)){
      let input=form.querySelector('input[name="'+name+'"]');
      if(!input){input=document.createElement('input');input.type='hidden';input.name=name;form.append(input);}
      input.value=String(value);
    }
  }
  function storeActions(){if(active)try{sessionStorage.setItem(logKey(active.id),JSON.stringify(actions));}catch(_){}}
  function track(label){if(active)addOperation(label);else trackDraft(label);}
  // A trusted navigation click starts a clean draft, not a page reload.
  document.addEventListener('click',event=>{
    if(!event.isTrusted)return;
    const link=event.target.closest('nav a');
    if(!link)return;
    const path=new URL(link.href,location.href).pathname;
    if(link.closest('.pagination')){
      if(link.closest('.page-item.disabled,.page-item.active'))return;
      const dest=new URL(link.href,location.href);
      const kind=dest.hash==='#playlists'?'playlist':'video';
      track('Chuyển trang '+kind+' '+(dest.searchParams.get(kind==='playlist'?'p_page':'v_page')||'1'));
      return;
    }
    if(!link.closest('.navbar'))return;
    if(path==='/videos'){
      if(active)addOperation('Mở Kho video học liệu');
      else trackDraft('Mở Kho video học liệu');
    }else if(path==='/qr'&&active)addOperation('Mở Mã QR động');
  },true);
  // An error response is not a valid continuation of a draft.
  if(location.pathname.startsWith('/videos/qr/')||location.pathname.startsWith('/playlists/bulk-create')){
    draft=null;saveDraft();
  }
  if(!measurementPage)return;
  // Server là nguồn trạng thái duy nhất, dùng chung giữa các trang và tab.
  let pendingDownloads=[];
  function setPending(items){
    pendingDownloads=(Array.isArray(items)?items:[]).map(item=>({
      style:item.style,ids:item.ids,key:item.style+':'+item.ids.join(',')
    }));
    showPendingConfirmation();
  }
  function persistPending(){} // Không lưu trạng thái chốt cục bộ.
  function queuePending(){return refresh();}
  let idleConfirmationMessage='Chưa có lượt tải QR mới cần xác nhận. Nút sẽ bật sau khi tải mã thuộc lượt đo.';
  // Hai vị trí cố định trong giao diện: gần playlist và gần danh sách video.
  // Không tạo nút động trong thông báo, vì nội dung thông báo có thể bị thay thế
  // khi tải QR hoặc khi bộ đếm đồng bộ làm nút biến mất.
  function showPendingConfirmation(){
    const total=pendingDownloads.reduce((n,item)=>n+item.ids.length,0);
    for(const panel of document.querySelectorAll('.research-qr-confirmation')){
      const button=panel.querySelector('.research-qr-confirm-button');
      const cancel=panel.querySelector('.research-qr-confirm-cancel');
      const state=panel.querySelector('.research-qr-confirm-state');
      const emphasis=panel.querySelector('.research-qr-confirm-emphasis');
      if(button)button.disabled=confirming||pendingDownloads.length===0;
      if(cancel)cancel.hidden=pendingDownloads.length===0;
      if(emphasis)emphasis.hidden=pendingDownloads.length===0;
      if(state){
        state.textContent=pendingDownloads.length
          ? 'Đã ghi nhận yêu cầu tải '+total+' mã QR trong '+
            pendingDownloads.length+' lượt. Sau khi kiểm tra tệp đã lưu trên máy,'
          : idleConfirmationMessage;
        state.classList.toggle('text-muted',pendingDownloads.length===0);
        state.classList.toggle('text-primary',pendingDownloads.length>0);
      }
    }
  }
  async function confirmPendingDownloads(){
    if(confirming||!pendingDownloads.length)return;
    confirming=true;showPendingConfirmation();
    let confirmedRequests=0,failedMessage='',lastResult=null;
    for(const item of [...pendingDownloads]){
      const result=await recordDownload(item.style,item.ids,'manual_confirmed',true);
      if(!result?.measured && result?.matched===0){
        pendingDownloads=pendingDownloads.filter(x=>x.key!==item.key);persistPending();continue;
      }
      if(!result?.measured){
        failedMessage=result?.message||'Lượt tải chưa khớp với phiên tạo QR mới.';
        break;
      }
      lastResult=result;
      pendingDownloads=pendingDownloads.filter(x=>x.key!==item.key);
      confirmedRequests+=1;
      persistPending();
    }
    confirming=false;
    await refresh();
    if(failedMessage){
      idleConfirmationMessage='Chưa chốt được: '+failedMessage;
      announce(idleConfirmationMessage,true);
    }else if(confirmedRequests && lastResult){
      if(lastResult.completed){
        idleConfirmationMessage='Đã chốt lượt đo: lưu đủ '+lastResult.expected+
          ' mã QR theo xác nhận của giảng viên. Kết quả chưa được kiểm chứng độc lập.';
      }else{
        idleConfirmationMessage='Đã xác nhận lưu '+lastResult.saved+'/'+
          lastResult.expected+' mã QR. Còn '+lastResult.remaining+
          ' mã chưa được xác nhận; hãy tải/lưu các mã còn lại để chốt lượt đo.';
      }
      announce(idleConfirmationMessage);
    }
    showPendingConfirmation();
  }
  async function cancelPendingDownloads(){
    if(confirming)return;
    confirming=true;showPendingConfirmation();
    try{
      await post(api.cancelPendingUrl);
      idleConfirmationMessage='Đã hủy yêu cầu xác nhận. Hãy tải lại QR khi cần chốt lượt đo.';
      announce(idleConfirmationMessage,true);
    }catch(e){announce('Không hủy được yêu cầu: '+e.message,true);}
    finally{confirming=false;await refresh();showPendingConfirmation();}
  }
  document.addEventListener('click',event=>{
    if(event.target.closest('.research-qr-confirm-button')){
      // Đếm chính nút xác nhận TRƯỚC khi gửi số thao tác chốt lên máy chủ.
      if(event.isTrusted && !confirming && pendingDownloads.length && active)addOperation('Xác nhận đã lưu đủ tệp QR');
      confirmPendingDownloads();
    }else if(event.target.closest('.research-qr-confirm-cancel')){
      cancelPendingDownloads();
    }
  });

  document.addEventListener('submit',event=>{
    if(event.target.matches('form[action$="/qr/delete-all"],form[action*="/qr/delete-course/"]') && !event.defaultPrevented){
      pendingDownloads=[];persistPending();draft=null;saveDraft();
    }
  });
  const sessionKey=()=>active?'slc-qr-ops:'+active.id+':'+active.nonce:'';
  const labels={
    QR_TUNG_VIDEO_PLAYLIST:'Tạo QR cho từng video hoặc playlist',
    QR_VIDEO_HANG_LOAT:'Tạo QR hàng loạt'
  };
  function announce(message,warning=false){
    if(!status)return;
    status.textContent=message;
    status.classList.remove('d-none','alert-info','alert-warning');
    status.classList.add(warning?'alert-warning':'alert-info');
  }
  async function post(url,fields={},extraHeaders={}){
    const data=new FormData();
    if(csrf)data.set('csrf_token',csrf);
    for(const [key,value] of Object.entries(fields))data.set(key,String(value));
    const response=await fetch(url,{
      method:'POST',body:data,credentials:'same-origin',
      headers:extraHeaders,cache:'no-store'
    });
    let value={};
    try{value=await response.json();}catch(_){}
    if(!response.ok)throw Error(value.message||value.reason||'Không thể xác nhận tác vụ trên máy chủ.');
    return value;
  }
  async function refresh(){
    try{
      const response=await fetch(api.statusUrl,{credentials:'same-origin',cache:'no-store'});
      if(!response.ok)return;
      const data=await response.json();
      if(!confirming)setPending(data.pending);
      if(data.active){
        active=data;
        if(data.shared){
          let local=[];try{local=JSON.parse(sessionStorage.getItem(logKey(data.id))||'[]');}catch(_){}
          actions=[...new Map([...(data.actions||[]),...local,...(draft?.actions||[])].map(x=>[x.id,x])).values()].sort((a,b)=>a.at-b.at);
          ops=actions.length||data.operations||0;storeActions();draft=null;saveDraft();
        }else{try{ops=Math.max(data.operations||0,Number(sessionStorage.getItem(sessionKey()))||0);}catch(_){ops=data.operations||0;}}
        if(data.saved>0 && !pendingDownloads.length){
          idleConfirmationMessage='Đã xác nhận lưu '+data.saved+'/'+data.expected+
            ' mã QR. Còn '+data.remaining+
            ' mã chưa được xác nhận; tải/lưu phần còn lại để chốt lượt đo.';
          announce(idleConfirmationMessage);
        }else if(data.created && !pendingDownloads.length){
          announce('Đang đo tự động: '+data.code+' · đã tạo '+data.created+'/'+data.expected+
            ' QR. Kết quả được phân loại khi bạn tải QR ở từng dòng hoặc tải tất cả.');
        }
        showPendingConfirmation();
      }else {active=null;ops=0;showPendingConfirmation();}
    }catch(_){}
  }
  function addOperation(label){
    if(!active)return;
    if(active.shared){actions.push(action(label||'Thao tác QR'));ops=actions.length;storeActions();}
    else ops=Math.min(100000,ops+1);
    try{sessionStorage.setItem(sessionKey(),String(ops));}catch(_){}
  }
  async function begin(course,kind,selectedCount=null){
    if(!course)return;
    if(active && String(active.course_id)===String(course))return;
    if(preflight)return preflight;
    preflight=(async()=>{
      try{
        const fields={course_id:course,task_kind:kind};
        if(selectedCount!==null)fields.selected_count=selectedCount;
        const result=await post(api.startUrl,fields);
        if(result.active){
          active=result;ops=Math.max(1,result.operations||0);
          try{sessionStorage.setItem(sessionKey(),String(ops));}catch(_){}
          announce('Bắt đầu đo lượt '+result.code+'. Phân loại nhiệm vụ sẽ theo cách tải QR thực tế.');
        }
      }catch(e){
        announce('Phép đo chưa bắt đầu: '+e.message,true);
      }finally{preflight=null;}
    })();
    return preflight;
  }
  const pickCourse=form=>{
    if(form.id==='playlistBulkActions'||form.id==='assignVideoForm')
      return form.querySelector('[name="course_id"]')?.value||'';
    if(form.matches('.video-qr-actions,.playlist-qr-actions'))
      return form.querySelector('[name="course_id"]')?.value||'';
    if(form.matches('.playlist-course-form')){
      const checked=[...form.querySelectorAll('[name="course_ids"]:checked')];
      return checked.length===1?checked[0].value:'';
    }
    return '';
  };
  const isPlaylistBulk=form=>form.id==='playlistBulkActions';
  const isVideoBulk=form=>form.id==='assignVideoForm';
  const isDownloadButton=button=>Boolean(button?.matches(
    '#assignVideoForm button[formaction*="/videos/qr/download-selected"]'));
  function selectedNumber(form,submitter=null){
    if(isPlaylistBulk(form))return window.playlistBulkSelection?.selectedCount()||0;
    if(isVideoBulk(form)){
      // QR theo môn áp dụng cho mọi video độc lập đã gán môn trên mọi trang.
      if(submitter?.formAction?.includes('/videos/qr/bulk-selected')){
        const choice=form.querySelector('[name="course_id"]')?.selectedOptions?.[0];
        return Math.max(0,Number(choice?.dataset.assignedVideoCount)||0);
      }
      const checked=window.videoBulkSelection?.selectedCount()||0;
      if(!submitter || submitter.formAction?.includes('/videos/qr/download-selected'))return checked;
      // Nút Gán môn còn áp dụng cho môn được chọn ở cột QR từng dòng.
      return checked+(window.videoBulkSelection?.selectedQrCourseCount?.()||0);
    }
    return 1;
  }
  // Khởi động trước POST gán môn/tạo QR để thời gian chạy trên máy chủ bao gồm
  // cả thao tác tạo và lưu, không chỉ thời gian sinh ảnh QR.
  document.addEventListener('submit',async event=>{
    const form=event.target;
    if(event.defaultPrevented || event.submitter?.dataset.unassignScope)return;
    if(!form.matches('#playlistBulkActions,#assignVideoForm,.playlist-course-form,.playlist-qr-actions,.video-qr-actions'))
      return;
    if(isDownloadButton(event.submitter)){
      event.preventDefault();event.stopImmediatePropagation();
      await downloadAll(form,event.submitter.formAction);
      return;
    }
    const endpoint=new URL(event.submitter?.formAction||form.action,location.href).pathname;
    if(endpoint==='/videos/qr/bulk-selected'||endpoint==='/playlists/bulk-create-course-qrs'||form.matches('.video-qr-actions,.playlist-qr-actions')){
      attachShared(form);
    }
    // Gán môn không tạo bản ghi đo riêng; bản nháp đi cùng tới lần tạo QR.
  },true);

  function rowTitle(el){return el.closest('tr.library-target-row')?.querySelector('td:nth-child(2) .fw-semibold')?.textContent.trim()||'Học liệu';}
  // Chỉ đếm hành động thật; không xóa bản nháp khi phân trang hoặc lọc.
  document.addEventListener('click',event=>{
    if(!event.isTrusted)return;
    const target=event.target.closest('button,a');
    if(target && !target.disabled && !target.closest('[data-unassign-scope],.research-qr-confirm-button,.research-qr-confirm-cancel')){
      const relevant=target.closest('#playlistBulkActions,#assignVideoForm,#playlistLibraryFilterForm,#videoLibraryFilterForm,.course-picker,.video-qr-actions,.playlist-qr-actions,.qr-course-actions') ||
        target.matches('a[data-research-inventory-zip],a.qr-save-picker,a.video-qr-download,a.playlist-qr-download');
      if(relevant){
        const download=target.matches('a[data-research-inventory-zip],a.qr-save-picker,a.video-qr-download,a.playlist-qr-download,#playlistBulkDownloadQr,button[formaction*="download-selected"]');
        if(!target.dataset.sharedQr && (active||!download))track(target.matches('.course-picker-toggle')?'Mở danh sách môn học – '+rowTitle(target):target.textContent.trim().replace(/\s+/g,' ')||'Thao tác QR');
      }
    }
    const inventoryZip=event.target.closest('a[data-research-inventory-zip]');
    if(inventoryZip){
      event.preventDefault();event.stopImmediatePropagation();
      if(!inventoryZip.classList.contains('disabled'))downloadInventoryZip(inventoryZip);
      return;
    }
    const rowLink=event.target.closest('a.playlist-qr-download,a.video-qr-download,a.qr-save-picker');
    // Tải PNG thành công qua HTTP chưa chứng minh người dùng đã lưu file.
    // Ghi nhận lượt tải rồi đề nghị chính GV xác nhận đã lưu vào máy.
    if(rowLink && !rowLink.dataset.sharedQr && rowLink.href && rowLink.getAttribute('href')!=='#'){
      const match=new URL(rowLink.href,location.href).pathname.match(/\/qr\/(\d+)\/png$/);
      if(match){
        const ids=[Number(match[1])];
        if(rowLink.matches('.qr-save-picker') && typeof window.showSaveFilePicker==='function' && window.isSecureContext)return;
        recordDownload('row',ids,'not_verified').then(result=>{
          if(result?.matched>0)queuePending('row',ids);
          else{
            idleConfirmationMessage='Đã tải QR, nhưng mã này chưa thuộc lượt đo tạo QR mới. '+
              'Hãy tạo QR trong lượt đo mới để kích hoạt xác nhận.';
            showPendingConfirmation();
          }
        });
      }
    }
  },true);
  document.addEventListener('change',event=>{
    if(event.isTrusted && event.target.matches('#playlistBulkCourse,#assignVideoForm select,.playlist-bulk-check,.video-check,#selectAllPlaylists,#selectAllVideos,.playlist-course-check,.video-course-check')){
      const el=event.target;
      const label=el.matches('.playlist-course-check,.video-course-check')?(el.checked?'Gán môn: ':'Bỏ gán môn: ')+(el.closest('label')?.textContent.trim()||el.value)+' – '+rowTitle(el):el.type==='checkbox'?(el.checked?'Tích chọn học liệu':'Bỏ tích học liệu'):'Chọn môn: '+(el.selectedOptions?.[0]?.textContent.trim()||'');
      track(label);
    }
  },true);

  async function recordDownload(style,ids,method,manual=false){
    if(!Array.isArray(ids)||!ids.length)return null;
    const classification=(style==='bulk')?
      'QR_VIDEO_HANG_LOAT':'QR_TUNG_VIDEO_PLAYLIST';
    try{
      const result=await post(api.savedUrl,{
        download_style:classification==='QR_VIDEO_HANG_LOAT'?'bulk':'row',
        qr_ids:JSON.stringify(ids),save_method:method,
        user_confirmed:manual?'yes':'no',operations_count:Math.max(1,ops),research_actions:JSON.stringify(actions)
      });
      if(result.measured){
        if(result.completed){
          announce('Đã chốt lượt đo '+labels[result.kind]+': '+
            result.seconds+' giây, '+result.operations+' thao tác'+
            (result.verified
              ?' (tệp PNG được hệ thống xác minh).'
              :' (GV đã tự xác nhận lưu; chưa kiểm chứng độc lập).'));
          const key=sessionKey();
          if(active)try{sessionStorage.removeItem(logKey(active.id));}catch(_){}
          actions=[];
          active=null;ops=0;lastSent=-1;draft=null;saveDraft();
          try{sessionStorage.removeItem(key);}catch(_){}
        }else announce('Đã xác nhận lưu '+result.saved+'/'+result.expected+
          ' QR của lượt đo; còn '+result.remaining+
          ' mã chưa xác nhận. Thời gian và thao tác vẫn tạm tính.');
      }else{
        announce(labels[classification]+'. '+(result.message||
          'Không có lượt đo đối chứng đã giao cho thao tác này.'));
      }
      if(result.measured&&!result.completed)await refresh();
      return result;
    }catch(e){
      announce('Chưa ghi được phép đo: '+e.message,true);
      return {ok:false,message:e.message};
    }
  }
  document.addEventListener('qr-download-complete',event=>{
    const a=event.target.closest('a.playlist-qr-download,a.video-qr-download,a.qr-save-picker');
    if(!a||a.dataset.sharedQr)return;
    const match=new URL(a.href,location.href).pathname.match(/\/qr\/(\d+)\/png$/);
    if(match)recordDownload('row',[Number(match[1])],'directory_picker').then(result=>{if(result?.measured){idleConfirmationMessage='Đã lưu QR vào máy. '+(result.completed?'Đã chốt lượt đo.':'Còn '+result.remaining+' mã chưa lưu.');showPendingConfirmation();}});
  });

  let inventoryDownloading=false;
  async function downloadInventoryZip(link){
    if(inventoryDownloading)return;
    inventoryDownloading=true;
    try{
      const meta=await fetch(link.href,{credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json'}});
      const manifest=await meta.json();
      if(!meta.ok||!manifest.ok||!manifest.files?.length)throw Error('Không có mã QR hợp lệ để tải.');
      const zip=await fetch(link.href,{credentials:'same-origin',cache:'no-store'});
      if(!zip.ok||!(zip.headers.get('content-type')||'').includes('zip'))throw Error('Không nhận được ZIP hợp lệ.');
      const url=URL.createObjectURL(await zip.blob()), a=document.createElement('a');
      a.href=url;a.download='Ma_QR_hoc_lieu.zip';
      document.body.appendChild(a);a.click();a.remove();
      setTimeout(()=>URL.revokeObjectURL(url),30000);
      const ids=manifest.files.filter(f=>f.measurable!==false).map(f=>Number(f.id));
      // Cùng quy trình tải ZIP và chốt thủ công như Kho video học liệu.
      const style=ids.length>=2?'bulk':'row';
      for(let i=0;i<ids.length;i+=1000)await recordDownload(style,ids.slice(i,i+1000),'not_verified');
      await refresh();
    }catch(e){announce('Không tải được QR: '+e.message,true);}
    finally{inventoryDownloading=false;}
  }

  async function downloadAll(form,endpoint){
    // Chrome không cho trang web ghi vào thư mục do người dùng chọn mà không
    // cấp quyền, đặc biệt là thư mục hệ thống (Downloads, Program Files...).
    // Vì vậy tải ONE ZIP bằng download thông thường; Chrome có thể hỏi nơi
    // lưu theo tùy chọn Settings > Downloads > Ask where to save each file.
    const allVideoQrs=isVideoBulk(form) &&
      form.querySelector('[name="download_scope"]')?.value==='all_assigned';
    const allPlaylistQrs=isPlaylistBulk(form) &&
      form.querySelector('[name="download_scope"]')?.value==='all_assigned';
    const allAssignedQrs=allVideoQrs||allPlaylistQrs;
    if(!allAssignedQrs){
      const course=pickCourse(form);
      if(!course){announce('Hãy chọn môn học/mô đun để tải QR.',true);return;}
      const n=selectedNumber(form);
      if(n<1){announce('Hãy tích chọn video hoặc playlist để tải QR.',true);return;}
    }
    announce('Đang đóng gói các mã QR thành tệp ZIP...');
    try{
      if(isPlaylistBulk(form) && !allPlaylistQrs)
        window.playlistBulkSelection?.appendSelection(form);
      else if(isVideoBulk(form) && !allVideoQrs)
        window.videoBulkSelection?.appendSelection(form);
      const data=new FormData(form);
      // Truy vấn danh sách trước để thông báo lỗi và số lượng mã chính xác.
      const apiResponse=await fetch(endpoint,{
        method:'POST',body:data,credentials:'same-origin',cache:'no-store',
        headers:{'Accept':'application/json'}
      });
      let parsed={};
      try{parsed=await apiResponse.json();}catch(_){}
      if(!apiResponse.ok||!parsed.ok)
        throw Error(parsed.message||'Không có mã QR đã tạo để tải.');
      const files=parsed.files||[];
      if(!files.length)throw Error('Chưa có mã QR hợp lệ để tải.');
      const ids=files.map(file=>Number(file.id));
      // Trả lại ZIP chuẩn với mỗi PNG đã được đặt tên theo video/playlist
      // ở phía máy chủ. Không sử dụng showDirectoryPicker/createWritable.
      const zip=await fetch(endpoint,{
        method:'POST',body:data,credentials:'same-origin',cache:'no-store'
      });
      if(!zip.ok || !(zip.headers.get('content-type')||'').includes('zip'))
        throw Error('Máy chủ không trả về tệp ZIP hợp lệ.');
      const blob=await zip.blob(),url=URL.createObjectURL(blob);
      const a=document.createElement('a');
      a.href=url;
      a.download=allVideoQrs?'Ma_QR_video_da_tao_tat_ca.zip':
        (allPlaylistQrs?'Ma_QR_playlist_da_tao_tat_ca.zip':'Ma_QR_hoc_lieu_da_chon.zip');
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(()=>URL.revokeObjectURL(url),30000);
      // Trình duyệt không báo lại cho web khi người dùng thực sự lưu ZIP:
      // không ghi nhận là tệp PNG đã được xác minh.
      const style=ids.length>=2?'bulk':'row';
      let tracked=null;
      for(let i=0;i<ids.length;i+=1000){const result=await recordDownload(style,ids.slice(i,i+1000),'not_verified');if(result?.matched>0)tracked=result;}
      if(tracked?.matched>0)await queuePending(style,ids);
      else{
        idleConfirmationMessage='Đã gửi ZIP '+ids.length+
          ' mã QR tới Chrome, nhưng chưa có QR mới thuộc lượt đo đang mở. '+
          'Nút xác nhận chỉ kích hoạt với QR mới của lượt đo.';
        announce(idleConfirmationMessage);
        showPendingConfirmation();
      }
    }catch(e){announce('Không tải được QR: '+e.message,true);}
  }

  const playlistButton=document.getElementById('playlistBulkDownloadQr');
  playlistButton?.addEventListener('click',event=>{
    if(playlistButton.disabled)return;
    event.preventDefault();
    const form=document.getElementById('playlistBulkActions');
    if(form)downloadAll(form,playlistButton.dataset.filesUrl);
  });
  const sendProgress=()=>{
    if(!active||ops===lastSent)return;
    lastSent=ops;
    post(api.progressUrl,{operations_count:ops,research_actions:JSON.stringify(actions)}).catch(()=>{lastSent=-1;});
  };
  window.setInterval(()=>{sendProgress();refresh();},4500);
  window.addEventListener('focus',refresh);
  window.addEventListener('pageshow',refresh);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh();});
  window.addEventListener('pagehide',()=>{
    if(!active)return;
    const data=new FormData();
    if(csrf)data.set('csrf_token',csrf);
    data.set('operations_count',String(ops));
    data.set('research_actions',JSON.stringify(actions));
    navigator.sendBeacon?.(api.progressUrl,data);
  });
  refresh();
})();
