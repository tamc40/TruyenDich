"""Rebuildable metadata only. Chapter manifests remain the source of truth."""
import json
import logging
import sqlite3
import threading

class LibraryIndex:
    def __init__(self,path):
        self.lock=threading.RLock();self.connection=None
        try:
            self.connection=sqlite3.connect(path,check_same_thread=False,timeout=5)
            self.connection.execute('PRAGMA journal_mode=WAL')
            self.connection.execute('PRAGMA synchronous=NORMAL')
            self.connection.execute('CREATE TABLE IF NOT EXISTS chapters (id TEXT PRIMARY KEY, signature TEXT NOT NULL, metadata TEXT NOT NULL)')
            self.connection.commit()
        except sqlite3.Error:
            logging.exception('Library index unavailable; using chapter manifests')
            if self.connection:self.connection.close()
            self.connection=None
    def get(self,identity,signature):
        with self.lock:
            if not self.connection:return None
            try:
                row=self.connection.execute('SELECT metadata FROM chapters WHERE id=? AND signature=?',(identity,json.dumps(signature))).fetchone()
                value=json.loads(row[0]) if row else None
                required=('id','title','language','backend','version','count','done','manual_pages','outdated_pages','stamp','_first')
                return value if isinstance(value,dict) and value.get('id')==identity and all(k in value for k in required) else None
            except (sqlite3.Error,ValueError):return None
    def put(self,identity,signature,value):
        with self.lock:
            if not self.connection:return
            try:
                self.connection.execute('INSERT OR REPLACE INTO chapters VALUES (?,?,?)',(identity,json.dumps(signature),json.dumps(value,ensure_ascii=False)))
                self.connection.commit()
            except sqlite3.Error:logging.exception('Library index write failed')
    def prune(self,identities):
        with self.lock:
            if not self.connection:return
            try:
                stale=[row[0] for row in self.connection.execute('SELECT id FROM chapters') if row[0] not in identities]
                self.connection.executemany('DELETE FROM chapters WHERE id=?',[(identity,) for identity in stale]);self.connection.commit()
            except sqlite3.Error:logging.exception('Library index prune failed')
    def clear(self):
        with self.lock:
            if self.connection:self.connection.execute('DELETE FROM chapters');self.connection.commit()
    def close(self):
        with self.lock:
            if self.connection:self.connection.close();self.connection=None
