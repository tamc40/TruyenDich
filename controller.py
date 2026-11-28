"""Job queue, immutable editing, bookmarks and background exports."""
from collections import deque, OrderedDict
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import threading
import time
import uuid
import zipfile
from core import storage_path, Cancelled, load_style
from pipeline import ChapterPipeline
from data import atomic_json, edit_context, save_edit, load_manifest, chapter_file, page_id, folder_lock, canonical_url, natural_key

class Controller:
    def __init__(self):
        self.root=storage_path();self.root.mkdir(parents=True,exist_ok=True)
        self.lock=threading.RLock();self.changed=threading.Condition(self.lock);self.events=deque(maxlen=1000);self.sequence=0
        self.jobs=[];self.active=None;self.reading=None;self.chapters={};self.contexts={};self.chapter_task=None;self.navigation_locks={}
        from process_engine import ProcessEngine
        from gpu_runtime import GPUManager, MODES
        self.source_pool=ThreadPoolExecutor(max_workers=2,thread_name_prefix='TruyenDich-originals')
        self.closed=threading.Event();self.pipeline=ChapterPipeline(engine_factory=self._engine,source_pool=self.source_pool);self.images=OrderedDict()
        self.backend=os.environ.get('TRUYENDICH_BACKEND','auto')
        try:
            if 'TRUYENDICH_BACKEND' not in os.environ:self.backend=json.loads((self.root.parent/'translation-settings.json').read_text(encoding='utf-8')).get('backend',self.backend)
        except (OSError,ValueError,TypeError):pass
        if self.backend not in MODES:self.backend='auto'
        self.gpu=GPUManager(self.root.parent,self._gpu_status)
        self.engine_mode=None
        self.engine_job=None;self.requested_job=None
        self.download_pool=ThreadPoolExecutor(max_workers=2,thread_name_prefix='TruyenDich-metadata')
        self.performance=load_style()['performance'];self.reader_until=0.
        self.io=ThreadPoolExecutor(max_workers=1,thread_name_prefix="TruyenDich-save")
        self.quick=None;self.quick_key=None;self.quick_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix="TruyenDich-quick")
        self._history_cache={};self._history_lock=threading.RLock()
        from library_index import LibraryIndex
        self._library_index=LibraryIndex(self.root.parent/'library-index.sqlite')
        self.inventory_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='TruyenDich-inventory');self.inventory_future=None
        self.export_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='TruyenDich-export');self.exports={}
        self.worker=threading.Thread(target=self._work,name="TruyenDich-jobs",daemon=True);self.worker.start()
    def _gpu_status(self,text):
        self.event('status',job_id=self.active['id'] if self.active else None,message=text)
    def translation_settings(self):return {'backend':self.backend,**self.gpu.status()}
    def set_backend(self,backend):
        from gpu_runtime import MODES
        if backend not in MODES:raise ValueError('Bộ dịch không hợp lệ.')
        with self.lock:
            self.backend=backend;self.io.submit(atomic_json,self.root.parent/'translation-settings.json',{'backend':backend})
        return self.translation_settings()
    def _engine(self,language,mode=None,cancel=None):
        from process_engine import ProcessEngine
        from gpu_runtime import GPUError
        mode=mode or (self.active['backend'] if self.active else self.backend)
        configuration=None;reason=None
        if mode!='cpu':
            try:configuration=self.gpu.ensure_started(cancel or (self.active['cancel'] if self.active else self.closed))
            except GPUError as exc:
                reason=str(exc);self._gpu_status('GPU chưa sẵn sàng; dùng CPU dự phòng: '+reason)
            except Cancelled:raise
            except Exception as exc:
                logging.exception('GPU startup failed');reason='Không khởi động được bộ chạy GPU.';self._gpu_status(reason+' Dùng CPU dự phòng.')
        else:self.gpu.stop()
        engine=ProcessEngine(language,gpu_configuration=configuration,performance=self.performance)
        if self.gpu.process:
            from runtime_policy import set_process_priority
            set_process_priority(self.gpu.process.pid,self.performance=='smooth')
        engine.reader_activity(self.reader_until)
        if reason:engine.stats['startup_fallback_reason']=reason
        return engine
    def reader_activity(self):
        self.reader_until=time.monotonic()+.35
        engine=self.pipeline.engine
        if engine and hasattr(engine,'reader_activity'):engine.reader_activity(self.reader_until)
        refresh=getattr(self,'refresh_engine',None)
        if refresh and hasattr(refresh,'reader_activity'):refresh.reader_activity(self.reader_until)
        return True
    def event(self,kind,**data):
        with self.lock:
            self.sequence+=1;self.events.append({"seq":self.sequence,"type":kind,**data})
            self.changed.notify_all()
    def poll(self,after=0,wait=0):
        with self.lock:
            # Long-poll: the reader asks less often yet sees events immediately.
            wait=min(max(float(wait or 0),0),1.5)
            if wait and self.sequence<=int(after):self.changed.wait(wait)
            result={"events":[copy.deepcopy(e) for e in self.events if e["seq"]>int(after)],"seq":self.sequence,"jobs":self.job_state(),"translation":self.translation_settings(),'exports':self.export_state()}
            if self.events and int(after)<self.events[0]["seq"]-1 and self.reading:
                result["resync"]={"chapter":self.public_chapter(load_manifest(self.chapters[self.reading]),self.reading)}
            return result
    def _context(self,token):
        context=self.contexts.get(token)
        if context is None:raise ValueError("Phiên sửa đã hết hạn; hãy mở lại bảng sửa.")
        return context
    def job_state(self):
        return [{k:v for k,v in j.items() if k in ("id","url","language","backend","status","progress","message","chapter","files","phase","downloaded","total")} for j in self.jobs]
    def enqueue(self,url=None,files=None,language="auto",show=True,backend=None,snapshot=None,translation_config=None,resume_identity=None):
        from gpu_runtime import MODES
        backend=backend or self.backend
        if backend not in MODES:raise ValueError('Bộ dịch không hợp lệ.')
        from language_detection import SUPPORTED
        if language not in ('auto',*SUPPORTED):raise ValueError("Ngôn ngữ không hợp lệ.")
        if not resume_identity and not files and (not isinstance(url,str) or not url.startswith(("http://","https://"))):raise ValueError("Hãy nhập link http/https của chương.")
        if files:
            files=[str(Path(f).resolve()) for f in files]
            if not snapshot and not resume_identity:files=sorted(set(files),key=natural_key)
        elif url:url=canonical_url(url.strip())
        from story_terms import capture
        story_id,captured=capture(url,files,story_id=(snapshot or {}).get('story_id'))
        configuration=copy.deepcopy(translation_config or captured)
        with self.lock:
            for j in self.jobs:
                if j["status"] in ("waiting","running","paused","stopping") and j["url"]==url and j["files"]==files and j["language"]==language and j['backend']==backend and bool(j.get('snapshot'))==bool(snapshot) and j.get('resume_identity')==resume_identity:
                    # A background (pre-translation) job the reader now opens becomes the shown chapter.
                    if show:
                        for other in self.jobs:other['show']=False
                        self.requested_job=j['id']
                        j["show"]=True;j["background"]=False
                        identity=j.get("chapter")
                        if identity and identity in self.chapters:
                            self.reading=identity;self.event("chapter",chapter=self.public_chapter(load_manifest(self.chapters[identity]),identity),anchor=self.bookmark(identity))
                    return j["id"]
            j={"id":uuid.uuid4().hex,"url":url,"files":files,"language":language,"backend":backend,"status":"waiting","progress":0,"message":"Đang chờ", "show":show,"cancel":threading.Event(),"pause":threading.Event(),"priority":None}
            j.update(story_id=story_id,translation_config=configuration)
            j['queued_at']=time.monotonic()
            if snapshot:j['snapshot']=copy.deepcopy(snapshot)
            if resume_identity:j.update(resume_identity=resume_identity,chapter=resume_identity)
            self.jobs.append(j)
            if show:
                for other in self.jobs:
                    if other is not j:other['show']=False
                self.requested_job=j['id']
            # Bound completed history, preserving active/waiting jobs.
            if len(self.jobs)>100:self.jobs=[x for x in self.jobs if x["status"] in ("waiting","running","paused","stopping")]+[x for x in self.jobs if x["status"] not in ("waiting","running","paused","stopping")][-50:]
            self._launch_downloads()
            return j["id"]
    def resume_chapter(self,identity,show=False,backend=None,language='auto'):
        """Use the exact saved book, including local imports, after app restart."""
        with self.lock:
            folder=self._chapter_folder(identity,allow_active=True)
            manifest=load_manifest(folder)
            for job in reversed(self.jobs):
                if job.get('chapter')!=identity:continue
                if job.get('iterator') and job['cancel'].is_set() or job['status']=='stopping':
                    raise ValueError('Tác vụ đang dừng và lưu trang hiện tại; hãy bấm Dịch tiếp sau vài giây.')
                if job['status'] in ('waiting','running','paused'):
                    if job['status']=='paused':self.control(job['id'],'resume')
                    if show:self.open(identity)
                    return job['id']
            files=None
            if not manifest.get('url'):
                files=[p.get('url') if isinstance(p.get('url'),str) else str(chapter_file(folder,p['source'])) for p in manifest['pages']]
            return self.enqueue(url=manifest.get('url'),files=files,language=language,show=show,
                backend=backend,translation_config=manifest.get('translation_config'),resume_identity=identity)
    def start_or_resume(self,url,language='auto',show=True):
        url=canonical_url(url.strip())
        with self.lock:
            # An active metadata request may not yet have a chapter id.
            for job in reversed(self.jobs):
                if job['url']==url and job['status'] in ('waiting','running','paused','stopping'):
                    if job.get('chapter'):return self.resume_chapter(job['chapter'],show,language=language)
                    if job['status']=='paused':self.control(job['id'],'resume')
                    if show:
                        for other in self.jobs:other['show']=False
                        job['show']=True;self.requested_job=job['id']
                    return job['id']
            candidates=[]
            for file in self.root.glob('*/chapter.json'):
                if not re.fullmatch('[a-f0-9]{20}',file.parent.name):continue
                try:
                    saved=load_manifest(file.parent)
                    if saved.get('url') and canonical_url(saved['url'])==url and not saved.get('copied_from'):
                        candidates.append((file.parent.name==self.reading,file.stat().st_mtime_ns,file.parent.name))
                except (OSError,ValueError,TypeError):continue
            if candidates:return self.resume_chapter(max(candidates)[2],show,language=language)
        return self.enqueue(url=url,language=language,show=show)
    def local_import(self,files,language="en"):
        """Images become one chapter; each folder, CBZ/ZIP or PDF becomes its own chapter."""
        import importer
        if not isinstance(files,(list,tuple)) or not files or len(files)>5000:raise ValueError("Chưa chọn tệp nào.")
        chapters=importer.plan([str(f) for f in files],self.root.parent)
        ids=[self.enqueue(files=pages,language=language,show=i==0) for i,pages in enumerate(chapters)]
        return {"jobs":ids,"chapters":len(ids),"pages":sum(len(p) for p in chapters)}
    def chapter_retranslate_copy(self,identity):
        """Re-read original images in manifest order, preserving the saved chapter."""
        folder=self._chapter_folder(identity);manifest=load_manifest(folder);files=[]
        from data import validate_image
        for index,page in enumerate(manifest['pages']):
            if not page.get('source'):raise ValueError(f'Trang {index+1} chưa có ảnh gốc. Hãy tải đủ chương trước.')
            source=chapter_file(folder,page['source'])
            try:validate_image(source)
            except (OSError,ValueError) as exc:raise ValueError(f'Không đọc được ảnh gốc trang {index+1}. Hãy tải lại trang trước.') from exc
            files.append(str(source))
        snapshot={k:manifest.get(k) for k in ('title','url','next','previous','navigation_revision','story_id')}
        snapshot.update(copied_from=identity,nonce=uuid.uuid4().hex,use_original=[bool(p.get('use_original')) for p in manifest['pages']])
        job=self.enqueue(url=manifest.get('url'),files=files,language=manifest.get('language','en'),snapshot=snapshot,translation_config=manifest.get('translation_config'))
        return {'job':job,'pages':len(files),'original_preserved':True}
    def _work(self):
        """Two download lanes, one model lane. Switching occurs between pages."""
        try:
            self._schedule()
        finally:
            for job in self.jobs:
                iterator=job.get('iterator')
                if iterator:
                    try:iterator.close()
                    except Exception:logging.exception('Chapter iterator cleanup failed')
    def _job_post(self,job,event):
        kind=event[0]
        with self.lock:
            if kind=='chapter':
                manifest,folder=event[1:];identity=folder.name;self.chapters[identity]=Path(folder);job['chapter']=identity;job['total']=len(manifest['pages'])
                if job.get('resume_identity') and self.reading==identity:
                    self.event('resumed',chapter=self.public_chapter(manifest,identity))
                elif job['show'] and self.requested_job==job['id']:
                    self.reading=identity;self.event('chapter',chapter=self.public_chapter(manifest,identity),anchor=self.bookmark(identity))
            elif kind in ('source','page'):
                identity=job.get('chapter');self.event('page',chapter_id=identity,index=event[1],page=self.public_page(event[2],identity))
            elif kind=='download_progress':
                job.update(downloaded=event[1],total=event[2],message=f'Tải ảnh gốc {event[1]}/{event[2]} · có thể đọc ngay')
                job['download_epoch']=job.get('download_epoch',0)+1
                if job.get('phase') in ('preparing','downloading','waiting_source'):job['phase']='ready'
            elif kind=='download_error':
                job['download_epoch']=job.get('download_epoch',0)+1
                job['message']=f'Ảnh {event[1]+1} tải lỗi; các trang khác vẫn tiếp tục.'
                if job.get('phase')=='waiting_source':job['phase']='ready'
            elif kind=='download_complete':
                job['download_epoch']=job.get('download_epoch',0)+1
                job['phase']='ready'
            elif kind=='progress':job['progress']=event[1]
            elif kind in ('status','done','error'):
                job['message']=event[1]
                if kind in ('done','error'):
                    job['status']='stopped' if job['cancel'].is_set() else ('error' if kind=='error' else 'done');job['phase']=job['status']
                self.event('status',job_id=job['id'],chapter_id=job.get('chapter'),message=event[1],error=kind=='error')
    def _prepare_job(self,job):
        iterator=self.pipeline.steps(job['url'],job['files'],job['language'],job['cancel'],lambda event:self._job_post(job,event),job['pause'],lambda:job['priority'],backend=job['backend'],snapshot=job.get('snapshot'),translation_config=job.get('translation_config'),resume_folder=self.root/job['resume_identity'] if job.get('resume_identity') else None)
        try:
            next(iterator)
            with self.lock:
                job['iterator']=iterator
                if job.get('phase')=='preparing':job['phase']='downloading'
        except StopIteration:pass
    def _launch_downloads(self):
        # Metadata never waits for a chapter's complete image downloads. The
        # separate source pool bounds image I/O while new chapters can open.
        if self.closed.is_set():return
        count=sum(bool(j.get('prepare_future') and not j['prepare_future'].done()) for j in self.jobs)
        pending=[j for j in self.jobs if j['status']=='waiting' and not j.get('prepare_future')]
        pending.sort(key=lambda j:j['id']!=self.requested_job)
        for job in pending[:max(0,2-count)]:
            job.update(status='running',phase='preparing',message='Đang tìm và tải ảnh gốc…')
            job['prepare_future']=self.download_pool.submit(self._prepare_job,job)
    def _schedule(self):
        while not self.closed.wait(.05):
            with self.lock:
                self._launch_downloads()
                if self.chapter_task:continue
                candidates=[j for j in self.jobs if j.get('iterator') and (j['status'] in ('running','stopping') or j['cancel'].is_set())]
                from stage_scheduler import ordered
                candidates=ordered(candidates,self.reading,self.requested_job)
            for job in candidates:
                if job.get('phase') in ('preparing','downloading','waiting_source') and not job['cancel'].is_set():continue
                with self.lock:
                    # A page-refresh/edit task may have claimed the model lane
                    # after the candidate snapshot was made.
                    if self.chapter_task:break
                    self.active=job
                try:
                    if self.engine_job!=job['id']:
                        # Page context is loaded from each chapter's manifest.
                        # Reuse OCR/model weights for compatible jobs, dropping
                        # only speculative work tied to the previous chapter.
                        failed=getattr(self.pipeline.engine,'stats',{})
                        retry_failed=failed.get('fallback_reason') and (
                            not failed.get('startup_fallback_reason') or not job.get('startup_fallback_seen'))
                        if self.engine_mode!=job['backend'] or retry_failed:self.pipeline.clear_engine()
                        elif self.pipeline.engine and hasattr(self.pipeline.engine,'cancel_prefetch'):self.pipeline.engine.cancel_prefetch()
                        self.engine_job=job['id']
                    if self.engine_mode!=job['backend'] and job['backend']=='cpu':self.gpu.stop()
                    self.engine_mode=job['backend'];job['phase']='translating'
                    download_epoch=job.get('download_epoch',0)
                    state=next(job['iterator'])
                    if getattr(self.pipeline.engine,'stats',{}).get('startup_fallback_reason'):
                        job['startup_fallback_seen']=True
                    if state=='waiting_source':
                        with self.lock:
                            job['phase']='waiting_source' if job.get('download_epoch',0)==download_epoch and not job['cancel'].is_set() else 'ready'
                    if state=='page':
                        job['model_served_at']=time.monotonic();break
                except StopIteration:
                    job.pop('iterator',None);self._prefetch(job)
                except Exception:
                    logging.exception('Unexpected job failure');self._job_post(job,('error','Lỗi xử lý; xem nhật ký.'))
                    job.pop('iterator',None)
                finally:
                    with self.lock:self.active=None
    def _prefetch(self,job):
        """When the chapter being read finishes, queue its next chapter in the background (opt-in)."""
        try:
            if job.get("status")!="done" or not job.get("show") or not job.get("url") or job.get("chapter") not in self.chapters:return
            from core import load_style
            if not load_style()["prefetch"]:return
            following=self.chapter_navigation(job['chapter']).get('next')
            if isinstance(following,str) and following.startswith(("http://","https://")):
                queued=self.enqueue(url=following,language=job["language"],show=False,backend=job["backend"])
                with self.lock:
                    for j in self.jobs:
                        if j["id"]==queued and not j["show"]:j["background"]=True
                self.event("status",message="Đang dịch trước chương sau trong nền; bấm “Chương →” là đọc được ngay.")
        except Cancelled:pass
        except Exception:logging.exception("Next chapter pre-translation failed")
    def control(self,job_id,action,index=None):
        with self.lock:
            job=next((j for j in self.jobs if j["id"]==job_id),None)
            if job is None:raise ValueError("Không tìm thấy tác vụ.")
            if action=="stop":
                job["cancel"].set();job["pause"].clear();job["status"]="stopping" if job.get('prepare_future') else "stopped"
            elif action=="pause":job["pause"].set();job["status"]="paused"
            elif action=="resume":
                job["pause"].clear();job["status"]="running" if job.get('prepare_future') else "waiting"
                if job.get('phase')=='waiting_source':job['phase']='ready'
            elif action=="priority":
                job["priority"]=int(index)
                if job.get('phase')=='waiting_source':job['phase']='ready'
            elif action=="retry":
                if job.get('chapter'):return self.resume_chapter(job['chapter'],backend=job['backend'],language='auto')
                return self.enqueue(job["url"],job["files"],job["language"],False,backend=job['backend'],snapshot=job.get('snapshot'),translation_config=job.get('translation_config'))
            else:raise ValueError("Lệnh không hợp lệ.")
        return True
    def history(self,query="",offset=0):
        if not hasattr(self,'_history_cache'):self._history_cache={};self._history_lock=threading.RLock()
        with self._history_lock:return self._history(query,offset)
    def _history(self,query,offset):
        entries=[]
        from gpu_runtime import cached_asset_status
        current_gpu_ids=cached_asset_status()['current_model_ids']
        seen=set()
        for file in self.root.glob("*/chapter.json"):
            if len(file.parent.name)!=20 or any(c not in '0123456789abcdef' for c in file.parent.name):continue
            try:
                from gpu_runtime import MODEL_ID
                stat=file.stat();sig=(stat.st_mtime_ns,stat.st_size,'index-v2',*current_gpu_ids);seen.add(file.parent.name)
                stored=self._history_cache.get(file.parent.name)
                index=getattr(self,'_library_index',None)
                if stored is None and index:
                    persisted=index.get(file.parent.name,sig)
                    if persisted is not None:stored=self._history_cache[file.parent.name]=(sig,persisted)
                if stored is None or stored[0]!=sig:
                    manifest=load_manifest(file.parent)
                    from gpu_runtime import MODEL_ID
                    value={"id":file.parent.name,"title":manifest["title"],"language":manifest.get("language","en"),"backend":manifest.get('translator_requested','cpu'),"version":manifest.get('version',''),"count":len(manifest["pages"]),"done":sum(p.get("state")=="done" for p in manifest["pages"]),"manual_pages":sum(bool(p.get('manual')) for p in manifest['pages']),"outdated_pages":sum(p.get('translation_engine',{}).get('backend')=='gpu' and p.get('translation_engine',{}).get('model_id')!=MODEL_ID for p in manifest['pages']),"stamp":stat.st_mtime,"_first":next((p for p in manifest["pages"] if p.get("translated") or p.get("source")),None)}
                    value['outdated_pages']=sum(p.get('translation_engine',{}).get('backend')=='gpu' and p.get('translation_engine',{}).get('model_id') not in current_gpu_ids for p in manifest['pages'])
                    if value['_first']:value['_first']={k:value['_first'][k] for k in ('source','translated','width','height','use_original') if k in value['_first']}
                    self._history_cache[file.parent.name]=(sig,value)
                    if index:index.put(file.parent.name,sig,value)
                value=self._history_cache[file.parent.name][1]
                if query.casefold() not in value['title'].casefold():continue
                self.chapters[file.parent.name]=file.parent
                entries.append(copy.deepcopy(value))
            except (OSError,ValueError,KeyError):logging.warning("Invalid history entry: %s",file)
        for identity in set(self._history_cache)-seen:self._history_cache.pop(identity,None)
        if getattr(self,'_library_index',None):self._library_index.prune(seen)
        entries.sort(key=lambda e:e["stamp"],reverse=True);items=entries[int(offset):int(offset)+50]
        for entry in items:
            first=entry.pop("_first",None)
            if first:
                try:
                    public=self.public_page({k:first[k] for k in ("source","translated","width","height") if k in first},entry["id"])
                    entry["cover"]=public.get("source_key") if first.get('use_original') else public.get("translated_key") or public.get("source_key")
                except (OSError,ValueError):pass
        for entry in entries:entry.pop("_first",None)
        return {"total":len(entries),"items":items}
    def rebuild_library(self):
        with self._history_lock:
            self._history_cache.clear();self._library_index.clear()
            return self._history('',0)
    def storage_inventory(self,refresh=False):
        from storage_inventory import inventory
        with self.lock:
            if self.inventory_future is None or (refresh and self.inventory_future.done()):self.inventory_future=self.inventory_pool.submit(inventory,self.root,self.closed)
            future=self.inventory_future
        return {'state':'ready','inventory':future.result()} if future.done() else {'state':'running'}
    def export_state(self):
        return [{k:v for k,v in item.items() if k not in ('cancel','pause')} for item in getattr(self,'exports',{}).values()]
    def export_control(self,request,action):
        with self.lock:
            item=self.exports.get(request)
            if not item or item['state'] in ('done','error','cancelled'):return False
            if action=='cancel':item['cancel'].set();item['pause'].clear()
            elif action=='pause':item['pause'].set();item['state']='paused'
            elif action=='resume':item['pause'].clear();item['state']='queued'
            else:raise ValueError('Thao tác xuất không hợp lệ.')
        return True
    def public_page(self,page,identity):
        result=copy.deepcopy(page);folder=self.chapters[identity]
        from gpu_runtime import cached_asset_status
        engine=page.get('translation_engine') or {}
        from language_detection import LANGUAGE_REVISION
        from ocr_orientation import korean_ocr_outdated
        result['ocr_outdated']=page.get('state') in ('done','source') and bool(page.get('details')) and not page.get('manual') and 'ocr_seconds' in engine and (engine.get('language_revision')!=LANGUAGE_REVISION or korean_ocr_outdated(engine))
        result['translation_outdated']=page.get('state')=='done' and (not engine or (engine.get('backend')=='gpu' and engine.get('model_id') not in cached_asset_status()['current_model_ids']))
        if not page.get("width") or not page.get("height"):
            from PIL import Image
            for dimension_field in ("source","translated"):
                if not page.get(dimension_field):continue
                try:
                    with Image.open(chapter_file(folder,page[dimension_field])) as image:result.update(width=image.width,height=image.height)
                    break
                except (OSError,ValueError):pass
        for field in ("source","translated"):
            if page.get(field):
                path=chapter_file(folder,page[field])
                try:
                    stat=path.stat();key=hashlib.sha256((str(path)+str(stat.st_mtime_ns)+str(stat.st_size)).encode()).hexdigest()[:24]
                    result[field+"_key"]=key
                    with self.lock:
                        self.images[key]=path;self.images.move_to_end(key)
                        examined=0
                        while len(self.images)>4000 and examined<len(self.images):
                            oldest,oldpath=next(iter(self.images.items()));examined+=1
                            if self.reading and oldpath.parent==self.chapters.get(self.reading):self.images.move_to_end(oldest)
                            else:self.images.pop(oldest)
                except OSError:result.pop(field,None);result.pop(field+"_key",None)
        return result
    def public_chapter(self,manifest,identity):
        from sources import chapter_navigation_state
        return {**copy.deepcopy(manifest),**chapter_navigation_state(manifest),"id":identity,"pages":[self.public_page(p,identity) for p in manifest["pages"]]}
    def chapter_navigation(self,identity):
        """Refresh stale links on demand; leave saved images/dialogues untouched."""
        from sources import chapter_navigation_state,fetch_chapter
        if not isinstance(identity,str) or not re.fullmatch(r'[0-9a-f]{20}',identity):raise ValueError('Chương không hợp lệ.')
        folder=self.chapters.get(identity,self.root/identity)
        if folder.resolve().parent!=self.root.resolve():raise ValueError('Chương không hợp lệ.')
        with self.lock:guard=self.navigation_locks.setdefault(identity,threading.Lock())
        with guard:
            manifest=load_manifest(folder);state=chapter_navigation_state(manifest)
            if not state['navigation_refresh']:return state
            url=manifest.get('url')
            if not url:return state
            fresh=fetch_chapter(url,self.closed)
            with folder_lock(folder):
                latest=load_manifest(folder)
                if latest.get('url')!=url:raise ValueError('Chương đã thay đổi. Hãy mở lại chương rồi thử chuyển.')
                latest.update({field:fresh.get(field) for field in ('next','previous','navigation_revision')})
                atomic_json(folder/'chapter.json',latest)
            return chapter_navigation_state(latest)
    def open(self,identity):
        if not isinstance(identity,str) or len(identity)!=20 or any(c not in '0123456789abcdef' for c in identity):raise ValueError("Chương không hợp lệ.")
        folder=self.chapters.get(identity,self.root/identity)
        if folder.resolve().parent!=self.root.resolve():raise ValueError("Chương không hợp lệ.")
        with self.lock:
            self.chapters[identity]=folder;manifest=load_manifest(folder);self.reading=identity
            for job in self.jobs:job["show"]=False
            self.requested_job=next((j['id'] for j in self.jobs if j.get('chapter')==identity),None)
            return {"chapter":self.public_chapter(manifest,identity),"anchor":self.bookmark(identity),"seq":self.sequence}
    def bookmark(self,identity):
        try:return json.loads((self.root.parent/"bookmarks"/(identity+".json")).read_text(encoding="utf-8"))
        except (OSError,ValueError):return {"index":0,"fraction":0,"zoom":"fit","original":False}
    def save_bookmark(self,identity,value):
        if identity not in self.chapters:return
        snapshot={k:value[k] for k in ("index","fraction","zoom","original","sidebar") if k in value}
        self.io.submit(self._bookmark_write,identity,snapshot)
    def set_page_original(self,identity,index,use_original):
        if not isinstance(identity,str) or not re.fullmatch(r"[0-9a-f]{20}",identity):raise ValueError("Chương không hợp lệ.")
        if type(index) is not int or type(use_original) is not bool:raise ValueError("Lựa chọn ảnh không hợp lệ.")
        folder=self.chapters.get(identity,self.root/identity)
        if folder.resolve().parent!=self.root.resolve():raise ValueError("Chương không hợp lệ.")
        with folder_lock(folder):
            manifest=load_manifest(folder)
            if not 0<=index<len(manifest["pages"]):raise ValueError("Trang không hợp lệ.")
            page=manifest["pages"][index]
            if use_original and (not page.get("source") or not chapter_file(folder,page["source"]).is_file()):
                raise ValueError("Trang này chưa có ảnh gốc để giữ lại.")
            page["use_original"]=use_original
            atomic_json(folder/"chapter.json",manifest)
            with self.lock:self.chapters[identity]=folder
            public=self.public_page(page,identity)
        self.event("page",chapter_id=identity,index=index,page=public)
        return public
    def _bookmark_write(self,identity,value):
        try:
            atomic_json(self.root.parent/"bookmarks"/(identity+".json"),value)
            atomic_json(self.root.parent/"last.json",{"chapter":identity})
        except Exception:logging.exception("Bookmark write failed")
    def dialogue(self,identity,index):
        with self.lock:
            if getattr(self,"chapter_task",None) and self.chapter_task["id"]==identity:raise ValueError("Chương đang được cập nhật hàng loạt; chờ xong rồi sửa.")
        # A committed page is editable while other pages of this job continue.
        # edit_context/save_edit validate source + detail revisions; late page
        # commits also preserve a newer manual revision in commit_page.
        context=edit_context(self.chapters[identity],index);token=uuid.uuid4().hex
        self.contexts[token]=context
        while len(self.contexts)>50:self.contexts.pop(next(iter(self.contexts)))
        draft=self.root.parent/"drafts"/(identity+"_"+context["id"]+".json")
        try:previous=json.loads(draft.read_text(encoding="utf-8"))
        except (OSError,ValueError):previous=None
        return {"token":token,"index":index,"chapter_id":identity,"chapter_title":load_manifest(self.chapters[identity])["title"],"revision":context["revision"],"groups":context["groups"],"draft":previous if previous and previous.get("revision")==context["revision"] else None}
    def draft(self,token,groups):
        context=self._context(token);path=self.root.parent/"drafts"/(Path(context["folder"]).name+"_"+context["id"]+".json")
        self.io.submit(atomic_json,path,{"revision":context["revision"],"groups":copy.deepcopy(groups)})
    def save(self,token,groups):
        context=copy.deepcopy(self._context(token));groups=copy.deepcopy(groups);request=uuid.uuid4().hex
        def work():
            try:
                result=save_edit(context,groups);identity=Path(result["folder"]).name
                self.event("page",chapter_id=identity,index=result["index"],page=self.public_page(result["page"],identity))
                path=self.root.parent/"drafts"/(identity+"_"+context["id"]+".json");path.unlink(missing_ok=True)
                self.event("saved",request=request,token=token,message="Đã lưu bản sửa vào đúng ảnh.")
            except Exception as exc:logging.exception("Edit save failed");self.event("saved",request=request,token=token,error=True,message=str(exc))
        self.io.submit(work);return request
    def _quick_translator(self,language):
        """Single-dialogue translator for the editor; runs only on quick_pool."""
        from gpu_runtime import GPUError
        if self.backend!='cpu':
            try:
                configuration=self.gpu.ensure_started(self.closed)
                key=('gpu',language,configuration['endpoint'],configuration['key'])
                if self.quick_key!=key:
                    from gpu_runtime import GPUTranslator
                    if self.quick:self.quick.close()
                    self.quick=GPUTranslator(configuration,language,self.root.parent/'gpu-translations.sqlite3');self.quick_key=key
                return self.quick,'gpu'
            except GPUError as exc:
                if self.backend=='gpu':raise ValueError('GPU chưa sẵn sàng: '+str(exc))
                logging.warning('Editor GPU unavailable: %s',exc)
        key=('cpu',language)
        if self.quick_key!=key:
            from core import CPUTranslator
            if self.quick:self.quick.close()
            self.quick=CPUTranslator(language);self.quick_key=key
        return self.quick,'cpu'
    def _editor_request(self,token,source,group_index=None,language_override=None):
        context=self._context(token);groups=context["groups"]
        if not isinstance(source,str) or not source.strip():raise ValueError("Ô này chưa có chữ gốc. Nhập chữ gốc để dịch tự động, hoặc nhập bản dịch và lưu trực tiếp.")
        if len(source)>4000:raise ValueError('Chữ gốc vượt 4.000 ký tự; hãy tách thành các ô nhỏ hơn.')
        from core import chapter_translation_context
        title,previous=chapter_translation_context(context["folder"],index=context["index"])
        # Added or re-read bubbles are not in the saved page; use nearby dialogue.
        index=group_index if type(group_index) is int and 0<=group_index<len(groups) and groups[group_index].get("source")==source else next((i for i,g in enumerate(groups) if g.get("source")==source),len(groups))
        language=load_manifest(context["folder"]).get("language","en")
        if index<len(groups):language=groups[index].get('language') or language
        from language_detection import infer_source_language
        language=infer_source_language(source,language,[g.get('source','') for g in groups if g.get('source')])
        if language_override:
            from language_detection import SUPPORTED
            if language_override not in SUPPORTED:raise ValueError('Ngôn ngữ riêng của ô không hợp lệ.')
            language=language_override
        prior=[*previous,*({"source":g["source"],"vietnamese":g.get("translation","")} for g in groups[max(0,index-3):index] if g.get("source") and not g.get('keep_original') and not g.get('context_exclude') and (not g.get('ocr_unresolved') or g.get('manual')))][-6:]
        following=[g["source"] for g in groups[index+1:index+4] if g.get("source") and not g.get('keep_original') and not g.get('context_exclude') and (not g.get('ocr_unresolved') or g.get('manual'))]
        return language,prior,following,title
    def ocr_region(self,token,box,language_override=None):
        context=self._context(token)
        if not isinstance(box,list) or len(box)!=4 or not all(isinstance(v,(int,float)) for v in box):raise ValueError("Vùng chọn không hợp lệ.")
        language=load_manifest(context["folder"]).get("language","en")
        from language_detection import infer_source_language
        page=load_manifest(context['folder'])['pages'][context['index']]
        language=page.get('translation_engine',{}).get('source_language') or language
        language=infer_source_language(' '.join(g.get('source','') for g in context['groups']),language)
        if language_override:
            from language_detection import SUPPORTED
            if language_override not in SUPPORTED:raise ValueError('Ngôn ngữ riêng của ô không hợp lệ.')
            language=language_override
        path=chapter_file(context["folder"],context["source"])
        def work():
            from core import RegionReader
            from PIL import Image
            if getattr(self,"reader_key",None)!=language:self.region_reader=RegionReader(language);self.reader_key=language
            with Image.open(path) as opened:image=opened.convert("RGB")
            try:source,lines=self.region_reader.read(image,box)
            finally:image.close()
            height=max([l.get("size") or (l["rect"][2]-l["rect"][0] if l.get("vertical") else l["rect"][3]-l["rect"][1]) for l in lines] or [24])
            return {"source":source,"language":infer_source_language(source,language),"lines":[{"points":l["points"],"text":l["text"],"language":l.get("language"),"confidence":l.get("confidence",1)} for l in lines],"line_height":max(8,min(400,height))}
        return self.quick_pool.submit(work).result(timeout=120)
    def retranslate(self,token,source,group_index=None,language_override=None):
        language,prior,following,title=self._editor_request(token,source,group_index,language_override)
        from core import load_terms,apply_terms,translation_notes
        def work():
            from story_terms import resolve
            terms,notes,_=resolve(self._context(token)['folder'],language=language);notes={**notes,"chapter_title":title}
            notes.update(self._context_notes(token,source,group_index))
            translator,backend=self._quick_translator(language);text=None
            if backend=='gpu':
                from gpu_runtime import GPUError
                try:text=translator.translate_many([source],threading.Event(),terms,prior=prior,notes=notes,following=following)[0]
                except GPUError as exc:logging.warning('Editor GPU translation failed: %s',exc)
                if text is None:
                    from core import CPUTranslator
                    text=CPUTranslator(language).translate(source);backend='cpu'
            else:text=translator.translate(source)
            group=[{"source":source,"translation":text}];apply_terms(group,terms)
            from translation_validation import check_generated_translation
            issue=check_generated_translation(group[0],language,terms)
            if issue:raise ValueError('Bản dịch mới chưa đạt kiểm tra nghĩa ('+issue+'). Lời thoại hiện tại được giữ; bạn có thể sửa tay hoặc thử lại.')
            return {"translation":group[0]["translation"],"backend":backend}
        return self.quick_pool.submit(work).result(timeout=180)
    def suggest(self,token,source,group_index=None,language_override=None):
        language,prior,following,title=self._editor_request(token,source,group_index,language_override)
        from core import load_terms,translation_notes
        def work():
            translator,backend=self._quick_translator(language)
            if backend!='gpu':raise ValueError('Gợi ý nhiều cách dịch cần chế độ GPU.')
            from story_terms import resolve
            terms,notes,_=resolve(self._context(token)['folder'],language=language);notes={**notes,"chapter_title":title}
            notes.update(self._context_notes(token,source,group_index))
            return translator.alternatives(source,threading.Event(),3,terms,prior=prior,notes=notes,following=following)
        return self.quick_pool.submit(work).result(timeout=240)
    def _context_notes(self,token,source,group_index=None):
        from context_store import packet
        context=self._context(token)
        result=packet(context['folder'],context['index'],context['groups'],load_style()['context_mode'])
        index=group_index if type(group_index) is int and 0<=group_index<len(context['groups']) else next((i for i,g in enumerate(context['groups']) if g.get('source')==source),None)
        return {'context_packet':result,'dialogue_ids':[result['group_ids'][index]] if index is not None else []}
    def context_view(self,identity,index,group_index=0):
        from context_store import settings,profiles,packet
        from context_engine import select_references
        from core import chapter_translation_context
        folder=self._chapter_folder(identity,task=False)
        context=edit_context(folder,index)
        if type(group_index) is not int or not 0<=group_index<max(1,len(context['groups'])):raise ValueError('Ô thoại không hợp lệ.')
        groups=context['groups'];group=groups[group_index] if groups else {}
        config=settings(folder)
        result=packet(folder,index,groups,load_style()['context_mode'])
        _,previous=chapter_translation_context(folder,index=index)
        before=[*previous,*[g for g in groups[:group_index] if not g.get('keep_original')]]
        after=groups[group_index+1:group_index+4]
        before,after,memory=select_references(before,after,group.get('source',''),result['memory'])
        snapshot=group.get('context_snapshot')
        stale=bool(snapshot and snapshot.get('settings_revision','')!=config.get('revision',''))
        if snapshot:
            stale=stale or snapshot.get('profile_revision','')!=result.get('profile_revision','')
            available=set(before+after+[item['text'] for item in memory])
            stale=stale or any(text not in available for text in snapshot.get('before',[])+snapshot.get('after',[]))
            stale=stale or bool(result['group_ids'] and snapshot.get('context_id')!=result['group_ids'][group_index])
        view_config=copy.deepcopy(config)
        view_config['roles']=[r for r in config.get('roles',[]) if r.get('page_index')!=index]+list(result.get('roles',{}).values())
        return {'settings':view_config,'profiles':profiles(folder),'groups':[{'id':i,'group_id':result['group_ids'][i],'source':g['source'],'scene_id':g.get('scene_id','')} for i,g in enumerate(groups)],
                'before':before,'after':after,'memory':memory,'applied':snapshot,'stale':stale,'mode':result['mode'],'facts':result['facts']}
    def context_save(self,identity,value):
        from context_store import save_settings,safe_publish
        folder=self._chapter_folder(identity,task=False)
        result=save_settings(folder,value,value.get('expected_revision'))
        safe_publish(folder,load_manifest(folder))
        return {'settings':result,'affected':[i for i,p in enumerate(load_manifest(folder)['pages']) if p.get('state')=='done' and not p.get('manual') and not p.get('use_original')]}
    def story_view(self,identity):
        from story_terms import read,story_identity
        folder=self._chapter_folder(identity,task=False,allow_active=True);manifest=load_manifest(folder)
        story_id=manifest.get('story_id') or story_identity(manifest.get('url'),manifest.get('images'))
        return {**read(folder,story_id),'configuration':manifest.get('translation_config',{}),'glossaries':self.glossary_list()['sets']}
    def story_bind(self,identity,glossary,direction='vertical'):
        from story_terms import bind,capture,story_identity
        folder=self._chapter_folder(identity);manifest=load_manifest(folder)
        if glossary and not self._glossary_path(glossary).exists():raise ValueError('Không tìm thấy bộ từ đã chọn.')
        story_id=manifest.get('story_id') or story_identity(manifest.get('url'),manifest.get('images'))
        bind(folder,story_id,glossary,reading_direction=direction)
        _,config=capture(manifest.get('url'),manifest.get('images'),story_id,glossary)
        with folder_lock(folder):
            manifest=load_manifest(folder);manifest.update(story_id=story_id,translation_config=config);atomic_json(folder/'chapter.json',manifest)
        return self.story_view(identity)
    def story_term_update(self,identity,term_id,target,status,revision=None):
        from story_terms import update,story_identity
        folder=self._chapter_folder(identity);manifest=load_manifest(folder)
        story_id=manifest.get('story_id') or story_identity(manifest.get('url'),manifest.get('images'))
        value=update(folder,story_id,term_id,target,status,revision)
        forms=next(t['source_forms'] for t in value['terms'] if t['term_id']==term_id)
        return {**value,'affected':self._story_affected(folder,forms)}
    def _story_affected(self,folder,forms):
        from data import load_groups
        from gpu_runtime import glossary_matches
        manifest=load_manifest(folder);affected=[]
        for index,page in enumerate(manifest['pages']):
            if page.get('manual') or page.get('use_original') or not page.get('details'):continue
            groups=load_groups(chapter_file(folder,page['details']))
            if any(glossary_matches(form,g.get('source',''),g.get('language','en')) for form in forms for g in groups):affected.append(index)
        return affected
    def story_import_preview(self,identity,path):
        from story_terms import import_preview,story_identity
        folder=self._chapter_folder(identity);manifest=load_manifest(folder)
        story_id=manifest.get('story_id') or story_identity(manifest.get('url'),manifest.get('images'))
        file=Path(path)
        if file.stat().st_size>2_000_000:raise ValueError('Tệp thuật ngữ tối đa 2 MB.')
        document=json.loads(file.read_text(encoding='utf-8-sig'));preview=import_preview(folder,story_id,document)
        token=uuid.uuid4().hex
        if not hasattr(self,'story_imports'):self.story_imports={}
        if len(self.story_imports)>=4:self.story_imports.pop(next(iter(self.story_imports)))
        self.story_imports[token]=(identity,story_id,document,preview['revision'])
        return {**preview,'token':token}
    def story_import_apply(self,identity,token):
        from story_terms import import_apply
        folder=self._chapter_folder(identity)
        item=getattr(self,'story_imports',{}).get(token)
        if not item or item[0]!=identity:raise ValueError('Bản xem trước đã hết hiệu lực; chọn tệp lại.')
        value=import_apply(folder,item[1],item[2],item[3]);self.story_imports.pop(token,None)
        return {**self.story_view(identity),**value,'affected':[]}
    def story_rollback(self,identity,history_id,revision):
        from story_terms import rollback,read,story_identity
        folder=self._chapter_folder(identity);manifest=load_manifest(folder)
        story_id=manifest.get('story_id') or story_identity(manifest.get('url'),manifest.get('images'))
        before=read(folder,story_id);value=rollback(folder,story_id,history_id,revision)
        forms={s for term in before['terms']+value['terms'] for s in term['source_forms']}
        return {**value,'affected':self._story_affected(folder,forms)}
    def story_export(self,identity,path):
        from story_terms import read,story_identity
        folder=self._chapter_folder(identity,task=False,allow_active=True);manifest=load_manifest(folder)
        story_id=manifest.get('story_id') or story_identity(manifest.get('url'),manifest.get('images'))
        value=read(folder,story_id)
        # Share vocabulary only, without private chapter/source references.
        terms=[{key:term[key] for key in ('source_language','source_forms','preferred_vi')} for term in value['terms'] if term.get('status')!='rejected']
        atomic_json(Path(path),{'schema_version':1,'terms':terms})
        return {'count':len(terms)}
    def context_profile_create(self,identity,name,note):
        from context_store import save_profile
        folder=self._chapter_folder(identity,task=False)
        return {'id':save_profile(folder,name,note)}
    def context_global(self,mode):
        if mode not in ('off','auto'):raise ValueError('Chế độ ngữ cảnh không hợp lệ.')
        def persist():
            saved=load_style();saved['context_mode']=mode
            atomic_json(self.root.parent/'translation-style.json',saved)
            return saved
        return self.io.submit(persist).result(timeout=15)
    def context_profile_get(self,identity,profile_id):
        from context_store import read_json,profile_path
        folder=self._chapter_folder(identity,task=False)
        value=read_json(profile_path(folder,profile_id),{})
        if not value.get('name'):raise ValueError('Không tìm thấy hồ sơ truyện.')
        return value
    def context_profile_update(self,identity,profile_id,note,revision):
        from context_store import update_profile
        return update_profile(self._chapter_folder(identity,task=False),profile_id,note,revision)
    def fonts(self):
        from core import assets_path
        result=[]
        for path in sorted((assets_path()/"fonts").glob("*.[to]tf")):
            name=path.stem.replace("-Regular","").replace("-"," ")
            result.append({"file":path.name,"name":re.sub(r"(?<=[a-z])(?=[A-Z])"," ",name)})
        return result
    def settings_load(self):
        from core import load_style
        return load_style()
    def settings_save(self,value):
        from core import STYLES
        font=value.get("font") or "";style=value.get("style") or "";full_scan=value.get("full_scan") is True;prefetch=value.get("prefetch") is True
        cleanup_mode=value.get("cleanup_mode",load_style()["cleanup_mode"])
        performance=value.get('performance',load_style()['performance'])
        if performance not in ('smooth','throughput'):raise ValueError('Chế độ xử lý không hợp lệ.')
        if font and font not in {f["file"] for f in self.fonts()}:raise ValueError("Phông chữ không có trong máy.")
        if style and style not in STYLES:raise ValueError("Phong cách dịch không hợp lệ.")
        if cleanup_mode not in ("fast","quality","detail"):raise ValueError("Chế độ xoá chữ không hợp lệ.")
        saved={"font":font,"style":style,"full_scan":full_scan,"prefetch":prefetch,"glossary":load_style()["glossary"],"sfx_keep":value.get("sfx_keep") is True,"cleanup_mode":cleanup_mode,'performance':performance,'context_mode':load_style()['context_mode']}
        self.performance=performance
        if self.pipeline.engine and hasattr(self.pipeline.engine,'set_policy'):self.pipeline.engine.set_policy(performance)
        if self.gpu.process and self.gpu.process.poll() is None:
            from runtime_policy import set_process_priority
            set_process_priority(self.gpu.process.pid,performance=='smooth')
        self.io.submit(atomic_json,self.root.parent/"translation-style.json",saved)
        return saved
    # ---- glossaries: "" is the common glossary (glossary.json), others live in glossaries/<id>.json ----
    def _glossary_path(self,identity):
        from core import GLOSSARY_ID,glossary_dir
        if identity=="":return self.root.parent/"glossary.json"
        if not isinstance(identity,str) or not GLOSSARY_ID.fullmatch(identity):raise ValueError("Bộ từ điển không hợp lệ.")
        return glossary_dir()/(identity+".json")
    def glossary_list(self):
        from core import glossary_dir,_read_terms,load_style
        sets=[]
        for path in sorted(glossary_dir().glob("*.json")):
            try:name=json.loads(path.read_text(encoding="utf-8")).get("name") or path.stem
            except (OSError,ValueError,AttributeError):continue
            sets.append({"id":path.stem,"name":str(name)[:80],"count":len(_read_terms(path))})
        return {"active":load_style()["glossary"],"common":len(_read_terms(self.root.parent/"glossary.json")),"sets":sets}
    def glossary_get(self,identity):
        from core import _read_terms
        return _read_terms(self._glossary_path(identity))
    def glossary_characters(self,identity):
        from core import load_characters
        return load_characters(identity) if identity else []
    def glossary_context(self,identity):
        from core import load_story_context
        return load_story_context(identity) if identity else ""
    @staticmethod
    def _terms_valid(terms):
        if not isinstance(terms,dict) or len(terms)>5000 or not all(isinstance(k,str) and isinstance(v,str) and 0<len(k)<=200 and len(v)<=200 for k,v in terms.items()):raise ValueError("Từ điển không hợp lệ (tối đa 5000 dòng, mỗi vế 200 ký tự).")
    def glossary_put(self,identity,terms,name=None,characters=None,context=None):
        """Save a glossary; identity None creates a new series glossary named `name`.
        Omitted character and context notes retain their previous values."""
        self._terms_valid(terms)
        if characters is not None:
            if not isinstance(characters,list) or len(characters)>30 or not all(isinstance(c,str) and len(c)<=200 for c in characters):raise ValueError("Ghi chú nhân vật tối đa 30 dòng, mỗi dòng 200 ký tự.")
            characters=[c.strip() for c in characters if c.strip()]
        if context is not None:
            if not isinstance(context,str) or len(context)>800:raise ValueError("Ngữ cảnh truyện tối đa 800 ký tự.")
            context=context.strip()
        if identity is None:
            from core import glossary_dir
            if not isinstance(name,str) or not name.strip():raise ValueError("Hãy đặt tên bộ từ điển (ví dụ tên truyện).")
            import unicodedata
            base=re.sub(r"[^a-z0-9]+","-",unicodedata.normalize("NFKD",name.replace("đ","d").replace("Đ","D")).encode("ascii","ignore").decode().lower()).strip("-")[:30] or "bo"
            identity=base;number=2
            while (glossary_dir()/(identity+".json")).exists():identity=f"{base}-{number}";number+=1
        path=self._glossary_path(identity);path.parent.mkdir(parents=True,exist_ok=True)
        if identity=="":atomic_json(path,terms)
        else:
            try:previous=json.loads(path.read_text(encoding="utf-8"))
            except (OSError,ValueError):previous={}
            if not isinstance(previous,dict):previous={}
            old=previous.get("name");kept=previous.get("characters") if isinstance(previous.get("characters"),list) else []
            old_context=previous.get("context") if isinstance(previous.get("context"),str) else ""
            atomic_json(path,{"name":(name or old or identity).strip()[:80],"terms":terms,"characters":kept if characters is None else characters,"context":old_context if context is None else context})
        return {"id":identity,"count":len(terms)}
    def glossary_delete(self,identity):
        if not identity:raise ValueError("Không xoá được từ điển chung.")
        self._glossary_path(identity).unlink(missing_ok=True)
        if load_style()["glossary"]==identity:self.glossary_use("")
        return True
    def glossary_use(self,identity):
        """Choose the series glossary applied (with the common one) to new translations."""
        if identity:self._glossary_path(identity)
        if identity and not self._glossary_path(identity).exists():raise ValueError("Bộ từ điển không còn.")
        value={**load_style(),"glossary":identity or ""}
        atomic_json(self.root.parent/"translation-style.json",value)
        return value
    def glossary_import(self,path):
        from core import terms_csv
        data=Path(path).read_bytes()
        if len(data)>4*1024*1024:raise ValueError("Tệp CSV quá lớn.")
        for encoding in ("utf-8-sig","cp1258","latin-1"):
            try:text=data.decode(encoding);break
            except UnicodeDecodeError:continue
        terms=terms_csv(text)
        if not terms:raise ValueError("Không đọc được dòng nào; mỗi dòng cần dạng: chữ gốc,tiếng Việt")
        return terms
    def glossary_export(self,identity,path):
        import csv
        terms=self.glossary_get(identity)
        with open(path,"w",encoding="utf-8-sig",newline="") as handle:
            writer=csv.writer(handle);writer.writerow(["source","vietnamese"])
            for source,target in terms.items():writer.writerow([source,target])
        return {"count":len(terms),"path":str(path)}
    def models_status(self):
        import models
        with self.lock:downloading=dict(getattr(self,"model_downloads",{}))
        return {key:{**value,"downloading":downloading.get(key)} for key,value in models.status().items()}
    def models_download(self,model):
        import models
        if model not in models.MODELS:raise ValueError("Mô hình không hợp lệ.")
        with self.lock:
            self.model_downloads=getattr(self,"model_downloads",{})
            if model in self.model_downloads:return {"started":False}
            self.model_downloads[model]=0.0
        last=[0.0]
        def progress(name,fraction):
            if fraction-last[0]>=.01 or fraction>=1:
                last[0]=fraction
                with self.lock:self.model_downloads[name]=round(fraction,3)
                self.event("model_progress",model=name,progress=round(fraction,3))
        def work():
            try:
                models.download(model,progress)
                self.event("model_ready",model=model,label=models.MODELS[model]["label"])
            except Exception as exc:
                logging.exception("Model download failed")
                self.event("model_error",model=model,message=str(exc) or "Không tải được mô hình.")
            finally:
                with self.lock:self.model_downloads.pop(model,None)
        threading.Thread(target=work,name="TruyenDich-model-"+model,daemon=True).start()
        return {"started":True}
    def _chapter_folder(self,identity,task=True,allow_active=False):
        if not isinstance(identity,str) or not re.fullmatch(r"[0-9a-f]{20}",identity):raise ValueError("Chương không hợp lệ.")
        folder=self.chapters.get(identity,self.root/identity)
        if folder.resolve().parent!=self.root.resolve():raise ValueError("Chương không hợp lệ.")
        with self.lock:
            if not allow_active and any(j.get('chapter')==identity and j['status'] in ('running','paused','stopping') for j in self.jobs):raise ValueError("Chờ chương dịch xong trước khi soát lỗi.")
            if task and getattr(self,"chapter_task",None):raise ValueError("Đang xử lý chương khác; chờ xong rồi thử lại.")
        return folder
    def page_diagnostics(self,identity,index):
        from diagnostics import export_page
        folder=self._chapter_folder(identity,task=False,allow_active=True)
        return export_page(folder,index,self.root.parent/'diagnostics')
    def page_refresh(self,identity,index,language='auto',only_missing=False):
        from language_detection import SUPPORTED,infer_source_language
        from page_refresh import snapshot,publish
        from data import CombinedCancel
        if language not in ('auto',*SUPPORTED):raise ValueError('Ngôn ngữ không hợp lệ.')
        folder=self._chapter_folder(identity,allow_active=only_missing);before=snapshot(folder,index,allow_manual=only_missing)
        if only_missing and before['page'].get('use_original'):raise ValueError('Trang này đang chọn giữ ảnh gốc. Bỏ chọn Gốc trước khi đọc lại phần thiếu.')
        hint=before['page'].get('translation_engine',{}).get('source_language') or before['language']
        if language=='auto':language=infer_source_language(' '.join(g['source'] for g in before['groups']),hint)
        if language not in SUPPORTED:language='en'
        cancel=threading.Event();combined=CombinedCancel(cancel,self.closed)
        with self.lock:
            if self.closed.is_set():raise ValueError('Ứng dụng đang đóng.')
            if self.chapter_task or (self.active and not only_missing):raise ValueError('Chờ tác vụ đang chạy xong rồi dịch lại trang.')
            queued=bool(self.active)
            self.chapter_task={'id':identity,'cancel':cancel,'queued':queued};mode=self.backend
        def work():
            engine=None;final={'error':True,'message':'Không thể đọc lại trang.'}
            try:
                if queued:self.event('chapter_task',chapter_id=identity,message=f'Trang {index+1} chờ đọc lại sau trang đang dịch; vẫn có thể đọc và chuyển chương.',progress=0)
                while True:
                    if combined.is_set():raise Cancelled()
                    with self.lock:
                        if self.active is None:break
                    combined.wait(.05)
                # Re-snapshot after claiming the model lane: late worker writes
                # and manual edits must not be overwritten by a queued repair.
                current=snapshot(folder,index,allow_manual=only_missing)
                if current['page']['id']!=before['page']['id']:raise ValueError('Trang đã đổi trong lúc chờ; bản đã lưu được giữ nguyên.')
                before.update(current)
                if only_missing and before['page'].get('use_original'):raise ValueError('Trang đã chuyển sang giữ ảnh gốc; dừng đọc lại.')
                self.event('chapter_task',chapter_id=identity,message=f'Đọc lại chữ và dịch trang {index+1}…',progress=0)
                if combined.is_set():raise Cancelled()
                engine=self._engine(language,mode,combined)
                with self.lock:self.refresh_engine=engine
                target=folder/('refresh_'+before['page']['id']+'_'+uuid.uuid4().hex[:16]+'_vi.png')
                options={'preserve_groups':before['groups']} if only_missing else {}
                if only_missing and getattr(engine,'supports_region_resume',False):options['resume_ocr']=True
                groups=engine.process(chapter_file(folder,before['page']['source']),target,combined,force_ocr=True,**options)
                page=publish(folder,before,groups,target,engine.stats,combined)
                self.chapters[identity]=folder
                self.event('page',chapter_id=identity,index=index,page=self.public_page(page,identity))
                final={'error':False,'message':f'Đã đọc lại chữ và dịch trang {index+1}. Bản trước được giữ dự phòng.'}
            except Cancelled:final={'error':False,'message':'Đã dừng đọc lại; bản đã lưu được giữ nguyên.'}
            except Exception as exc:
                logging.exception('Page refresh failed');final={'error':True,'message':str(exc)}
            finally:
                if engine:engine.close()
                with self.lock:self.refresh_engine=None;self.chapter_task=None
                self.event('chapter_task',chapter_id=identity,done=True,progress=100,**final)
        worker=threading.Thread(target=work,name='TruyenDich-refresh',daemon=True)
        self.refresh_thread=worker;worker.start()
        return {'started':True,'index':index,'queued':queued}
    def chapter_refresh_ocr(self,identity,start=0,indices=None):
        """Upgrade saved automatic OCR using one engine and one manifest backup."""
        from page_refresh import snapshot,publish,outdated_indices
        from data import CombinedCancel
        from language_detection import SUPPORTED
        folder=self._chapter_folder(identity);manifest=load_manifest(folder)
        eligible=outdated_indices(manifest,start)
        if indices is not None:
            if not isinstance(indices,list) or any(type(i) is not int or not 0<=i<len(manifest['pages']) for i in indices):raise ValueError('Danh sách trang không hợp lệ.')
            selected=set(indices);eligible=[i for i in eligible if i in selected]
        indices=eligible
        if not indices:return {'started':False,'pages':0}
        cancel=threading.Event();combined=CombinedCancel(cancel,self.closed)
        with self.lock:
            if self.closed.is_set():raise ValueError('Ứng dụng đang đóng.')
            if self.active or self.chapter_task:raise ValueError('Chờ tác vụ đang chạy xong rồi đọc lại OCR cũ.')
            self.chapter_task={'id':identity,'cancel':cancel};mode=self.backend
        def work():
            engine=None;done=skipped=0;backed_up=False;final={}
            try:
                language=manifest.get('language','en')
                if language not in SUPPORTED:language='en'
                engine=self._engine(language,mode,combined)
                with self.lock:self.refresh_engine=engine
                for position,index in enumerate(indices):
                    if combined.is_set():raise Cancelled()
                    # Re-check edits and original-choice after each committed
                    # page; a long batch must not overwrite a later user edit.
                    try:before=snapshot(folder,index)
                    except ValueError as exc:
                        if 'sửa tay' not in str(exc):raise
                        skipped+=1;continue
                    if before['session']!=manifest.get('session'):raise ValueError('Chương đã đổi; dừng đọc lại OCR cũ.')
                    if not outdated_indices({'pages':[before['page']]},0):skipped+=1;continue
                    self.event('chapter_task',chapter_id=identity,message=f'Đọc lại OCR cũ: trang {index+1} ({position+1}/{len(indices)})…',progress=round(100*position/len(indices)))
                    target=folder/('refresh_'+before['page']['id']+'_'+uuid.uuid4().hex[:16]+'_vi.png')
                    groups=engine.process(chapter_file(folder,before['page']['source']),target,combined,force_ocr=True)
                    page=publish(folder,before,groups,target,engine.stats,combined,backup=not backed_up)
                    backed_up=True;done+=1;self.chapters[identity]=folder
                    self.event('page',chapter_id=identity,index=index,page=self.public_page(page,identity))
                final={'error':False,'message':f'Đã đọc lại OCR cũ: {done} trang; bỏ qua {skipped} trang được giữ hoặc sửa tay.'}
            except Cancelled:final={'error':False,'message':f'Đã dừng đọc lại OCR cũ; giữ {done} trang đã cập nhật và các trang còn lại.'}
            except Exception as exc:
                logging.exception('Saved OCR upgrade failed');final={'error':True,'message':str(exc)}
            finally:
                if engine:engine.close()
                with self.lock:self.refresh_engine=None;self.chapter_task=None
                self.event('chapter_task',chapter_id=identity,done=True,progress=100,**final)
        worker=threading.Thread(target=work,name='TruyenDich-ocr-upgrade',daemon=True)
        self.refresh_thread=worker;worker.start()
        return {'started':True,'pages':len(indices)}
    def chapter_dialogues(self,identity):
        """Every dialogue of every finished page, for the chapter review list."""
        from data import load_groups
        folder=self._chapter_folder(identity,task=False);manifest=load_manifest(folder);pages=[]
        for index,page in enumerate(manifest["pages"]):
            if page.get("state")!="done" or not page.get("details"):continue
            try:groups=load_groups(chapter_file(folder,page["details"]))
            except (OSError,ValueError):continue
            pages.append({"index":index,"revision":page.get('revision'),"groups":[{"source":g["source"],"translation":g.get("translation",""),"overflow":bool(g.get("overflow")),
                "low_confidence":bool(g.get("low_confidence")),"cpu":g.get("translation_backend")=="cpu","keep_original":bool(g.get("keep_original")),
                "manual":bool(g.get("manual")),"layout_conflict":bool(g.get("layout_conflict")),"unchanged_original":bool(g.get("unchanged_original")),"translation_rejected":g.get('translation_rejected'),"ocr_unresolved":bool(g.get('ocr_unresolved')),"region_id":g.get('region_id'),"rect":g.get('rect'),"pending_reason":'Chữ chưa chắc chắn' if g.get('ocr_unresolved') else 'Bản dịch chưa đạt kiểm tra' if g.get('translation_rejected') else 'Bộ dịch giữ nguyên câu nguồn' if g.get('unchanged_original') else None} for g in groups]})
        return {"title":manifest["title"],"pages":pages}
    def _chapter_task(self,identity,label,pages,change,cancel):
        """Apply change(groups)->bool to each page index, re-render and publish."""
        folder=self._chapter_folder(identity)
        with self.lock:
            if getattr(self,"chapter_task",None):raise ValueError("Đang xử lý chương khác; chờ xong rồi thử lại.")
            self.chapter_task={"id":identity,"cancel":cancel}
        def work():
            done=0;final={"message":label+": lỗi không xác định.","error":True}
            try:
                for count,index in enumerate(pages):
                    if cancel.is_set():break
                    self.event("chapter_task",chapter_id=identity,message=f"{label}: trang {index+1} ({count+1}/{len(pages)})",progress=round(100*count/max(1,len(pages))))
                    context=edit_context(folder,index);groups=context["groups"]
                    if not change(groups,context):continue
                    result=save_edit(context,groups);done+=1
                    self.event("page",chapter_id=identity,index=result["index"],page=self.public_page(result["page"],identity))
                final={"message":f"{label}: đã cập nhật {done} trang"+(" (đã dừng)" if cancel.is_set() else "")+".","error":False}
            except Exception as exc:
                logging.exception("Chapter task failed");final={"message":str(exc) or final["message"],"error":True}
            finally:
                with self.lock:self.chapter_task=None
                self.event("chapter_task",chapter_id=identity,done=True,progress=100,**final)
        threading.Thread(target=work,name="TruyenDich-chapter",daemon=True).start()
        return {"started":True,"pages":len(pages)}
    def chapter_save(self,identity,edits):
        """edits: [{index, translations: {group index: text}}] from the review list."""
        if not isinstance(edits,list) or len(edits)>5000:raise ValueError("Bản sửa không hợp lệ.")
        wanted={};expected={}
        for item in edits:
            if not isinstance(item,dict) or type(item.get("index")) is not int or not isinstance(item.get("translations"),dict):raise ValueError("Bản sửa không hợp lệ.")
            texts={}
            for key,text in item["translations"].items():
                if not str(key).isdigit() or not isinstance(text,str) or len(text)>4000:raise ValueError("Bản sửa không hợp lệ.")
                texts[int(key)]=text
            wanted[item["index"]]=texts
            if item.get('revision'):expected[item['index']]=item['revision']
        def change(groups,context):
            if context['index'] in expected and context['revision']!=expected[context['index']]:
                raise ValueError('Trang đã thay đổi sau khi mở bảng soát lỗi. Bản sửa chưa lưu được giữ; mở lại để đối chiếu trước khi áp dụng.')
            changed=False
            for key,text in wanted[context["index"]].items():
                if 0<=key<len(groups) and groups[key].get("translation")!=text:groups[key]["translation"]=text;changed=True
            return changed
        return self._chapter_task(identity,"Lưu soát lỗi",sorted(wanted),change,threading.Event())
    def chapter_rerun(self,identity,mode,indices=None):
        """mode 'translate': re-translate with the current glossary/style; 'render': clean and typeset again."""
        if mode not in ("translate","render"):raise ValueError("Chế độ chạy lại không hợp lệ.")
        folder=self._chapter_folder(identity);manifest=load_manifest(folder)
        pages=[i for i,p in enumerate(manifest["pages"]) if p.get("state")=="done" and p.get("details") and (indices is None or i in indices) and (mode!='translate' or (not p.get('manual') and not p.get('use_original')))]
        language=manifest.get("language","en");cancel=threading.Event()
        def change(groups,context):
            if mode=="render":return True
            from core import load_terms,apply_terms,load_style,STYLES
            targets=[g for g in groups if g.get("source","").strip() and not g.get("keep_original") and (not g.get('ocr_unresolved') or g.get('manual'))]
            if not targets:return False
            from language_detection import infer_source_language
            page=load_manifest(context['folder'])['pages'][context['index']]
            hint=page.get('translation_engine',{}).get('source_language') or language
            effective_language=infer_source_language(' '.join(g['source'] for g in targets),hint)
            context['automatic_translation']=True
            def translate():
                from core import translation_notes,chapter_translation_context
                from story_terms import resolve
                terms,notes,_=resolve(context['folder'])
                title,prior=chapter_translation_context(context["folder"],index=context["index"])
                if title:notes={**(notes or {}),"chapter_title":title}
                from context_store import packet
                context_packet=packet(context['folder'],context['index'],groups,load_style()['context_mode'])
                notes={**(notes or {}),'context_packet':context_packet,'dialogue_ids':[context_packet['group_ids'][i] for i,g in enumerate(groups) if g in targets]}
                began=time.perf_counter();batches={};languages=[];summaries=[];local_terms={}
                for position,group in enumerate(targets):
                    code=group.get('language_override') or infer_source_language(group['source'],group.get('language') or hint)
                    group['language']=code;batches.setdefault(code,[]).append(position)
                for code,positions in batches.items():
                    local_terms[code]=resolve(context['folder'],language=code)[0]
                    translator,backend=self._quick_translator(code);outputs=None
                    batch=[targets[i] for i in positions]
                    batch_notes={**notes,'dialogue_ids':[notes['dialogue_ids'][i] for i in positions]}
                    fallback_indices=[]
                    if backend=='gpu':
                        from gpu_runtime import GPUError
                        try:outputs=translator.translate_many([g['source'] for g in batch],cancel,local_terms[code],prior=prior,notes=batch_notes)
                        except GPUError as exc:logging.warning('Chapter re-translation GPU failed: %s',exc)
                        if outputs is None or any(o is None for o in outputs):
                            from core import CPUTranslator
                            fallback_indices=[i for i,o in enumerate(outputs or [None]*len(batch)) if o is None]
                            fallback=CPUTranslator(code)
                            outputs=[o if o is not None else fallback.translate(g['source']) for o,g in zip(outputs or [None]*len(batch),batch)]
                    else:outputs=translator.translate_many_cpu([g['source'] for g in batch],cancel)
                    if len(outputs)!=len(batch):raise ValueError('Bộ dịch trả thiếu ô thoại; chưa lưu trang.')
                    stats=dict(translator.last_stats) if backend=='gpu' else {'backend':'cpu','model':'Argos / CTranslate2'}
                    if fallback_indices:stats['cpu_fallback_groups']=len(fallback_indices)
                    languages.append(code);summaries.append(stats)
                    for index,(g,o) in enumerate(zip(batch,outputs)):
                        actual='cpu' if index in fallback_indices else backend
                        g.update(translation=o,translation_backend=actual,translation_model='Argos / CTranslate2' if actual=='cpu' else stats['model'])
                        snapshot=(stats.get('context_snapshots') or {}).get(str(index))
                        if snapshot:g['context_snapshot']=snapshot
                        else:g.pop('context_snapshot',None)
                    apply_terms(batch,local_terms[code])
                from language_detection import LANGUAGE_REVISION
                context['translation_engine']={**summaries[0],'source_language':languages[0],
                    'source_languages':languages,'mixed_languages':len(languages)>1,
                    'language_revision':LANGUAGE_REVISION,'translation_seconds':round(time.perf_counter()-began,3)}
                from translation_validation import check_generated_translation,SEMANTIC_REVISION
                rejected=sum(bool(check_generated_translation(g,g['language'],local_terms[g['language']])) for g in targets)
                context['translation_engine'].update(semantic_guard_revision=SEMANTIC_REVISION,semantic_rejected_groups=rejected)
            self.quick_pool.submit(translate).result(timeout=600)
            return True
        return self._chapter_task(identity,"Dịch lại" if mode=="translate" else "Dựng lại ảnh",pages,change,cancel)
    def chapter_cancel(self):
        with self.lock:
            task=getattr(self,"chapter_task",None)
            if task:task["cancel"].set()
        return bool(task)
    BACKUP_FILES=("glossary.json","translation-style.json","last.json")
    BACKUP_DIRS=("glossaries","bookmarks","story-memory","context")
    def backup(self,destination):
        """Settings, glossaries and reading positions (not chapter images) in one zip."""
        base=self.root.parent;target=Path(destination)/("TruyenDich-saoluu-"+time.strftime("%Y%m%d-%H%M%S")+".zip");count=0
        with zipfile.ZipFile(target,"w",zipfile.ZIP_DEFLATED) as out:
            out.writestr("truyendich-backup.json",json.dumps({"version":1,"created":time.strftime("%Y-%m-%d %H:%M:%S")}))
            for name in self.BACKUP_FILES:
                if (base/name).is_file():out.write(base/name,name);count+=1
            for folder in self.BACKUP_DIRS:
                for path in sorted((base/folder).glob("*.json")) if (base/folder).is_dir() else []:out.write(path,folder+"/"+path.name);count+=1
            for folder in ('chapters','profiles'):
                for path in sorted((base/'context'/folder).glob('*.json')):
                    if re.fullmatch(r'[a-f0-9]{24,32}\.json',path.name):out.write(path,'context/'+folder+'/'+path.name);count+=1
            for path in sorted((base/'story-memory').glob('*/*.json')):
                if re.fullmatch(r'[a-f0-9]{24}',path.parent.name) and path.name in ('terms.v1.json','binding.v1.json'):
                    out.write(path,'story-memory/'+path.parent.name+'/'+path.name);count+=1
        return {"path":str(target),"files":count}
    def restore(self,path):
        base=self.root.parent;count=0
        with zipfile.ZipFile(path) as archive:
            if "truyendich-backup.json" not in archive.namelist():raise ValueError("Đây không phải tệp sao lưu của Truyện Dịch.")
            for info in archive.infolist():
                parts=info.filename.split("/")
                allowed=(len(parts)==1 and parts[0] in self.BACKUP_FILES) or (len(parts)==2 and parts[0] in self.BACKUP_DIRS and re.fullmatch(r"[\w.-]{1,80}\.json",parts[1]))
                allowed=allowed or (len(parts)==3 and parts[0]=='context' and parts[1] in ('chapters','profiles') and re.fullmatch(r'[a-f0-9]{24,32}\.json',parts[2]))
                allowed=allowed or (len(parts)==3 and parts[0]=='story-memory' and re.fullmatch(r'[a-f0-9]{24}',parts[1]) and parts[2] in ('terms.v1.json','binding.v1.json'))
                if not allowed or info.file_size>8*1024*1024:continue
                data=archive.read(info)
                try:value=json.loads(data.decode("utf-8"))
                except (UnicodeDecodeError,ValueError):continue
                if len(parts)==3 and (not isinstance(value,dict) or (parts[0]=='context' and value.get('schema_version')!=1)):continue
                (base/parts[0]).parent.mkdir(parents=True,exist_ok=True)
                if len(parts)==2:(base/parts[0]).mkdir(parents=True,exist_ok=True)
                atomic_json(base.joinpath(*parts),value);count+=1
        return {"files":count}
    def export(self,identity,destination,cbz=False,fmt=None,right_to_left=False):
        """fmt: 'folder' (JPEG files + chuong.json), 'cbz' (with ComicInfo.xml) or 'pdf'."""
        fmt=fmt or ("cbz" if cbz else "folder")
        if fmt not in ("folder","cbz","pdf"):raise ValueError("Định dạng xuất không hợp lệ.")
        folder=self.chapters[identity];manifest=copy.deepcopy(load_manifest(folder));request=uuid.uuid4().hex
        with self.lock:
            if sum(e['state'] not in ('done','error','cancelled') for e in self.exports.values())>=2:raise ValueError('Đã có hai lượt xuất. Đợi hoặc hủy một lượt trong Hàng đợi.')
            self.exports[request]={'id':request,'title':manifest['title'],'state':'queued','done':0,'total':len(manifest['pages']),'cancel':threading.Event(),'pause':threading.Event()}
            while len(self.exports)>20:
                old=next((k for k,v in self.exports.items() if v['state'] in ('done','error','cancelled')),None)
                if old is None:break
                self.exports.pop(old)
        item=self.exports[request]
        def checkpoint(completed=None):
            while item['pause'].is_set():
                if item['cancel'].wait(.05) or self.closed.is_set():raise Cancelled()
            if item['cancel'].is_set() or self.closed.is_set():raise Cancelled()
            with self.lock:
                item['state']='running'
                if completed is not None:item['done']=completed
        def work():
            try:
                checkpoint()
                name="".join(c if c.isalnum() or c in " -_" else "_" for c in manifest["title"])[:55].strip() or "Chuong"
                name+="_"+time.strftime("%Y%m%d-%H%M%S")+"_"+request[:6]
                target=Path(destination)/(name+{"cbz":".cbz","pdf":".pdf"}.get(fmt,""));pages=[];missing=[]
                for i,page in enumerate(manifest["pages"]):
                    fields=("source",) if page.get("use_original") or page.get("state")!="done" else ("translated","source")
                    choice=next(((field,chapter_file(folder,page[field])) for field in fields if page.get(field) and chapter_file(folder,page[field]).is_file()),None)
                    if choice:pages.append((i,choice[0],choice[1]))
                    else:missing.append(i+1)
                if not manifest["pages"]:raise ValueError("Chương chưa có ảnh để xuất.")
                if missing:raise ValueError("Chưa thể xuất đủ chương: thiếu ảnh gốc ở trang "+", ".join(map(str,missing[:12]))+("…" if len(missing)>12 else "")+". Hãy tải hoặc dịch tiếp rồi thử lại.")
                if fmt in ("cbz","pdf"):
                    import exporter
                    temporary=target.with_suffix(".part")
                    try:
                        if fmt=="cbz":
                            with zipfile.ZipFile(temporary,"w",zipfile.ZIP_STORED) as out:
                                for i,field,path in pages:checkpoint(i);out.write(path,f"{i+1:04}"+path.suffix.lower())
                                out.writestr("ComicInfo.xml",exporter.comic_info(manifest,len(pages),right_to_left))
                        else:exporter.write_pdf([path for i,field,path in pages],temporary,manifest.get("title") or "Truyen",checkpoint=checkpoint)
                        checkpoint(len(pages))
                        temporary.replace(target)
                    finally:temporary.unlink(missing_ok=True)
                else:
                    stage=target.with_name(target.name+'.part');stage.mkdir(parents=True,exist_ok=False)
                    exported=[]
                    for i,field,path in pages:
                        checkpoint(i)
                        filename=f"{i+1:04}_"+("tieng_viet" if field=="translated" else "anh_goc")+path.suffix.lower()
                        shutil.copy2(path,stage/filename);exported.append({"page":i+1,"file":filename,"variant":field})
                    atomic_json(stage/"chuong.json",{**manifest,"exported_pages":exported});checkpoint(len(pages));stage.rename(target)
                with self.lock:item['state']='done';item['path']=str(target)
                self.event("status",message=f"Đã xuất đủ {len(pages)} ảnh: {target}")
            except Cancelled:
                with self.lock:item['state']='cancelled'
                self.event('status',message='Đã dừng xuất. Chương gốc vẫn còn; thư mục .part nếu có là phần xuất chưa hoàn tất.')
            except Exception as exc:
                with self.lock:item['state']='error';item['error']=str(exc)
                logging.exception("Export failed");self.event("status",error=True,message=str(exc))
        self.export_pool.submit(work);return request
    def close(self):
        self.closed.set()
        with self.lock:
            if self.chapter_task:self.chapter_task['cancel'].set()
            for job in self.jobs:job["cancel"].set();job["pause"].clear()
        refresh=getattr(self,'refresh_thread',None)
        if refresh:refresh.join(timeout=4)
        self.worker.join(timeout=.4);self.pipeline.clear_engine();self.gpu.close();self.worker.join(timeout=.5);self.io.shutdown(wait=True,cancel_futures=False)
        self.download_pool.shutdown(wait=True,cancel_futures=True)
        self.source_pool.shutdown(wait=True,cancel_futures=False)
        for job in self.jobs:
            if job.get('iterator'):
                try:job['iterator'].close()
                except (ValueError,RuntimeError):pass
        for item in self.exports.values():item['cancel'].set();item['pause'].clear()
        self.export_pool.shutdown(wait=True,cancel_futures=False);self.inventory_pool.shutdown(wait=True,cancel_futures=True);self._library_index.close()
        def close_quick():
            if self.quick:self.quick.close()
        self.quick_pool.submit(close_quick);self.quick_pool.shutdown(wait=False,cancel_futures=False)
