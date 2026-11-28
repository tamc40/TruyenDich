"""Validated, atomic chapter storage shared by the desktop frontends."""
from collections import OrderedDict
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
import uuid
import copy
import math
from urllib.parse import urlsplit, urlunsplit

from PIL import Image

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()
_LOCK_DEPTH = threading.local()
_VALID = OrderedDict()
_VALID_LOCK = threading.Lock()

def replace_file(temporary,path):
    # Windows readers/AV may briefly hold the destination without delete-sharing.
    # Bounded retry handles that transient lock; permanent write errors still fail.
    for attempt in range(6):
        try:Path(temporary).replace(path);return
        except PermissionError:
            if attempt==5:raise
            time.sleep(.02*(attempt+1))

@contextmanager
def folder_lock(folder):
    key = str(Path(folder).resolve())
    with _LOCKS_GUARD: lock = _LOCKS.setdefault(key, threading.RLock())
    with lock:
        depths=getattr(_LOCK_DEPTH,'value',{})
        _LOCK_DEPTH.value=depths
        if depths.get(key,0):
            depths[key]+=1
            try:yield
            finally:depths[key]-=1
            return
        directory=Path(key);directory.mkdir(parents=True,exist_ok=True)
        # A persistent one-byte lock prevents lost manifest/term updates from
        # independent worker processes. RLock + depth keeps nesting reentrant.
        with (directory/'.truyendich.lock').open('a+b') as stream:
            if not stream.tell():stream.write(b'0');stream.flush()
            stream.seek(0);deadline=time.monotonic()+10
            while True:
                try:
                    if os.name=='nt':
                        import msvcrt
                        msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
                    else:
                        import fcntl
                        fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                    break
                except (OSError,BlockingIOError):
                    if time.monotonic()>=deadline:raise TimeoutError('Dữ liệu đang được ghi ở tiến trình khác; hãy thử lại.')
                    time.sleep(.02)
            depths[key]=1
            try:yield
            finally:
                depths.pop(key,None);stream.seek(0)
                if os.name=='nt':msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
                else:fcntl.flock(stream.fileno(),fcntl.LOCK_UN)

def atomic_json(path, value):
    path = Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    if path.name=="chapter.json" and path.exists():
        try:
            raw=path.read_bytes()
            if validate_manifest(json.loads(raw.decode("utf-8")),path.parent):
                _atomic_bytes(path.with_name("chapter.previous.json"),raw)
        except (OSError,ValueError):pass
    _atomic_bytes(path,json.dumps(value,ensure_ascii=False,indent=2).encode("utf-8"))

def _atomic_bytes(path, raw):
    temporary = path.with_name(path.name+"."+uuid.uuid4().hex+".tmp")
    try:
        with temporary.open("wb") as stream:
            stream.write(raw)
            stream.flush();os.fsync(stream.fileno())
        replace_file(temporary,path)
    finally:temporary.unlink(missing_ok=True)

def atomic_image(image, path, quality=94):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+"."+uuid.uuid4().hex+".part")
    try:
        if path.suffix.lower()=='.png':image.save(temporary,format='PNG',compress_level=1)
        else:image.save(temporary,format="JPEG",quality=quality,subsampling=0)
        with temporary.open("r+b") as stream:os.fsync(stream.fileno())
        validate_image(temporary)
        replace_file(temporary,path)
    finally:temporary.unlink(missing_ok=True)

def signature(path):
    path=Path(path);stat=path.stat()
    return str(path.resolve()),stat.st_mtime_ns,stat.st_size

def digest_file(path):
    digest=hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda:stream.read(512*1024),b""):digest.update(block)
    return digest.hexdigest()

def validate_image(path):
    key=signature(path)
    with _VALID_LOCK:
        if key in _VALID:
            _VALID.move_to_end(key);return _VALID[key]
    with Image.open(path) as image:
        if image.width<1 or image.height<1 or image.width*image.height>65_000_000:
            raise ValueError("Kích thước ảnh không hợp lệ hoặc vượt giới hạn 65 triệu điểm ảnh.")
        image.load();size=image.size
    with _VALID_LOCK:
        _VALID[key]=size
        while len(_VALID)>1024:_VALID.popitem(last=False)
    return size

def chapter_file(folder, name):
    if not isinstance(name,str) or not name or Path(name).name!=name:
        raise ValueError("Tên file trong chương không hợp lệ.")
    target=(Path(folder)/name).resolve()
    if target.parent!=Path(folder).resolve():raise ValueError("File nằm ngoài thư mục chương.")
    return target

def groups_valid(groups):
    if not isinstance(groups,list) or len(groups)>5000:return False
    for group in groups:
        if not isinstance(group,dict) or not isinstance(group.get("translation"),str) or not isinstance(group.get("source"),str):return False
        rect=group.get("rect");lines=group.get("lines")
        if not isinstance(rect,list) or len(rect)!=4 or not all(isinstance(x,(int,float)) and math.isfinite(x) for x in rect):return False
        if not isinstance(group.get("line_height"),(int,float)) or not math.isfinite(group["line_height"]) or not 0<group["line_height"]<=4096 or not isinstance(lines,list):return False
        font=group.get("font_size",0)
        if not isinstance(font,(int,float)) or not math.isfinite(font) or not (font==0 or 7<=font<=200):return False
        if any(not isinstance(line,dict) or not isinstance(line.get("points"),list) or len(line["points"])<3 or any(not isinstance(p,list) or len(p)!=2 or not all(isinstance(v,(int,float)) and math.isfinite(v) for v in p) for p in line["points"]) for line in lines):return False
        area=group.get("area")
        if area and (not isinstance(area,list) or len(area)!=4 or not all(isinstance(x,(int,float)) and math.isfinite(x) for x in area) or area[2]<=area[0] or area[3]<=area[1]):return False
        if not style_valid(group):return False
        if group.get('language_override') is not None:
            from language_detection import SUPPORTED
            if group['language_override'] not in SUPPORTED:return False
    return True

def style_valid(group):
    """Optional 1.0 style fields; absent fields keep the automatic look."""
    name=group.get("font")
    if name is not None and (not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9_.\- ]{1,64}",name) or ".." in name):return False
    if group.get("align") is not None and group.get("align") not in ("left","center","right"):return False
    stroke=group.get("stroke")
    if stroke is not None and (type(stroke) is not int or not 0<=stroke<=8):return False
    colour=group.get("color")
    if colour is not None and (not isinstance(colour,str) or not re.fullmatch(r"#[0-9a-fA-F]{6}",colour)):return False
    if group.get('background') is not None and group['background'] not in ('#ffffff','#000000'):return False
    for flag in ("keep_original","manual","sfx"):
        if group.get(flag) is not None and not isinstance(group.get(flag),bool):return False
    return True

def load_groups(path):
    groups=json.loads(Path(path).read_text(encoding="utf-8"))
    if not groups_valid(groups):raise ValueError("Dữ liệu lời thoại không đúng cấu trúc.")
    return groups

def validate_manifest(data,folder):
    if not isinstance(data,dict) or not isinstance(data.get("title"),str) or not isinstance(data.get("pages"),list):
        raise ValueError("Dữ liệu chương không đúng cấu trúc.")
    for page in data["pages"]:
        if not isinstance(page,dict):raise ValueError("Dữ liệu ảnh không đúng cấu trúc.")
        if "use_original" in page and not isinstance(page["use_original"],bool):raise ValueError("Lựa chọn ảnh gốc không hợp lệ.")
        for field in ("source","translated","details"):
            if page.get(field):chapter_file(folder,page[field])
    return data

def _read_manifest(path,folder):
    # A sharing violation is not damaged JSON. In particular, restoring the
    # previous snapshot after a transient read error can undo a concurrent commit.
    for attempt in range(6):
        try:return validate_manifest(json.loads(path.read_text(encoding='utf-8')),folder)
        except OSError:
            if attempt==5:raise
            time.sleep(.01*(attempt+1))

def load_manifest(folder):
    path=Path(folder)/'chapter.json'
    try:return _read_manifest(path,folder)
    except (OSError,ValueError):
        # Serialize recovery with writers and recheck. Another process may have
        # published valid data while the first read/validation was failing.
        with folder_lock(folder):
            try:return _read_manifest(path,folder)
            except FileNotFoundError:pass
            except OSError:raise
            except ValueError:pass
            backup=path.with_name('chapter.previous.json')
            data=_read_manifest(backup,folder)
            recover_file(path,'Manifest hỏng; đã phục hồi phiên hợp lệ gần nhất.')
            atomic_json(path,data)
            return data

def stored_page_id(page,folder):
    return page.get("id") or page_id(page.get("url") or str(Path(folder)/page.get("source","unknown")))

def recover_file(path, reason):
    path=Path(path)
    if not path.exists():return None
    folder=path.parent/"recovery"/(time.strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:8])
    folder.mkdir(parents=True,exist_ok=True)
    shutil.copy2(path,folder/path.name)
    atomic_json(folder/"reason.json",{"file":path.name,"reason":reason,"time":time.time()})
    return str(folder)

def natural_key(value):
    return tuple((1,int(part)) if part.isdigit() else (0,part.casefold()) for part in re.split(r"(\d+)",str(value)))

def canonical_url(value):
    parts=urlsplit(value)
    return urlunsplit((parts.scheme.lower(),parts.netloc.lower(),parts.path,parts.query,""))

def page_id(item):
    if isinstance(item,dict) and item.get("kind")=="jmcomic":
        identity="jm:"+str(item.get("aid"))+":"+str(item.get("filename"))
    elif isinstance(item,dict) and item.get("kind")=="ehentai":
        identity="eh:"+canonical_url(item["viewer"])
    elif isinstance(item,dict):identity=json.dumps(item,sort_keys=True,ensure_ascii=False)
    else:
        identity=canonical_url(item) if str(item).startswith(("http://","https://")) else str(Path(item).resolve())
    return hashlib.sha256(identity.encode()).hexdigest()[:20]

class Superseded(RuntimeError):pass

def commit_page(folder, page,expected_session=None,publish_context=True):
    with folder_lock(folder):
        manifest=load_manifest(folder)
        if expected_session and manifest.get("session")!=expected_session:raise Superseded("Phiên xử lý này đã được thay thế.")
        for index,current in enumerate(manifest["pages"]):
            if current.get("id")==page["id"]:
                # Incoming pages are full snapshots. Deleted stale fields must
                # stay deleted when the source or cached render changes.
                merged=copy.deepcopy(page)
                # A worker may finish after the reader changes this page's
                # export choice. The current choice is always authoritative.
                if "use_original" in current:merged["use_original"]=current["use_original"]
                if current.get("manual") and current.get("source")==page.get("source") and current.get("revision")!=page.get("revision"):
                    for field in ("translated","details","revision","manual","translation_hash","dialogues","state","translation_engine","completion","processed","translation_complete","warning"):
                        if field in current:merged[field]=current[field]
                manifest["pages"][index]=merged;break
        else:raise ValueError("Ảnh không còn thuộc phiên chương này.")
        atomic_json(Path(folder)/"chapter.json",manifest)
        if publish_context:
            from context_store import safe_publish
            safe_publish(folder,manifest)
            from story_terms import observe_page
            observe_page(folder,manifest,manifest['pages'][index])
    return manifest

def edit_context(folder,index):
    folder=Path(folder).resolve()
    with folder_lock(folder):
        manifest=load_manifest(folder)
        if type(index) is not int or not 0<=index<len(manifest['pages']):raise ValueError('Trang không hợp lệ.')
        page=manifest['pages'][index]
        if not page.get('source'):raise ValueError('Trang chưa tải ảnh gốc. Chờ tải xong rồi khoanh vùng.')
        details=chapter_file(folder,page['details']) if page.get('details') else None
        groups=load_groups(details) if details else []
        from core import text_box
        width,height=validate_image(chapter_file(folder,page["source"]))
        for group in groups:group["render_box"]=text_box(group,width,height)
        return {"folder":str(folder),"id":stored_page_id(page,folder),"index":int(index),
                "revision":digest_file(details) if details else None,"source":page["source"],"source_hash":digest_file(chapter_file(folder,page['source'])),"groups":groups}

def save_edit(context,groups):
    from core import render_translation
    if not groups_valid(groups):raise ValueError("Lời thoại không hợp lệ.")
    folder=Path(context["folder"]).resolve()
    with folder_lock(folder):
        manifest=load_manifest(folder)
        index=next((i for i,p in enumerate(manifest["pages"]) if stored_page_id(p,folder)==context["id"]),None)
        if index is None:raise ValueError("Ảnh nguồn đã thay đổi. Mở lại bảng sửa.")
        page=manifest["pages"][index]
        width,height=validate_image(chapter_file(folder,page["source"]))
        for group in groups:
            if group.get("area"):
                x1,y1,x2,y2=group["area"]
                if x1<0 or y1<0 or x2>width or y2>height:raise ValueError("Vùng đặt chữ phải nằm trong ảnh gốc.")
        revision=digest_file(chapter_file(folder,page['details'])) if page.get('details') else None
        if page["source"]!=context["source"] or revision!=context["revision"] or (context.get('source_hash') and digest_file(chapter_file(folder,page['source']))!=context['source_hash']):
            raise ValueError("Đã có bản sửa mới hơn. Nháp của bạn được giữ; hãy mở lại ảnh để đối chiếu.")
        groups=copy.deepcopy(groups)
        from ocr_audit import label_groups
        automatic=context.get('automatic_translation') is True
        if not automatic:
            old_by_id={g.get('region_id'):g for g in context['groups'] if g.get('region_id')}
            fields=('source','translation','rect','area','lines','line_height','font_size','font','align','stroke','color','background','keep_original','language_override')
            for position,group in enumerate(groups):
                old=old_by_id.get(group.get('region_id'))
                if old is None and not group.get('region_id') and position<len(context['groups']):old=context['groups'][position]
                changed=old is None or any(group.get(key)!=old.get(key) for key in fields)
                if old and old.get('manual'):group['manual']=True
                elif changed and group.get('translation','').strip() and group.get('translation')!=group.get('source'):
                    group['manual']=True
                elif not changed:group.pop('manual',None)
        label_groups(groups,digest_file(chapter_file(folder,page['source'])))
        with Image.open(chapter_file(folder,page["source"])) as source:rendered=render_translation(source.convert("RGB"),groups)
        token=uuid.uuid4().hex[:16];prefix="edit_"+context["id"]+"_"+token
        target=folder/(prefix+"_vi.png");details=folder/(prefix+".json")
        atomic_image(rendered,target);rendered.close();atomic_json(details,groups)
        page.update(id=context["id"],translated=target.name,translation_hash=digest_file(target),details=details.name,revision=digest_file(details),manual=bool(page.get('manual')) if automatic else True,state="done")
        if isinstance(context.get('translation_engine'),dict):page['translation_engine']=copy.deepcopy(context['translation_engine'])
        from ocr_audit import summary
        page['completion']=summary(groups,page.get('translation_engine'));page['processed']=True;page['translation_complete']=page['completion']['complete']
        atomic_json(folder/"chapter.json",manifest)
        from context_store import safe_publish
        safe_publish(folder,manifest)
        from story_terms import observe_page
        observe_page(folder,manifest,page)
        return {"folder":str(folder),"index":index,"page":copy.deepcopy(page),"groups":groups}

class CombinedCancel:
    def __init__(self,*events):self.events=events
    def is_set(self):return any(event.is_set() for event in self.events)
    def wait(self,timeout=None):
        deadline=None if timeout is None else time.monotonic()+max(0,timeout)
        while not self.is_set():
            remaining=.02 if deadline is None else min(.02,deadline-time.monotonic())
            if remaining<=0:return self.is_set()
            self.events[0].wait(remaining)
        return True

