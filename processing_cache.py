"""Bounded, replaceable OCR/cleaned-patch cache; never stores edited dialogue."""
from collections import OrderedDict
import hashlib
import io
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
import atexit
from PIL import Image


def identity(paths):
    result=[]
    for path in paths:
        path=Path(path)
        try:
            stat=path.stat();result.append([path.name,stat.st_size,stat.st_mtime_ns])
        except OSError:result.append([path.name,None])
    return result


def key(kind,*parts):
    return kind+':'+hashlib.sha256(json.dumps(parts,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()


class ProcessingCache:
    def __init__(self,path):
        self.path=Path(path);self.local=threading.local();self.lock=threading.RLock()
        self.connections=[]
        self.memory=OrderedDict();self.memory_bytes=0;self.writes=0
        self.stats={'hits':0,'misses':0};self.memory_limit=24*1024**2;self.disk_limit=128*1024**2
    def _db(self):
        connection=getattr(self.local,'connection',None)
        if connection is None:
            self.path.parent.mkdir(parents=True,exist_ok=True)
            connection=sqlite3.connect(self.path,timeout=.2,check_same_thread=False)
            connection.execute('PRAGMA journal_mode=WAL');connection.execute('PRAGMA synchronous=NORMAL')
            connection.execute('CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, payload BLOB NOT NULL, stamp REAL NOT NULL)')
            connection.commit();self.local.connection=connection
            with self.lock:self.connections.append(connection)
        return connection
    def _remember(self,k,value):
        with self.lock:
            old=self.memory.pop(k,None)
            if old is not None:self.memory_bytes-=len(old)
            if len(value)<=self.memory_limit:
                self.memory[k]=value;self.memory_bytes+=len(value)
            while self.memory_bytes>self.memory_limit:
                _,old=self.memory.popitem(last=False);self.memory_bytes-=len(old)
    def get(self,k):
        with self.lock:
            value=self.memory.get(k)
            if value is not None:self.memory.move_to_end(k)
        if value is None:
            try:
                row=self._db().execute('SELECT payload FROM cache WHERE key=?',(k,)).fetchone()
                if row:value=bytes(row[0]);self._remember(k,value)
            except (OSError,sqlite3.Error):logging.warning('Processing cache read unavailable')
        with self.lock:self.stats['hits' if value is not None else 'misses']+=1
        return value
    def put(self,k,value):
        if len(value)>8*1024**2:return
        self._remember(k,value)
        try:
            with self._db() as connection:
                connection.execute('INSERT OR REPLACE INTO cache VALUES (?,?,?)',(k,value,time.time()))
                with self.lock:self.writes+=1;trim=self.writes==1 or self.writes%8==0
                if trim:
                    rows=connection.execute('SELECT key,length(payload) FROM cache ORDER BY stamp DESC').fetchall()
                    total=0;obsolete=[]
                    for index,(stored,amount) in enumerate(rows):
                        total+=amount
                        if total>self.disk_limit or index>=4000:obsolete.append((stored,))
                    connection.executemany('DELETE FROM cache WHERE key=?',obsolete)
        except (OSError,sqlite3.Error):logging.warning('Processing cache write unavailable')
    def get_json(self,k):
        value=self.get(k)
        try:return json.loads(value) if value is not None else None
        except (ValueError,TypeError):return None
    def put_json(self,k,value):
        def convert(value):
            if hasattr(value,'tolist'):return value.tolist()
            if hasattr(value,'item'):return value.item()
            raise TypeError(type(value).__name__)
        try:self.put(k,json.dumps(value,ensure_ascii=False,default=convert).encode())
        except (TypeError,ValueError):logging.warning('Processing cache data could not be encoded')
    def close(self):
        with self.lock:
            for connection in self.connections:connection.close()
            self.connections.clear();self.local=threading.local();self.memory.clear();self.memory_bytes=0


_instances={};_guard=threading.Lock()
def current():
    from core import storage_path
    path=storage_path().parent/'processing-cache.sqlite3'
    with _guard:
        if path not in _instances:_instances[path]=ProcessingCache(path)
        return _instances[path]


def close_all():
    with _guard:
        for cache in _instances.values():cache.close()
        _instances.clear()
atexit.register(close_all)


def cleaned_patch(patch,mask,function,group):
    """Exact input pixels/mask/mode: edits and overlapping boxes invalidate safely."""
    import numpy as np
    import models
    mode=(getattr(function,'__module__',''),getattr(function,'__name__',''))
    if mode not in (('inpaint','clean'),('inpaint','clean_detail'),('inpaint','clean_fast'),('core','telea_inpaint')):
        return function(patch,mask,group)
    uses_model=mode in (('inpaint','clean'),('inpaint','clean_detail'))
    model=identity([models.model_path('inpaint'),models.models_root()/'inpaint'/'verified.json']) if uses_model else []
    lines=group.get('lines',[])
    caption_hint=(bool(group.get('bubble')),bool(lines) and sum(bool(line.get('vertical')) for line in lines)>=len(lines)/2)
    from inpaint import REVISION as cleanup_revision
    k=key('clean-v3',cleanup_revision,patch.shape,hashlib.sha256(patch.tobytes()).hexdigest(),hashlib.sha256(mask.tobytes()).hexdigest(),mode,model,caption_hint)
    cache=current();stored=cache.get(k)
    if stored is not None:
        try:
            meta,png=stored.split(b'\n',1)
            with Image.open(io.BytesIO(png)) as image:
                if image.size!=(patch.shape[1],patch.shape[0]):raise ValueError('Invalid cleaned patch')
                result=np.asarray(image.convert('RGB')).copy()
            metadata=json.loads(meta)
            if not isinstance(metadata,dict) or any(name not in ('cleaner','complex_background') for name in metadata):raise ValueError('Invalid cleaned metadata')
            group.update(metadata);group['cleanup_cache_hit']=True;return result
        except (OSError,ValueError,TypeError):pass
    result=function(patch,mask,group);buffer=io.BytesIO()
    Image.fromarray(result).save(buffer,format='PNG',compress_level=1)
    meta={name:group[name] for name in ('cleaner','complex_background') if name in group}
    if (not uses_model or group.get('cleaner')) and not group.get('cleanup_fallback'):
        cache.put(k,json.dumps(meta).encode()+b'\n'+buffer.getvalue())
    group['cleanup_cache_hit']=False
    return result
