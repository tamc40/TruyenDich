"""Local WebView2 frontend. Remote pages are parsed as data, never embedded."""
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit
from core import storage_path
from data import atomic_json, load_manifest
from display_cache import DisplayCache
from controller import Controller
from version import APP_VERSION, DATA_VERSION

STATIC_TYPES={".html":"text/html; charset=utf-8",".css":"text/css; charset=utf-8",".js":"text/javascript; charset=utf-8",".svg":"image/svg+xml",".png":"image/png",".woff2":"font/woff2",".ttf":"font/ttf",".json":"application/json"}

def migrate(legacy=None):
    if legacy is None and os.environ.get("TRUYENDICH_DATA"):return StoreLease(storage_path())
    explicit=legacy is not None
    legacy=Path(legacy) if explicit else storage_path()
    base=legacy.parent
    if not explicit:
        for prior in ('v09','v08','v07','v06','v05'):
            if (base/prior/'chapters').is_dir():legacy=base/prior/'chapters';break
    new=base/DATA_VERSION/"chapters";new.mkdir(parents=True,exist_ok=True)
    # Lock before copying, so two startups cannot migrate the same chapter.
    lease=StoreLease(new)
    try:
        marker=new.parent/"migration.json"
        if not marker.exists():
            copied=[];skipped=[]
            for folder in legacy.iterdir() if legacy.exists() else []:
                if not folder.is_dir() or folder.is_symlink() or len(folder.name)!=20 or any(c not in "0123456789abcdef" for c in folder.name):continue
                dest=new/folder.name
                if dest.exists():continue
                stage=new/(".migration_"+folder.name+"_"+uuid.uuid4().hex[:12])
                # A failed copy remains a private staging folder, never a readable chapter.
                shutil.copytree(folder,stage)
                try:load_manifest(stage)
                except (OSError,ValueError):
                    skipped.append(folder.name);logging.warning("Invalid legacy chapter retained in migration staging: %s",folder.name);continue
                stage.rename(dest);copied.append(folder.name)
            state=legacy.parent/"reader-state.json"
            if legacy.parent.name in ('v05','v06','v07','v08','v09'):
                # 0.5 has per-chapter state, rather than the old Tk bookmark.
                for name in ('last.json','glossary.json','translation-settings.json'):
                    old=legacy.parent/name
                    if old.is_file() and not (new.parent/name).exists():
                        try:
                            value=json.loads(old.read_text(encoding='utf-8'))
                            if isinstance(value,dict):atomic_json(new.parent/name,value)
                        except (OSError,ValueError):logging.warning('Could not copy prior reader setting: %s',name)
                for name in ('bookmarks','drafts'):
                    for old in (legacy.parent/name).glob('*.json'):
                        if (new.parent/name/old.name).exists():continue
                        try:
                            value=json.loads(old.read_text(encoding='utf-8'))
                            if isinstance(value,dict):atomic_json(new.parent/name/old.name,value)
                        except (OSError,ValueError):logging.warning('Could not copy prior reader state: %s',old.name)
            if state.exists():
                shutil.copy2(state,new.parent/"legacy-reader-state.json")
                try:
                    old=json.loads(state.read_text(encoding="utf-8"));identity=Path(old["chapter_folder"]).name
                    if (new/identity/"chapter.json").exists():
                        atomic_json(new.parent/"last.json",{"chapter":identity})
                        atomic_json(new.parent/"bookmarks"/(identity+".json"),{"index":old.get("index",0),"fraction":old.get("fraction",0),"zoom":"fit" if old.get("zoom")=="Vừa ngang" else old.get("zoom","100%"),"original":old.get("original",False),"sidebar":old.get("sidebar",True)})
                except (OSError,ValueError,KeyError):logging.exception("Legacy bookmark migration failed")
            atomic_json(marker,{"from":str(legacy),"copied":copied,"skipped":skipped,"legacy_untouched":True})
        os.environ["TRUYENDICH_DATA"]=str(new)
        return lease
    except Exception:lease.close();raise

class StoreLease:
    def __init__(self,root):
        import msvcrt
        profile = Path(root).parent
        profile.mkdir(parents=True, exist_ok=True)
        self.file = (profile / "writer.lock").open("a+b")
        self.file.seek(0);self.file.write(b"0");self.file.flush();self.file.seek(0)
        try:msvcrt.locking(self.file.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            self.file.close();raise RuntimeError("Bản mới đang mở trong cửa sổ khác. Hãy dùng cửa sổ đó để tránh ghi trùng dữ liệu.")
    def close(self):self.file.close()

class LocalServer:
    def __init__(self,controller):
        self.controller=controller;self.token=secrets.token_urlsafe(24)
        self.cache=DisplayCache(storage_path().parent/"web-display-cache")
        self.slots=threading.BoundedSemaphore(4)
        self.thumbnail_slots=threading.BoundedSemaphore(1)
        self.revision_lock=threading.Lock();self.latest_revision=-1
        self.webroot=(Path(sys._MEIPASS) if getattr(sys,"frozen",False) else Path(__file__).parent)/"webui"
        owner=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                serving=time.perf_counter();cache_level=None
                parts=urlsplit(self.path).path.strip("/").split("/")
                if not parts or parts[0]!=owner.token:self.send_error(404);return
                try:
                    if len(parts)==4 and parts[1]=="image":
                        path=owner.controller.images.get(parts[2])
                        if not path:self.send_error(404);return
                        priority=int(self.headers.get('X-Reader-Priority','3'))
                        revision=int(self.headers.get('X-Reader-Revision','-1'))
                        with owner.revision_lock:
                            if priority<3:owner.latest_revision=max(owner.latest_revision,revision)
                        sig=owner.cache.signature(path);tile=int(parts[3])
                        body=owner.cache.cached_bytes(sig,tile)
                        cache_level='disk' if body is not None else 'generated'
                        if body is None:
                            limiter=owner.thumbnail_slots if priority>=3 else owner.slots
                            if not limiter.acquire(timeout=3):self.send_error(503);return
                            try:
                                with owner.revision_lock:stale=priority<3 and revision<owner.latest_revision
                                if stale:self.send_error(409);return
                                result=owner.cache.native_path(sig,tile);body=result.read_bytes()
                            finally:limiter.release()
                        mime="image/jpeg" if tile<0 else "image/png"
                    else:
                        relative="/".join(parts[1:]) or "index.html"
                        path=(owner.webroot/relative).resolve()
                        mime=STATIC_TYPES.get(path.suffix.lower())
                        if not mime or not path.is_relative_to(owner.webroot.resolve()) or not path.is_file():self.send_error(404);return
                        body=path.read_bytes()
                    self.send_response(200);self.send_header("Content-Type",mime);self.send_header("Content-Length",str(len(body)))
                    self.send_header("Cache-Control","private, max-age=3600" if mime.startswith('image/') else "no-store")
                    if cache_level:
                        self.send_header('X-Display-Cache',cache_level);self.send_header('Server-Timing',f'serve;dur={(time.perf_counter()-serving)*1000:.2f}')
                    self.send_header("X-Content-Type-Options","nosniff");self.end_headers();self.wfile.write(body)
                except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError):pass
                except Exception:logging.exception("Local reader request failed");self.send_error(500)
        self.http=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        threading.Thread(target=self.http.serve_forever,name="TruyenDich-local",daemon=True).start()
        self.url=f"http://127.0.0.1:{self.http.server_port}/{self.token}/"
    def close(self):self.http.shutdown();self.http.server_close();self.cache.close()

class Api:
    def __init__(self,controller,server):self._controller=controller;self._server=server;self._window=None
    def command(self,name,payload=None):
        import webview
        payload=payload or {};c=self._controller
        try:
            if name=="init":
                c.history();last=None
                try:last=c.open(json.loads((c.root.parent/"last.json").read_text(encoding="utf-8"))["chapter"])
                except (OSError,ValueError,KeyError):pass
                return {"ok":True,"version":APP_VERSION,"base":self._server.url,"last":last,"translation":c.translation_settings()}
            if name=="poll":result=c.poll(payload.get("after",0),payload.get("wait",0))
            elif name=="open":result=c.open(payload["id"])
            elif name=='chapter_navigation':result=c.chapter_navigation(payload['id'])
            elif name=="history":result=c.history(payload.get("query",""),payload.get("offset",0))
            elif name=="backend":result=c.set_backend(payload['backend'])
            elif name=='reader_activity':result=c.reader_activity()
            elif name=='connection_check':
                from network_health import connection_check
                result=connection_check(payload.get('url'))
            elif name=='storage_inventory':result=c.storage_inventory(payload.get('refresh',False))
            elif name=='rebuild_library':result=c.rebuild_library()
            elif name=='export_control':result=c.export_control(payload['id'],payload['action'])
            elif name=="enqueue":
                urls=[u.strip() for u in payload["url"].splitlines() if u.strip()]
                result=[c.start_or_resume(url=u,language=payload.get("language","auto"),show=i==0 and payload.get("show",True)) for i,u in enumerate(urls)]
            elif name=='chapter_resume':result=c.resume_chapter(payload['id'],language=payload.get('language','auto'))
            elif name=="local":
                files=self._window.create_file_dialog(webview.FileDialog.OPEN,allow_multiple=True,file_types=("Truyện (*.jpg;*.jpeg;*.png;*.webp;*.bmp;*.cbz;*.zip;*.pdf)","Ảnh (*.jpg;*.jpeg;*.png;*.webp;*.bmp)","Tệp nén hoặc PDF (*.cbz;*.zip;*.pdf)"))
                result=c.local_import(list(files),language=payload.get("language","en")) if files else None
            elif name=="local_folder":
                folders=self._window.create_file_dialog(webview.FileDialog.FOLDER,allow_multiple=True)
                result=c.local_import(list(folders),language=payload.get("language","en")) if folders else None
            elif name=="control":result=c.control(payload["id"],payload["action"],payload.get("index"))
            elif name=="bookmark":c.save_bookmark(payload["id"],payload);result=True
            elif name=="page_original":result=c.set_page_original(payload["id"],payload["index"],payload["use_original"])
            elif name=="dialogue":result=c.dialogue(payload["id"],payload["index"])
            elif name=="draft":c.draft(payload["token"],payload["groups"]);result=True
            elif name=="save":result=c.save(payload["token"],payload["groups"])
            elif name=="export":
                destination=self._window.create_file_dialog(webview.FileDialog.FOLDER)
                result=c.export(payload["id"],destination[0],payload.get("cbz",False),payload.get("format"),payload.get("rtl") is True) if destination else None
            elif name=="fullscreen":self._window.toggle_fullscreen();result=True
            elif name=="backup":
                destination=self._window.create_file_dialog(webview.FileDialog.FOLDER)
                result=c.backup(destination[0]) if destination else None
            elif name=="restore":
                files=self._window.create_file_dialog(webview.FileDialog.OPEN,file_types=("Sao lưu Truyện Dịch (*.zip)",))
                result=c.restore(files[0]) if files else None
            elif name=="glossary_load":
                try:result=json.loads((c.root.parent/"glossary.json").read_text(encoding="utf-8"))
                except (OSError,ValueError):result={}
            elif name=="glossary_save":
                terms=payload.get("terms",{})
                if not isinstance(terms,dict) or len(terms)>1000 or not all(isinstance(k,str) and isinstance(v,str) for k,v in terms.items()):raise ValueError("Từ điển không hợp lệ.")
                c.io.submit(atomic_json,c.root.parent/"glossary.json",terms);result=True
            elif name=="glossary_list":result=c.glossary_list()
            elif name=="glossary_get":result=c.glossary_get(payload.get("id",""))
            elif name=="glossary_characters":result=c.glossary_characters(payload.get("id",""))
            elif name=="glossary_context":result=c.glossary_context(payload.get("id",""))
            elif name=="glossary_put":result=c.glossary_put(payload.get("id"),payload.get("terms",{}),payload.get("name"),payload.get("characters"),payload.get("context"))
            elif name=="glossary_delete":result=c.glossary_delete(payload.get("id",""))
            elif name=="glossary_use":result=c.glossary_use(payload.get("id",""))
            elif name=="glossary_import":
                files=self._window.create_file_dialog(webview.FileDialog.OPEN,file_types=("Bảng CSV (*.csv;*.txt)","Tất cả (*.*)"))
                result=c.glossary_import(files[0]) if files else None
            elif name=="glossary_export":
                target=self._window.create_file_dialog(webview.FileDialog.SAVE,save_filename=(payload.get("filename") or "tu-dien")+".csv",file_types=("Bảng CSV (*.csv)",))
                if isinstance(target,(list,tuple)):target=target[0] if target else None
                result=c.glossary_export(payload.get("id",""),target) if target else None
            elif name=="retranslate":result=c.retranslate(payload["token"],payload["source"],payload.get("group_index"),payload.get('language_override'))
            elif name=="suggest":result=c.suggest(payload["token"],payload["source"],payload.get("group_index"),payload.get('language_override'))
            elif name=="fonts":result=c.fonts()
            elif name=="settings_load":result=c.settings_load()
            elif name=="settings_save":result=c.settings_save(payload)
            elif name=="context_view":result=c.context_view(payload['id'],payload['index'],payload.get('group_index',0))
            elif name=='story_view':result=c.story_view(payload['id'])
            elif name=='story_bind':result=c.story_bind(payload['id'],payload.get('glossary',''),payload.get('direction','vertical'))
            elif name=='story_term_update':result=c.story_term_update(payload['id'],payload['term_id'],payload['target'],payload['status'],payload.get('revision'))
            elif name=='story_import_preview':
                files=self._window.create_file_dialog(webview.FileDialog.OPEN,file_types=('Thuật ngữ JSON (*.json)',))
                result=c.story_import_preview(payload['id'],files[0]) if files else None
            elif name=='story_import_apply':result=c.story_import_apply(payload['id'],payload['token'])
            elif name=='story_rollback':result=c.story_rollback(payload['id'],payload['history_id'],payload['revision'])
            elif name=='story_export':
                target=self._window.create_file_dialog(webview.FileDialog.SAVE,save_filename='thuat-ngu-truyen.json',file_types=('Thuật ngữ JSON (*.json)',))
                if isinstance(target,(list,tuple)):target=target[0] if target else None
                result=c.story_export(payload['id'],target) if target else None
            elif name=="context_global":result=c.context_global(payload['mode'])
            elif name=="context_save":result=c.context_save(payload['id'],payload['value'])
            elif name=="context_profile_create":result=c.context_profile_create(payload['id'],payload['name'],payload.get('note',''))
            elif name=="context_profile_get":result=c.context_profile_get(payload['id'],payload['profile_id'])
            elif name=="context_profile_update":result=c.context_profile_update(payload['id'],payload['profile_id'],payload['note'],payload['revision'])
            elif name=="models_status":result=c.models_status()
            elif name=="models_download":result=c.models_download(payload.get("model"))
            elif name=="ocr_region":result=c.ocr_region(payload["token"],payload["box"],payload.get('language_override'))
            elif name=="chapter_dialogues":result=c.chapter_dialogues(payload["id"])
            elif name=="chapter_save":result=c.chapter_save(payload["id"],payload["edits"])
            elif name=="chapter_rerun":result=c.chapter_rerun(payload["id"],payload["mode"],payload.get("indices"))
            elif name=='page_refresh':result=c.page_refresh(payload['id'],payload['index'],payload.get('language','auto'))
            elif name=='page_diagnostics':result=c.page_diagnostics(payload['id'],payload['index'])
            elif name=='page_repair_missing':result=c.page_refresh(payload['id'],payload['index'],payload.get('language','auto'),only_missing=True)
            elif name=='chapter_refresh_ocr':result=c.chapter_refresh_ocr(payload['id'],payload.get('start',0))
            elif name=="chapter_retranslate_copy":result=c.chapter_retranslate_copy(payload['id'])
            elif name=="chapter_cancel":result=c.chapter_cancel()
            elif name in ('dictionary_status','dictionary_lookup'):
                from dictionary import Dictionary
                dictionary=Dictionary()
                try:
                    result=dictionary.status() if name=='dictionary_status' else dictionary.exact(payload.get('word'),payload.get('language','en'))
                finally:dictionary.close()
            else:raise ValueError("Lệnh không được hỗ trợ.")
            return {"ok":True,"result":result}
        except Exception as exc:logging.exception("Reader command failed: %s",name);return {"ok":False,"error":str(exc)}

def run(test=None):
    import webview
    # Bound the embedded browser disk cache without touching user browser settings.
    args=os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS","")
    if "--disk-cache-size" not in args:os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"]=args+" --disk-cache-size=67108864"
    lease=migrate();controller=Controller();server=LocalServer(controller);api=Api(controller,server)
    window=webview.create_window("Truyện Dịch · "+APP_VERSION,server.url,js_api=api,width=1280,height=900,min_size=(820,540),background_color="#0b1220",text_select=True)
    api._window=window
    try:
        webview.start(test,args=(window,controller,server),gui="edgechromium",private_mode=False,storage_path=str(storage_path().parent/"webview")) if test else webview.start(gui="edgechromium",private_mode=False,storage_path=str(storage_path().parent/"webview"))
    finally:controller.close();server.close();lease.close()
