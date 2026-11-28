"""Requested strip first; bounded memory and disk caches."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import threading
import time
import uuid
from PIL import Image
from data import signature

class DisplayCache:
    TILE_HEIGHT=800
    def __init__(self,root,memory_limit=64*1024**2,disk_limit=512*1024**2):
        self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True)
        self.memory_limit=memory_limit;self.disk_limit=disk_limit
        self.memory=OrderedDict();self.memory_bytes=0;self.decoded=OrderedDict();self.decoded_bytes=0;self.decoded_limit=192*1024**2
        self.lock=threading.RLock();self.closed=threading.Event();self.signature_locks=OrderedDict()
        self.pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix="TruyenDich-display")
        self.maintenance=ThreadPoolExecutor(max_workers=1,thread_name_prefix="TruyenDich-cache-trim")
        self.stats={"decodes":0,"disk_hits":0,"memory_hits":0};self.last_trim=0;self.recent=OrderedDict();self.trim_future=None
    signature=staticmethod(signature)
    def submit(self,signature,width,tile):return self.pool.submit(self.get_tile,signature,width,tile)
    def _folder(self,signature):return self.root/hashlib.sha256(('lossless-strips-v2'+repr(signature)).encode()).hexdigest()[:32]
    def _signature_lock(self,signature):
        with self.lock:
            lock=self.signature_locks.get(signature)
            if lock is None:
                lock=self.signature_locks[signature]=threading.Lock()
                while len(self.signature_locks)>256:
                    old=next(iter(self.signature_locks))
                    if self.signature_locks[old].locked():self.signature_locks.move_to_end(old);break
                    self.signature_locks.pop(old)
            else:self.signature_locks.move_to_end(signature)
            return lock
    def _image(self,signature):
        # Caller holds this signature's lock, so one page is decoded once.
        with self.lock:
            if signature in self.decoded:self.decoded.move_to_end(signature);return self.decoded[signature],False
        if self.closed.is_set():raise RuntimeError("Display closed")
        with Image.open(signature[0]) as opened:
            if opened.width*opened.height>65_000_000:raise ValueError("Ảnh quá lớn để hiển thị.")
            image=opened.convert("RGB")
        amount=image.width*image.height*3
        with self.lock:
            self.stats["decodes"]+=1
            if amount>self.decoded_limit:return image,True
            self.decoded[signature]=image;self.decoded_bytes+=amount
            while self.decoded_bytes>self.decoded_limit:
                # Evicted images are released by reference count; another
                # thread may still be cropping one, so never close() here.
                _,old=self.decoded.popitem(last=False);self.decoded_bytes-=old.width*old.height*3
        return image,False
    @staticmethod
    def _save_strip(strip,path,quality):
        # Derived cache is replaceable. Keep atomic publication without the
        # durable fsync/validation required for originals and edited pages.
        temporary=path.with_name(path.name+'.'+uuid.uuid4().hex+'.part')
        try:
            if path.suffix=='.png':strip.save(temporary,format='PNG',compress_level=1)
            else:strip.save(temporary,format='JPEG',quality=quality,subsampling=0)
            temporary.replace(path)
        finally:temporary.unlink(missing_ok=True)
    def native_path(self,signature,tile):
        folder=self._folder(signature);path=folder/("preview.jpg" if tile<0 else f"{tile:04}.png")
        with self.lock:
            self.recent[folder]=time.monotonic();self.recent.move_to_end(folder)
            while len(self.recent)>512:self.recent.popitem(last=False)
        if path.exists():
            with self.lock:self.stats["disk_hits"]+=1
            return path
        with self._signature_lock(signature):
            if path.exists():
                with self.lock:self.stats["disk_hits"]+=1
                return path
            image,transient=self._image(signature)
            try:
                if tile<0:
                    width=min(360,image.width);strip=image.resize((width,max(1,round(image.height*width/image.width))),Image.Resampling.BILINEAR)
                else:
                    top=tile*self.TILE_HEIGHT
                    if top>=image.height:raise ValueError("Dải ảnh không hợp lệ.")
                    strip=image.crop((0,top,image.width,min(image.height,top+self.TILE_HEIGHT)))
                folder.mkdir(parents=True,exist_ok=True)
                try:self._save_strip(strip,path,quality=90 if tile<0 else 95)
                finally:strip.close()
            finally:
                if transient:image.close()
        with self.lock:
            if not self.closed.is_set() and time.monotonic()-self.last_trim>10 and (self.trim_future is None or self.trim_future.done()):
                self.last_trim=time.monotonic();self.trim_future=self.maintenance.submit(self._trim_disk,folder)
        return path
    def cached_bytes(self,signature,tile):
        """Only published derived files; never wait for a decoder on a hit."""
        folder=self._folder(signature)
        path=folder/("preview.jpg" if tile<0 else f"{tile:04}.png")
        try:body=path.read_bytes()
        except OSError:return None
        with self.lock:
            self.stats['disk_hits']+=1
            self.recent[folder]=time.monotonic();self.recent.move_to_end(folder)
            while len(self.recent)>512:self.recent.popitem(last=False)
        return body
    def _prepare(self,signature):
        path=self.native_path(signature,0)
        with Image.open(signature[0]) as image:meta={"width":image.width,"height":image.height,"count":(image.height+799)//800}
        return path.parent,meta
    def get_tile(self,signature,width,tile):
        key=signature,width,tile
        with self.lock:
            if key in self.memory:self.stats["memory_hits"]+=1;self.memory.move_to_end(key);return self.memory[key]
        path=self.native_path(signature,tile)
        with Image.open(path) as image:result=image.convert("RGB").resize((width,max(1,round(image.height*width/image.width))),Image.Resampling.LANCZOS)
        amount=result.width*result.height*3
        with self.lock:
            if not self.closed.is_set() and amount<=self.memory_limit and key not in self.memory:
                self.memory[key]=result;self.memory_bytes+=amount
                while self.memory_bytes>self.memory_limit:
                    _,old=self.memory.popitem(last=False);self.memory_bytes-=old.width*old.height*3
        return result
    def _trim_disk(self,keep):
        root=self.root.resolve();entries=[];size=0
        for child in root.iterdir():
            if self.closed.is_set():return
            if child.is_symlink() or not child.is_dir() or len(child.name)!=32 or any(c not in "0123456789abcdef" for c in child.name) or child.resolve().parent!=root:continue
            files=[p for p in child.iterdir() if p.is_file() and (p.name=="ready.json" or p.suffix in (".jpg",".png",".part",".tmp"))]
            count=sum(p.stat().st_size for p in files);size+=count;entries.append((max((p.stat().st_mtime for p in files),default=0),child,files,count))
        for _,child,files,count in sorted(entries):
            if size<=self.disk_limit:break
            if child==keep:continue
            with self.lock:
                if time.monotonic()-self.recent.get(child,0)<30:continue
            for file in files:file.unlink(missing_ok=True)
            try:child.rmdir()
            except OSError:pass
            size-=count
    def close(self):
        self.closed.set();self.pool.shutdown(wait=False,cancel_futures=True)
        self.maintenance.shutdown(wait=True,cancel_futures=True)
        with self.lock:
            self.memory.clear();self.memory_bytes=0
            # Active HTTP/crop calls may still hold an image reference.
            # Release cache ownership; let the last reader release its pixels.
            self.decoded.clear();self.decoded_bytes=0
