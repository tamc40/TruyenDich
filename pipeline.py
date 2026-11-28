"""Bounded download/OCR pipeline, independent of the displayed chapter."""
import copy
import hashlib
import logging
from pathlib import Path
import queue
import threading
import time
import uuid
from PIL import Image, ImageOps
from core import OfflineEngine, Cancelled, AccessError, check_cancel, fetch_chapter, download_image, new_session, storage_path
from data import CombinedCancel, atomic_json, atomic_image, load_groups, load_manifest, recover_file, validate_image, digest_file, page_id, natural_key, commit_page, folder_lock, Superseded

from version import DOCUMENT_VERSION as VERSION

class SourceProducer:
    """Two reusable sessions per job, bounded by the shared image pool.

    A lane resubmits after each image so another chapter can take its turn.
    Sessions belong to a lane and are never used by two threads at once.
    """
    def __init__(self,pool,step,finish,cancel,workers=2):
        self.pool=pool;self.step=step;self.finish=finish;self.cancel=cancel;self.finished=threading.Event()
        self.sessions=[None]*workers;self.remaining=workers;self.lock=threading.Lock()
        for lane in range(workers):self.submit(lane)
    def submit(self,lane):
        try:self.pool.submit(self.advance,lane)
        except RuntimeError:self.complete(lane)
    def advance(self,lane):
        try:
            if not self.cancel.is_set():
                if self.sessions[lane] is None:self.sessions[lane]=new_session()
                if self.step(self.sessions[lane]):
                    self.submit(lane);return
        except Exception:logging.exception('Source producer failed')
        self.complete(lane)
    def complete(self,lane):
        try:
            if self.sessions[lane]:self.sessions[lane].close()
        finally:
            with self.lock:
                self.remaining-=1;last=self.remaining==0
            if last:
                try:self.finish()
                finally:self.finished.set()
    def is_alive(self):return not self.finished.is_set()
    def join(self,timeout=None):self.finished.wait(timeout)

class ChapterPipeline:
    def __init__(self,engine=None,engine_factory=None,source_pool=None):self.engine=engine;self.engine_factory=engine_factory;self.source_pool=source_pool
    def clear_engine(self):
        if self.engine and hasattr(self.engine,"close"):self.engine.close()
        self.engine=None
    def process_with_recovery(self,language,source,target,cancel,post,**options):
        from process_engine import WorkerCrashed
        for attempt in range(2):
            check_cancel(cancel)
            try:return self.engine.process(source,target,cancel,**options)
            except WorkerCrashed:
                if attempt or not self.engine_factory:raise
                check_cancel(cancel);self.clear_engine()
                post(('status','OCR dừng bất ngờ; khởi động lại một lần và thử tiếp trang hiện tại.'))
                self.engine=self.engine_factory(language)
    def run(self,url,files,language,cancel,post,pause=None,priority=None,backend=None,snapshot=None,translation_config=None,resume_folder=None):
        for state in self.steps(url,files,language,cancel,post,pause,priority,backend,snapshot,translation_config,resume_folder):
            if state in ('waiting','waiting_source'):cancel.wait(.025)
    def steps(self,url,files,language,cancel,post,pause=None,priority=None,backend=None,snapshot=None,translation_config=None,resume_folder=None):
        """Download originals to disk while ready pages translate in order.

        The controller primes this iterator in its metadata pool. Subsequent
        advances belong exclusively to its single translation worker.
        """
        from measurement import tick,span,environment
        chapter_tick=tick();trace=[];measurement=environment(backend=backend,language=language)
        producer_stop=threading.Event();combined=CombinedCancel(cancel,producer_stop);producer=None
        times={"download_seconds":0.,"engine_seconds":0.,"processing_seconds":0.}
        def checkpoint():
            check_cancel(cancel)
        try:
            checkpoint()
            preserved=set()
            if resume_folder:
                from chapter_resume import saved_output
                folder=Path(resume_folder).resolve()
                if folder.parent!=storage_path().resolve():raise ValueError("Thư mục chương không hợp lệ.")
                post(('status','Kiểm tra các trang đã lưu để dịch tiếp; giữ bản dịch và sửa tay.'))
                with folder_lock(folder):
                    manifest=load_manifest(folder)
                    meta=manifest;pages=manifest['pages']
                    if not pages:raise ValueError('Chương chưa có danh sách ảnh để tiếp tục.')
                    language=manifest.get('language','en') if language=='auto' else language
                    from language_detection import SUPPORTED
                    if language not in SUPPORTED:raise ValueError('Ngôn ngữ không hợp lệ.')
                    bound_config=manifest.get('translation_config') or {}
                    for index,page in enumerate(pages):
                        checkpoint()
                        if index and index%100==0:post(('status',f'Kiểm tra dữ liệu đã lưu {index}/{len(pages)}…'))
                        page.setdefault('id',page_id(page.get('url') or str(folder/page.get('source',str(index)))))
                        cached=saved_output(folder,page)
                        if cached:
                            preserved.add(index)
                            if cached=='translated':page['state']='done'
                        else:
                            page['index']=index
                            page['state']='source' if page.get('source') else 'pending'
                            page.pop('error',None)
                    manifest.update(session=uuid.uuid4().hex,translator_requested=backend or 'cpu',language=language)
                    atomic_json(folder/'chapter.json',manifest)
            else:
                if snapshot:
                    key='translation-copy:'+snapshot['nonce']
                    meta={k:snapshot.get(k) for k in ('title','url','next','previous','navigation_revision')}
                    meta.update(images=files,copied_from=snapshot['copied_from'])
                elif files:
                    files=sorted(files,key=natural_key)
                    key="local:"+"|".join(str(Path(f).resolve()) for f in files)
                    meta={"title":Path(files[0]).parent.name+" · Ảnh trên máy","url":None,"images":files,"next":None,"previous":None}
                else:key=url;meta=fetch_chapter(url,cancel,lambda text:post(("status",text)))
                checkpoint();language=meta.get("language","en") if language=="auto" else language
                images=[];seen=set()
                for item in meta["images"]:
                    identity=page_id(item)
                    if snapshot or identity not in seen:images.append(item);seen.add(identity)
                meta["images"]=images
                if len(images)>5000:raise ValueError("Chương vượt 5.000 ảnh. Hãy chọn một chương nhỏ hơn hoặc mở một nhóm ảnh trên máy.")
                from language_detection import SUPPORTED
                if language not in SUPPORTED:language="en"
                meta["language"]=language
                if language!="en":key+="|language:"+language
                if backend in ('auto','gpu'):
                    from gpu_runtime import MODEL_ID
                    key+='|translator:'+MODEL_ID
                folder=storage_path()/hashlib.sha256(key.encode()).hexdigest()[:20];folder.mkdir(parents=True,exist_ok=True)
                previous={}
                if (folder/"chapter.json").exists():
                    try:previous=load_manifest(folder)
                    except (OSError,ValueError,TypeError):recover_file(folder/"chapter.json","Manifest hỏng; xây lại từ nguồn.")
                old_by_id={(p.get('id') if snapshot else page_id(p.get("url",""))):p for p in previous.get("pages",[]) if p.get("url")}
                pages=[]
                for index,item in enumerate(meta["images"]):
                    identity=page_id(snapshot['copied_from']+':'+str(index)+':'+item) if snapshot else page_id(item)
                    page=copy.deepcopy(old_by_id.get(identity,{"url":item}))
                    page.update(id=identity,url=item,index=index);page.pop("error",None)
                    if snapshot and index<len(snapshot.get('use_original',[])):page['use_original']=snapshot['use_original'][index]
                    if not page.get("source"):
                        prefix=f"page_{index+1:03}";old=previous.get("pages",[])
                        if index<len(old) and old[index].get("url")==item and (folder/(prefix+"_goc.jpg")).exists():
                            page.update(source=prefix+"_goc.jpg",translated=prefix+"_vi.jpg",details=prefix+".json")
                    page["state"]="pending"
                    if page.get("source"):
                        try:
                            with Image.open(folder/page["source"]) as opened:page.update(width=opened.width,height=opened.height,state="source")
                        except (OSError,ValueError):pass
                    pages.append(page)
                if not pages:raise ValueError("Không tìm thấy ảnh truyện trong link này.")
                from story_terms import capture
                story_id,default_config=capture(meta.get('url'),files,story_id=(snapshot or {}).get('story_id') or previous.get('story_id'))
                bound_config=translation_config or previous.get('translation_config') or default_config
                manifest={**meta,"version":VERSION,"pages":pages,"session":uuid.uuid4().hex,"translator_requested":backend or 'cpu',
                          'story_id':story_id,'translation_config':copy.deepcopy(bound_config)}
            session_id=manifest["session"]
            def commit(page,publish_context=True):
                check_cancel(combined)
                try:return commit_page(folder,page,session_id,publish_context=publish_context)
                except Superseded:raise Cancelled()
            if not resume_folder:
                with folder_lock(folder):atomic_json(folder/"chapter.json",manifest)
            post(("chapter",copy.deepcopy(manifest),folder))
            # Items contain paths/metadata, never decoded images. The bounded
            # chapter length caps this queue while downloading all originals.
            prepared=queue.Queue();download_finished=threading.Event()
            download_failed=threading.Event();download_cancel=CombinedCancel(combined,download_failed)
            def offer(value):
                while not combined.is_set():
                    try:prepared.put(value,timeout=.05);return True
                    except queue.Full:pass
                return False
            def prepare_source(session,index):
                check_cancel(download_cancel)
                page=copy.deepcopy(pages[index]);source=folder/page["source"] if page.get("source") else None;valid=False
                if source and source.exists():
                    try:
                        width,height=validate_image(source)
                        valid=bool(resume_folder) or not files or page.get("local_signature")==[Path(page["url"]).stat().st_mtime_ns,Path(page["url"]).stat().st_size]
                        if page.get("source_hash") and digest_file(source)!=page["source_hash"]:
                            recover_file(source,"Nội dung ảnh gốc không còn khớp revision; tải lại.");valid=False
                    except (OSError,ValueError):recover_file(source,"Ảnh gốc hỏng; tải lại.")
                if not valid:
                    if resume_folder and page.get("manual"):raise ValueError("Ảnh gốc của trang sửa tay bị thiếu/hỏng; giữ bản sửa, cần kiểm tra riêng trang này.")
                    stage=folder/("incoming_"+session_id+"_"+page["id"]+".png")
                    if files:
                        with Image.open(page["url"]) as opened:
                            if opened.width*opened.height>65_000_000:raise ValueError("Ảnh quá lớn.")
                            image=ImageOps.exif_transpose(opened).convert("RGB");atomic_image(image,stage);image.close()
                        stat=Path(page["url"]).stat();page["local_signature"]=[stat.st_mtime_ns,stat.st_size]
                    else:
                        for attempt in range(3):
                            try:download_image(session,page["url"],meta["url"],stage,download_cancel);break
                            except (Cancelled,AccessError):raise
                            except Exception:
                                if attempt==2:raise
                                if download_cancel.wait(.25*(attempt+1)):raise Cancelled()
                    check_cancel(download_cancel)
                    width,height=validate_image(stage);digest=digest_file(stage)
                    check_cancel(download_cancel)
                    source=folder/("p_"+page["id"]+"_"+digest[:12]+"_goc.png");stage.replace(source)
                    if page.get("source")!=source.name:
                        for field in ("translated","details","revision","manual"):page.pop(field,None)
                    page.update(source=source.name,source_hash=digest)
                elif not page.get("source_hash"):page["source_hash"]=digest_file(source)
                prefix=source.name.removesuffix("_goc.jpg").removesuffix("_goc.png")
                target=folder/page.get("translated",prefix+"_vi.png");details=folder/page.get("details",prefix+".json")
                groups=None
                if details.exists():
                    try:groups=load_groups(details)
                    except (OSError,ValueError):recover_file(details,"Lời thoại hỏng; nhận diện lại.")
                translated_valid=False;needs_translation=False
                if target.exists():
                    try:
                        translated_valid=validate_image(target)==(width,height)
                        if page.get("translation_hash") and digest_file(target)!=page["translation_hash"]:
                            recover_file(target,"Nội dung ảnh Việt không khớp revision; dựng lại.");translated_valid=False
                    except (OSError,ValueError):recover_file(target,"Ảnh Việt hỏng; dựng lại.")
                if not resume_folder and backend in ('auto','gpu') and page.get('translation_engine',{}).get('fallback_reason') and not page.get('manual'):
                    # A valid CPU rescue stays on disk until a new render commits,
                    # but a subsequent GPU request can actually retry the model.
                    groups=None;translated_valid=False
                if not resume_folder and groups is not None and not page.get('manual') and not any(g.get('manual') for g in groups):
                    from ocr_orientation import ENGLISH_REVISION,korean_ocr_outdated
                    from core import RENDER_REVISION
                    stats=page.get('translation_engine',{})
                    from language_detection import LANGUAGE_REVISION
                    if 'ocr_seconds' in stats and stats.get('language_revision')!=LANGUAGE_REVISION:
                        groups=None;translated_valid=False
                    elif korean_ocr_outdated(stats,language):
                        groups=None;translated_valid=False
                    elif 'ocr_seconds' in stats and (language=='en' or stats.get('english_revision')) and stats.get('english_revision')!=ENGLISH_REVISION:
                        # Only an explicit processing job upgrades old English
                        # OCR. Keep manual edits and old render files intact.
                        groups=None;translated_valid=False
                    elif stats.get('translation_config_revision')!=(bound_config or {}).get('revision',''):
                        # Vocabulary/context changed, the verified source did not.
                        # Keep OCR and redo only translation/cleanup/layout.
                        needs_translation=True;translated_valid=False
                    elif 'ocr_seconds' in stats and stats.get('render_revision')!=RENDER_REVISION:
                        translated_valid=False
                page.update(width=width,height=height,state="done" if groups is not None and translated_valid else "source")
                if groups is not None:page["details"]=details.name
                if translated_valid and groups is not None:page["translated"]=target.name
                elif not translated_valid:page.pop("translated",None)
                current=commit(page,publish_context=False);page=copy.deepcopy(current["pages"][index])
                check_cancel(download_cancel);post(("source",index,copy.deepcopy(page)))
                times.setdefault('first_original_seconds',time.perf_counter()-chapter_tick[0])
                # Queue disk references, not all cached dialogue arrays/traces.
                return {'id':page['id'],'index':index,'needs_translation':needs_translation},source,target,details,(True if groups is not None else None),translated_valid
            work=[i for i in range(len(pages)) if i not in preserved]
            post(("progress",len(preserved)/len(pages)*100))
            post(("status",f"Giữ {len(preserved)} trang đã lưu; tiếp tục {len(work)} trang còn lại.")) if resume_folder else None
            order=list(work);download_lock=threading.Lock();download_count=len(preserved);download_errors=0;fatal_download=[]
            def next_download(session):
                nonlocal download_count,download_errors
                with download_lock:
                    if not order or download_cancel.is_set():return False
                    desired=priority() if priority else None
                    # After the selected page, fetch the pages immediately ahead
                    # instead of jumping back to the beginning of a long gallery.
                    chosen=next((i for i,p in enumerate(order) if isinstance(desired,int) and p>=desired),0)
                    index=order.pop(chosen)
                try:
                    stage_tick=tick();started=time.perf_counter();value=prepare_source(session,index)
                    with download_lock:
                        times['download_seconds']+=time.perf_counter()-started
                        trace.append(span('download_validate',stage_tick,page=index))
                    value[0]['prepared_at']=time.perf_counter()
                    if not offer((index,value,None)):return False
                    with download_lock:
                        download_count+=1;post(('download_progress',download_count,len(pages)))
                except Exception as exc:
                    if isinstance(exc,(Cancelled,AccessError)):
                        with download_lock:
                            if not fatal_download and not combined.is_set():fatal_download.append(exc)
                            order.clear();download_failed.set()
                        return False
                    if not offer((index,None,exc)):return False
                    with download_lock:download_errors+=1
                    post(('download_error',index))
                with download_lock:return bool(order) and not download_cancel.is_set()
            def finish_download():
                times['all_originals_seconds']=time.perf_counter()-chapter_tick[0]
                download_finished.set();post(('download_complete',))
            def download_ahead():
                try:
                    with new_session() as session:
                        while next_download(session):pass
                except Exception as exc:offer((-1,None,exc))
                finally:finish_download()
            if self.source_pool:producer=SourceProducer(self.source_pool,next_download,finish_download,combined)
            else:
                producer=threading.Thread(target=download_ahead,name='TruyenDich-download',daemon=True);producer.start()
            errors=0
            yield 'loading'
            ready_by_index={};producer_errors=[];repair_queue=[]
            remaining=set(work);next_sequential=0
            def drain_prepared():
                while True:
                    try:index,value,error=prepared.get_nowait()
                    except queue.Empty:break
                    if index<0:producer_errors.append(error)
                    else:ready_by_index[index]=(value,error)
            def peek_next_source():
                # OCR prefetch may use only originals that are already complete.
                drain_prepared()
                if not ready_by_index:return None
                ahead,ahead_error=ready_by_index[min(ready_by_index)]
                if ahead_error or not ahead or ahead[4] is not None:return None
                return ahead[1]
            for completed in range(len(preserved),len(pages)):
                checkpoint()
                while pause and pause.is_set():
                    checkpoint();yield 'waiting'
                while True:
                    checkpoint();drain_prepared()
                    if fatal_download:raise fatal_download[0]
                    if producer_errors:raise producer_errors[0]
                    desired=priority() if priority else None
                    if desired not in remaining:desired=None
                    if desired is None:
                        while next_sequential not in remaining:next_sequential+=1
                        desired=next_sequential
                    if desired in ready_by_index:
                        index=desired;value,error=ready_by_index.pop(index)
                        remaining.remove(index)
                        break
                    if download_finished.is_set():
                        raise RuntimeError("Thiếu ảnh đã tải trong hàng xử lý; có thể tiếp tục từ phần đã lưu.")
                    # Give the model lane to another chapter until this image
                    # finishes downloading; do not hold decoded image buffers.
                    yield 'waiting_source'
                page=copy.deepcopy(pages[index])
                newly_processed=False
                try:
                    if error:raise error
                    ready,source,target,details,groups,translated_valid=value
                    page=copy.deepcopy(load_manifest(folder)['pages'][index])
                    if groups is True:groups=load_groups(details)
                    if resume_folder and page.get('use_original'):
                        current=commit(page);pages[index]=current['pages'][index]
                        post(('page',index,copy.deepcopy(pages[index])));post(('progress',(completed+1)/len(pages)*100))
                        yield 'page';continue
                    if ready.get('prepared_at'):trace.append({'stage':'prepared_queue_wait','pid':__import__('os').getpid(),'page':index,'start':ready['prepared_at'],'end':time.perf_counter()})
                    if groups is None or ready.get('needs_translation'):
                        newly_processed=True
                        # Each new render/details pair is immutable until its
                        # manifest commit, protecting the previous usable pair.
                        token=uuid.uuid4().hex[:16];target=folder/("render_"+page["id"]+"_"+token+"_vi.png");details=folder/("render_"+page["id"]+"_"+token+".json")
                        if self.engine is None or self.engine.language!=language or not getattr(self.engine,"healthy",True):
                            post(("status","Đang chuẩn bị bộ dịch trên máy…"));started=time.perf_counter();self.clear_engine();self.engine=(self.engine_factory or OfflineEngine)(language)
                            times["engine_seconds"]+=time.perf_counter()-started
                        checkpoint();post(("status",f"Đang dịch ảnh {index+1}/{len(pages)}"))
                        started=time.perf_counter()
                        options={}
                        if ready.get('needs_translation') and getattr(self.engine,'supports_retranslation',False):options=dict(next_source=peek_next_source(),reuse_ocr=groups)
                        elif getattr(self.engine,'supports_analysis_cache',False):options=dict(next_source=peek_next_source(),force_ocr=bool(snapshot))
                        elif getattr(self.engine,'supports_prefetch',False):options=dict(next_source=peek_next_source())
                        groups=self.process_with_recovery(language,source,target,cancel,post,**options)
                        times["processing_seconds"]+=time.perf_counter()-started
                        page['translation_engine']=copy.deepcopy(getattr(self.engine,'stats',{}))
                        page['translation_engine']['translation_config_revision']=(bound_config or {}).get('revision','')
                        if page['translation_engine'].get('fallback_reason'):post(('status','GPU gặp lỗi; ảnh này dùng CPU: '+page['translation_engine']['fallback_reason']))
                        atomic_json(details,groups)
                    elif not translated_valid:
                        from core import render_translation, RENDER_REVISION
                        token=uuid.uuid4().hex[:16];target=folder/("render_"+page["id"]+"_"+token+"_vi.png");details=folder/("render_"+page["id"]+"_"+token+".json")
                        with Image.open(source) as opened:rendered=render_translation(opened.convert("RGB"),groups)
                        checkpoint();atomic_image(rendered,target);rendered.close()
                        atomic_json(details,groups)
                        page.setdefault('translation_engine',{})['render_revision']=RENDER_REVISION
                    checkpoint()
                    page.update(state="done",translated=target.name,translation_hash=digest_file(target),details=details.name,dialogues=len(groups),revision=digest_file(details),warning="Không nhận diện được lời thoại; kiểm tra ảnh gốc/ngôn ngữ." if not groups else "")
                    engine_stats=page.get('translation_engine',{})
                    from ocr_audit import summary
                    page['completion']=summary(groups,engine_stats)
                    page['processed']=True;page['translation_complete']=page['completion']['complete']
                    if page['completion']['blocked'] and not engine_stats.get('ocr_blocked_groups'):
                        page['warning']=(f"{page['completion']['blocked']} ô chưa có bản dịch dùng được; bấm Đọc lại phần còn thiếu hoặc Sửa. "+page['warning']).strip()
                    page.pop('language_note',None)
                    if engine_stats.get('ocr_blocked_groups'):
                        page['warning']=(f"{engine_stats['ocr_blocked_groups']} ô OCR chưa đọc chắc; giữ chữ gốc. Mở Sửa thoại để kiểm tra. "+page['warning']).strip()
                    if engine_stats.get('unread_text_regions'):
                        page['warning']=(f"Còn {engine_stats['unread_text_regions']} vùng chữ chưa đọc; bấm Dịch lại trang hoặc Sửa để chọn vùng. "+page['warning']).strip()
                    if engine_stats.get('language_corrected_from'):
                        from language_detection import LANGUAGE_NAMES
                        detected=engine_stats.get('source_language','en')
                        page['language_note']='Chữ trong ảnh: '+LANGUAGE_NAMES.get(detected,detected)+'.'
                    if (engine_stats.get('language_evidence') or {}).get('unsupported'):
                        page['warning']=('Ngôn ngữ trong ảnh chưa được hỗ trợ; giữ chữ gốc. '+page['warning']).strip()
                    if engine_stats.get('fallback_reason'):page['warning']=('CPU dự phòng: '+engine_stats['fallback_reason']+' '+page['warning']).strip()
                    elif engine_stats.get('cpu_fallback_groups'):page['warning']=(f"{engine_stats['cpu_fallback_groups']} ô dùng CPU dự phòng: "+str(engine_stats.get('partial_fallback_reason',''))+' '+page['warning']).strip()
                except Cancelled:raise
                except Exception as exc:
                    errors+=1;logging.exception("Page processing failed: %s",page["id"]);page.update(state="error",error=str(exc))
                    current=commit(page);post(("page",index,copy.deepcopy(current["pages"][index])))
                    if isinstance(exc,AccessError):raise
                    post(("progress",(completed+1)/len(pages)*100));yield 'page';continue
                current=commit(page);pages[index]=current["pages"][index]
                queued_repair=(page.get('automatic_repair') or {}).get('state') in ('queued','started')
                if (newly_processed or queued_repair) and not page.get('manual') and not page.get('use_original') and (page['completion']['blocked'] or page['completion']['unread']):
                    from page_refresh import automatic_repair_key
                    stamp=automatic_repair_key(page)
                    marker=page.get('automatic_repair') or {}
                    supported=getattr(self.engine,'supports_region_resume',False) or queued_repair
                    if supported and (marker.get('key')!=stamp or marker.get('state') in ('queued','started')):
                        page['automatic_repair']={'key':stamp,'state':'queued'}
                        current=commit(page,publish_context=False);pages[index]=current['pages'][index]
                        repair_queue.append(index)
                if 'first_page_seconds' not in times:times['first_page_seconds']=time.perf_counter()-chapter_tick[0]
                post(("page",index,copy.deepcopy(pages[index])));post(("progress",(completed+1)/len(pages)*100))
                yield 'page'
            while not download_finished.is_set():
                checkpoint();yield 'waiting_source'
            if fatal_download:raise fatal_download[0]
            if producer_errors:raise producer_errors[0]
            # Every source is now durable. The page commits above already
            # published translated context; refresh the derived index once.
            from context_store import safe_publish
            safe_publish(folder,load_manifest(folder))
            post(('status',f'Đã tải {download_count}/{len(pages)} ảnh gốc; đang dịch trong nền.' if download_errors else 'Ảnh gốc đã tải xong; đang dịch trong nền.'))
            # Continue only freshly processed, incomplete pages. Cached books
            # are never swept automatically when opened. One bounded repair
            # gets its own scheduler turn and reuses verified raw-line cache.
            while repair_queue:
                checkpoint()
                while pause and pause.is_set():checkpoint();yield 'waiting'
                desired=priority() if priority else None
                index=repair_queue.pop(repair_queue.index(desired) if desired in repair_queue else 0)
                from page_refresh import snapshot as repair_snapshot,publish as repair_publish,automatic_repair_key
                try:
                    before=repair_snapshot(folder,index,allow_manual=True)
                    page=before['page'];stamp=automatic_repair_key(page)
                    if page.get('manual') or page.get('use_original') or any(g.get('manual') for g in before['groups']):continue
                    with folder_lock(folder):
                        manifest=load_manifest(folder);latest=manifest['pages'][index]
                        if manifest.get('session')!=session_id:raise Cancelled()
                        if latest.get('revision')!=page.get('revision') or latest.get('manual') or latest.get('use_original'):continue
                        marker=latest.get('automatic_repair') or {}
                        if marker.get('key')==stamp and marker.get('state')!='queued':continue
                        latest['automatic_repair']={'key':stamp,'state':'started'}
                        atomic_json(folder/'chapter.json',manifest)
                    before=repair_snapshot(folder,index,allow_manual=True)
                    if self.engine is None or self.engine.language!=language or not getattr(self.engine,'healthy',True):
                        self.clear_engine();self.engine=(self.engine_factory or OfflineEngine)(language)
                    if not getattr(self.engine,'supports_region_resume',False):continue
                    post(('status',f'Đọc lại phần còn thiếu ở ảnh {index+1} trong nền; vẫn có thể chuyển chương hoặc dừng.'))
                    target=folder/('repair_'+page['id']+'_'+uuid.uuid4().hex[:16]+'_vi.png')
                    started=time.perf_counter()
                    repaired=self.engine.process(folder/before['page']['source'],target,cancel,
                        preserve_groups=before['groups'],resume_ocr=True)
                    times['automatic_repair_seconds']=times.get('automatic_repair_seconds',0.)+time.perf_counter()-started
                    repair_stats=copy.deepcopy(self.engine.stats)
                    repair_stats['translation_config_revision']=(bound_config or {}).get('revision','')
                    updated=repair_publish(folder,before,repaired,target,repair_stats,cancel)
                    with folder_lock(folder):
                        manifest=load_manifest(folder);latest=manifest['pages'][index]
                        if latest.get('revision')==updated.get('revision'):
                            latest['automatic_repair']={'key':stamp,'state':'complete' if updated['completion']['complete'] else 'needs_review'}
                            atomic_json(folder/'chapter.json',manifest);updated=copy.deepcopy(latest)
                    pages[index]=updated;post(('page',index,updated))
                except Cancelled:raise
                except Exception as exc:
                    logging.exception('Automatic missing-region continuation failed')
                    post(('status',f'Ảnh {index+1} vẫn cần xem lại: {exc}. Bản đã lưu được giữ nguyên.'))
                yield 'page'
            with folder_lock(folder):
                check_cancel(combined);manifest=load_manifest(folder)
                if manifest.get("session")!=session_id:raise Cancelled()
                times['chapter_wall_seconds']=time.perf_counter()-chapter_tick[0]
                trace.append(span('chapter_wall',chapter_tick));manifest['measurement']=measurement;manifest['trace']=trace
                manifest["timings"]=times;atomic_json(folder/"chapter.json",manifest)
            done=sum(p.get("state")=="done" for p in manifest["pages"])
            pending=sum(bool(p.get('completion',{}).get('pending')) for p in manifest['pages'])
            post(("done",f"Đã xử lý {done}/{len(pages)} ảnh."+(f" {pending} ảnh còn chữ cần đọc lại." if pending else "")+(f" {errors} ảnh lỗi; bấm Thử lại." if errors else " Đã lưu để đọc lại.")))
        except Cancelled:post(("done","Đã dừng; phần hợp lệ vẫn được lưu. Có thể tiếp tục."))
        except Exception as exc:logging.exception("Chapter processing failed");post(("error",str(exc)))
        finally:
            producer_stop.set()
            if self.engine is not None and hasattr(self.engine,"cancel_prefetch"):
                try:self.engine.cancel_prefetch()
                except Exception:logging.exception("Prefetch cancel failed")
            if producer:producer.join(timeout=.3)
