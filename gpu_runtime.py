"""Owned local Vulkan server and bounded, validated dialogue translation."""
from collections import OrderedDict
import atexit
import ctypes
import copy
from ctypes import wintypes
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import sqlite3
import subprocess
import threading
import time
import requests
from dialogue_text import normalise_ocr_dialogue

MODEL_REVISION='readability-v2'
MODEL_ID='Hy-MT2-1.8B-Q6_K-a0c709d9-'+MODEL_REVISION
MODES=('auto','gpu','cpu')
PROMPT_VERSION='hy-mt2-context-v11-figurative-evidence'
TRANSLATION_TASK='Translate the following text into Vietnamese. Note that you should only output the translated result without any additional explanation:\n\n'
PARAGRAPH_TASK='Translate the source text into Vietnamese. Preserve every clause, action, participant, name, negation and uncertainty. Do not summarize, omit a clause or add an explanation. Output only the translation:\n\n'
SPANISH_TASK='Translate the following text into Vietnamese. Preserve the original emotional and physical sensations without weakening their meaning. Output only the translated result:\n\n'

class GPUError(RuntimeError):pass

class GPUOutputError(GPUError):
    """The server answered, but this answer is unusable for these dialogues."""

class GPUSemanticError(GPUOutputError):
    """A supported source constraint was violated; allow one focused retry."""

def glossary_matches(term,text,language):
    if language=='en' and re.fullmatch(r"[A-Za-z][A-Za-z' -]*",term):
        return re.search(r'(?<![A-Za-z])'+re.escape(term)+r'(?![A-Za-z])',text,re.I) is not None
    return term.casefold() in text.casefold()

def align_explicit_relationship(source,translation,language):
    """Use only a speaker relationship stated in this very dialogue."""
    if language!='en':return translation
    source=source.replace('’',"'")
    role=re.search(r"\b(?:I am|I'm)\s+your\s+(?:(older|big|younger|little)\s+)?(brother|sister|father|mother|dad|mom)\b",source,re.I)
    if not role:return translation
    age=(role.group(1) or '').lower();person=role.group(2).lower()
    speaker=listener=None
    if person in ('father','dad'):speaker,listener='bố','con'
    elif person in ('mother','mom'):speaker,listener='mẹ','con'
    elif age in ('older','big'):speaker,listener=('anh' if person=='brother' else 'chị'),'em'
    elif age in ('younger','little'):
        speaker='em'
        elder=re.search(r"\b(?:big|older)\s+(brother|sister)\b",source[role.end():],re.I)
        if elder:listener='anh' if elder.group(1).lower()=='brother' else 'chị'
    if not speaker:return translation
    def replace(words,target,value):
        return re.sub(r'\b(?:'+words+r')\b',lambda match:target.capitalize() if match.group()[0].isupper() else target,value,flags=re.I)
    translation=replace('tôi|mình|tớ',speaker,translation)
    if listener and not re.search(r'\bfriends?\b',source,re.I):
        translation=replace('bạn|cậu',listener,translation)
    return translation

def cancelled(cancel):
    if cancel and cancel.is_set():
        from core import Cancelled
        raise Cancelled()

class _WindowsJob:
    """A crashed parent must not leave an inference server using VRAM."""
    def __init__(self,process):
        class Basic(ctypes.Structure):
            _fields_=[('process_time',ctypes.c_int64),('job_time',ctypes.c_int64),('flags',wintypes.DWORD),('min_ws',ctypes.c_size_t),('max_ws',ctypes.c_size_t),('active',wintypes.DWORD),('affinity',ctypes.c_size_t),('priority',wintypes.DWORD),('scheduling',wintypes.DWORD)]
        class IO(ctypes.Structure):
            _fields_=[(name,ctypes.c_uint64) for name in ('read_ops','write_ops','other_ops','read_bytes','write_bytes','other_bytes')]
        class Extended(ctypes.Structure):
            _fields_=[('basic',Basic),('io',IO),('process_memory',ctypes.c_size_t),('job_memory',ctypes.c_size_t),('peak_process',ctypes.c_size_t),('peak_job',ctypes.c_size_t)]
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,wintypes.LPCWSTR];kernel.CreateJobObjectW.restype=wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD];kernel.SetInformationJobObject.restype=wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes=[wintypes.HANDLE,wintypes.HANDLE];kernel.AssignProcessToJobObject.restype=wintypes.BOOL
        kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
        self.kernel=kernel;self.handle=kernel.CreateJobObjectW(None,None)
        if not self.handle:raise ctypes.WinError(ctypes.get_last_error())
        info=Extended();info.basic.flags=0x2000
        if not kernel.SetInformationJobObject(self.handle,9,ctypes.byref(info),ctypes.sizeof(info)) or not kernel.AssignProcessToJobObject(self.handle,wintypes.HANDLE(int(process._handle))):
            error=ctypes.get_last_error();self.close();raise ctypes.WinError(error)
    def close(self):
        if self.handle:self.kernel.CloseHandle(self.handle);self.handle=None

def asset_status():
    from core import assets_path
    root=assets_path()/'gpu'
    identifiers=[MODEL_ID]
    try:
        manifest=json.loads((root/'manifest.json').read_text(encoding='utf-8'))
        identifiers=[Path(manifest['model_file']).stem+'-'+manifest['model_commit'][:8]+'-'+MODEL_REVISION,manifest['model_repo']+'@'+manifest['model_commit'][:8]+'-'+MODEL_REVISION]
        model=root/manifest['model_file'];executable=root/manifest['runtime_exe']
        if not model.is_file() or model.stat().st_size!=manifest['model_size'] or not executable.is_file():raise ValueError('Thiếu hoặc tải chưa đủ mô hình GPU.')
        return {'available':True,'model':manifest['label'],'model_id':MODEL_ID,'current_model_ids':identifiers}
    except (OSError,ValueError,KeyError,TypeError):return {'available':False,'model':'Chưa có mô hình GPU','model_id':MODEL_ID,'current_model_ids':identifiers}

_ASSET_CACHE=[0.,None]
def cached_asset_status():
    if _ASSET_CACHE[1] is None or time.monotonic()-_ASSET_CACHE[0]>5:_ASSET_CACHE[:]=[time.monotonic(),asset_status()]
    return dict(_ASSET_CACHE[1])

class GPUManager:
    def __init__(self,log_root,on_status=None):
        self.log_root=Path(log_root);self.on_status=on_status or (lambda text:None)
        self.process=None;self.job=None;self.log=None;self.key=None;self.port=None
        self.lock=threading.RLock();self.verified=None;self.state='idle';self.message='GPU chưa được tải';self.stats={}
        self.closed=threading.Event()
        self.session=requests.Session();self.session.trust_env=False;atexit.register(self.close)
    def notify(self,text):self.message=text;self.on_status(text)
    def status(self):
        # Plain attribute reads: startup holds self.lock while the model loads.
        return {**cached_asset_status(),'state':self.state,'message':self.message,**dict(self.stats)}
    def _verify(self,cancel):
        from core import assets_path
        root=assets_path()/'gpu'
        try:manifest=json.loads((root/'manifest.json').read_text(encoding='utf-8'))
        except (OSError,ValueError) as exc:raise GPUError('Thiếu bộ dịch GPU. Dùng bản cài đầy đủ hoặc chọn CPU.') from exc
        expected={**manifest['runtime_files'],manifest['model_file']:manifest['model_sha256']}
        signatures=[]
        for name in expected:
            path=root/name
            if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):raise GPUError('Thiếu tập tin của bộ dịch GPU.')
            stat=path.stat();signatures.append((name,stat.st_size,stat.st_mtime_ns))
        if signatures!=self.verified:
            self.notify('Đang kiểm tra mô hình GPU…')
            for name,digest in expected.items():
                hash_=hashlib.sha256()
                with (root/name).open('rb') as stream:
                    for chunk in iter(lambda:stream.read(4*1024*1024),b''):
                        cancelled(cancel);hash_.update(chunk)
                if hash_.hexdigest()!=digest:raise GPUError('Mô hình hoặc bộ chạy GPU bị hỏng; cần cài lại bản đầy đủ.')
            self.verified=signatures
        return root,manifest
    def ensure_started(self,cancel=None,gpu_layers=99,parallel_slots=1):
        # Called only by the background job worker. status() never waits for loading.
        cancelled(cancel)
        cancelled(self.closed)
        if parallel_slots not in (1,2):raise ValueError('Unsupported experimental parallel slot count')
        if self.process and self.process.poll() is None and self.state=='ready' and getattr(self,'parallel_slots',1)==parallel_slots:return self.configuration()
        self.parallel_slots=parallel_slots
        self.stop();self.state='loading';started=time.perf_counter()
        try:
            root,manifest=self._verify(cancel)
            cancelled(cancel);cancelled(self.closed)
            with socket.socket() as listener:listener.bind(('127.0.0.1',0));self.port=listener.getsockname()[1]
            self.key=secrets.token_urlsafe(32);self.log_root.mkdir(parents=True,exist_ok=True)
            self.log_path=self.log_root/'gpu-server.log';self.log=self.log_path.open('wb')
            args=[str(root/manifest['runtime_exe']),'-m',str(root/manifest['model_file']),'-ngl',str(gpu_layers),'-c',str(4096*parallel_slots),'-b','512','-ub','256','-np',str(parallel_slots),'-t','2','-tb','4','-fa','on','--host','127.0.0.1','--port',str(self.port),'--api-key',self.key,'--no-webui','--jinja','--fit','off','--timeout','90','--log-verbosity','4']
            self.model_label=manifest['label'];self.model_identity=manifest['model_repo']+'@'+manifest['model_commit'][:8]+'-'+MODEL_REVISION
            self.notify('Đang tải '+self.model_label+' vào GPU…')
            self.process=subprocess.Popen(args,cwd=str((root/manifest['runtime_exe']).parent),stdin=subprocess.DEVNULL,stdout=self.log,stderr=self.log,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
            if os.name=='nt':self.job=_WindowsJob(self.process)
            deadline=time.monotonic()+120
            while time.monotonic()<deadline:
                cancelled(cancel);cancelled(self.closed)
                if self.process.poll() is not None:raise GPUError('Bộ chạy GPU không khởi động được; xem gpu-server.log.')
                try:
                    response=self.session.get(f'http://127.0.0.1:{self.port}/health',headers={'Authorization':'Bearer '+self.key},timeout=.4)
                    if response.status_code==200:break
                except requests.RequestException:pass
                if cancel:cancel.wait(.1)
                else:time.sleep(.1)
            else:raise GPUError('Tải mô hình GPU quá thời gian chờ.')
            log=self.log_path.read_text(encoding='utf-8',errors='replace')
            offload=re.search(r'offloaded (\d+)/(\d+) layers to GPU',log)
            if gpu_layers and (not offload or int(offload[1])==0):raise GPUError('Bộ chạy chưa dùng GPU; chuyển về CPU.')
            name=re.search(r'using device Vulkan\d+ \((.+?)\)',log) or re.search(r'ggml_vulkan: 0 = (.+?) \|',log)
            self.stats={'server_pid':self.process.pid,'gpu':name[1] if name else ('Vulkan' if gpu_layers else 'CPU benchmark'),'offloaded_layers':int(offload[1]) if offload else 0,'total_layers':int(offload[2]) if offload else 0,'load_seconds':round(time.perf_counter()-started,3)}
            buffers=[(kind,float(amount)) for kind,amount in re.findall(r'Vulkan\d+\s+(model|KV|compute) buffer size\s*=\s*([\d.]+) MiB',log)]
            self.stats.update(gpu_allocated_mib=round(sum(amount for _,amount in buffers),2),gpu_buffers_mib=dict(buffers),parallel_slots=parallel_slots)
            self.state='ready';self.notify('GPU sẵn sàng · '+self.stats['gpu'])
            return self.configuration()
        except Exception:
            self.stop();self.state='error';self.message='GPU chưa sẵn sàng; dùng CPU dự phòng.';raise
    def configuration(self):return {'endpoint':f'http://127.0.0.1:{self.port}','key':self.key,'model_id':self.model_identity,'label':self.model_label}
    def stop(self):
        process=self.process;self.process=None
        if self.job:self.job.close();self.job=None
        if process:
            try:
                if process.poll() is None:process.terminate()
                process.wait(timeout=3)
            except (OSError,subprocess.TimeoutExpired):
                try:process.kill();process.wait(timeout=2)
                except (OSError,subprocess.TimeoutExpired):pass
        if self.log:self.log.close();self.log=None
        self.key=None;self.port=None;self.stats={};self.state='idle';self.message='GPU chưa được tải'
    def close(self):self.closed.set();self.stop();self.session.close()

def validate_result(content,count):
    try:value=json.loads(content)
    except (ValueError,TypeError) as exc:raise GPUOutputError('GPU trả kết quả sai định dạng.') from exc
    items=value.get('translations') if isinstance(value,dict) else None
    if not isinstance(items,list) or len(items)!=count:raise GPUOutputError('GPU trả thiếu lời thoại.')
    result={}
    for index,item in enumerate(items):
        # Compact arrays avoid generating an id/text object for each bubble.
        # Old object-shaped cache entries and test fixtures remain readable.
        if isinstance(item,str):identity=index;text=item
        elif isinstance(item,dict):identity=item.get('id');text=item.get('text')
        else:raise GPUOutputError('GPU trả lời thoại không hợp lệ.')
        if type(identity) is not int or not 0<=identity<count or identity in result:raise GPUOutputError('GPU trả trùng hoặc sai thứ tự lời thoại.')
        if not isinstance(text,str) or not text.strip() or len(text)>10000 or '<think>' in text:raise GPUOutputError('Bản dịch GPU không hợp lệ.')
        result[identity]=text.strip()
    return [result[i] for i in range(count)]

class GPUTranslator:
    def __init__(self,configuration,language,cache_path=None):
        endpoint=configuration['endpoint']
        if not re.fullmatch(r'http://127\.0\.0\.1:\d{1,5}',endpoint):raise GPUError('Địa chỉ bộ dịch GPU không hợp lệ.')
        self.configuration=configuration;self.language=language;self.session=requests.Session();self.session.trust_env=False
        self.cache=OrderedDict();self.cache_path=Path(cache_path) if cache_path else None;self.last_stats={}
        self.token_cache=OrderedDict()
        self.single_user_template=None
        self.context_retry_counts=OrderedDict()
        self._connections=[];self._connection_local=threading.local();self._connection_guard=threading.Lock();self._writes=0
        from dictionary import Dictionary
        self.dictionary=Dictionary()
    def _request(self,payload,cancel):
        if getattr(self,'on_request',None):self.on_request()
        import http.client
        from urllib.parse import urlsplit
        parts=urlsplit(self.configuration['endpoint'])
        connection=http.client.HTTPConnection(parts.hostname,parts.port,timeout=95)
        body=json.dumps(payload,ensure_ascii=False).encode('utf-8')
        result=queue.Queue(maxsize=1)
        def fetch():
            try:
                connection.request('POST','/v1/chat/completions',body=body,headers={'Authorization':'Bearer '+self.configuration['key'],'Content-Type':'application/json'})
                response=connection.getresponse();data=response.read()
                if 400<=response.status<500:raise GPUOutputError(f'GPU từ chối yêu cầu (HTTP {response.status}).')
                if response.status!=200:raise GPUError(f'GPU lỗi HTTP {response.status}.')
                result.put((True,json.loads(data)))
            except Exception as exc:result.put((False,exc))
        def abort():
            # Closing the socket makes llama-server stop generating this answer,
            # so cancelling no longer requires unloading the model.
            try:
                if connection.sock:connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError:pass
            connection.close()
        thread=threading.Thread(target=fetch,name='TruyenDich-GPU-request',daemon=True);thread.start();deadline=time.monotonic()+95
        try:
            while time.monotonic()<deadline:
                if cancel and cancel.is_set():abort();cancelled(cancel)
                try:ok,value=result.get(timeout=.05)
                except queue.Empty:continue
                cancelled(cancel)
                if not ok:
                    if isinstance(value,GPUError):raise value
                    raise GPUError('GPU mất kết nối hoặc dịch quá lâu.') from value
                return value
            abort();raise GPUError('GPU dịch quá thời gian chờ.')
        finally:connection.close()
    def _database(self):
        connection=getattr(self._connection_local,'value',None)
        if connection is None:
            self.cache_path.parent.mkdir(parents=True,exist_ok=True)
            connection=sqlite3.connect(self.cache_path,timeout=.2,check_same_thread=False)
            connection.execute('CREATE TABLE IF NOT EXISTS translations (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            connection.commit();self._connection_local.value=connection
            with self._connection_guard:self._connections.append(connection)
        return connection
    def _remember(self,key,value):
        self.cache[key]=value;self.cache.move_to_end(key)
        while len(self.cache)>500:self.cache.popitem(last=False)
    def _cached(self,key):
        if key in self.cache:self.cache.move_to_end(key);return self.cache[key]
        if self.cache_path:
            try:
                row=self._database().execute('SELECT value FROM translations WHERE key=?',(key,)).fetchone()
                if row:
                    value=json.loads(row[0]);self._remember(key,value);return value
            except (OSError,ValueError,sqlite3.Error):logging.warning('GPU translation cache unavailable')
        return None
    def _store(self,key,value):
        self._remember(key,value)
        if self.cache_path:
            try:
                with self._database() as connection:
                    connection.execute('INSERT OR REPLACE INTO translations VALUES (?,?)',(key,json.dumps(value,ensure_ascii=False)))
                    self._writes+=1
                    if self._writes==1 or self._writes%64==0:
                        connection.execute('DELETE FROM translations WHERE rowid IN (SELECT rowid FROM translations ORDER BY rowid DESC LIMIT -1 OFFSET 10000)')
            except (OSError,sqlite3.Error):logging.warning('GPU translation cache save failed')
    def _new_stats(self):
        self.last_stats={'backend':'gpu','model':self.configuration['label'],'model_id':self.configuration['model_id'],'requests':0,'cache_hits':0,'retries':0,'translation_seconds':0.,'prompt_tokens':0,'completion_tokens':0,'prompt_seconds':0.,'generation_seconds':0.,'dictionary_references':0,'dictionary_context_clues':0,'dictionary_identity':self.dictionary.status()['identity']}
    def _payload_user(self,chunk,terms,context,notes,following=None):
        selected={k:v for k,v in terms.items() if isinstance(k,str) and k and isinstance(v,str) and any(glossary_matches(k,text,self.language) for text in chunk)}
        selected=dict(list(selected.items())[:20])
        notes=notes or {}
        scene_note=notes.get('story_context') if isinstance(notes.get('story_context'),str) else ''
        scene_note=' '.join([scene_note,*selected.values()])[:1000]
        dictionary_tick=time.perf_counter()
        automatic=(notes.get('context_packet') or {}).get('mode')=='auto'
        evidence=[{'source':item.get('source','')} for item in context] if automatic else context
        references,clues=self.dictionary.contextual_references(chunk,self.language,prior=evidence,following=following,story_context=scene_note)
        self.last_stats['dictionary_seconds']=self.last_stats.get('dictionary_seconds',0)+time.perf_counter()-dictionary_tick
        self.last_stats['dictionary_references']+=len(references)
        self.last_stats['dictionary_context_clues']+=len(clues)
        if self.dictionary.warning:self.last_stats['dictionary_warning']=self.dictionary.warning
        user={'source_language':{'en':'English','es':'Spanish','fr':'French','de':'German','it':'Italian','pt':'Portuguese','zh':'Simplified Chinese','zt':'Traditional Chinese','ja':'Japanese','ko':'Korean'}[self.language],'target_language':'Vietnamese (Tiếng Việt)','glossary':selected,'dictionary_reference':references,'context':context,'dialogues':[{'id':i,'text':text} for i,text in enumerate(chunk)]}
        if clues:user['scene_dictionary_clues']=clues
        if following:user['following_dialogues']=[text if automatic else text[:180] for text in following[:3] if isinstance(text,str) and text.strip()]
        if isinstance(notes.get('characters'),list):
            scene=' '.join([*chunk,*(item.get('source','') for item in context),*(following or [])]).casefold()
            characters=[item[:180] for item in notes['characters'] if isinstance(item,str) and item.strip()]
            matching=[item for item in characters if item.split(':',1)[0].strip().casefold() in scene]
            others=[item for item in characters if item not in matching]
            if characters:user['characters']=[*matching,*others][:12]
        if isinstance(notes.get('story_context'),str) and notes['story_context'].strip():user['story_context']=notes['story_context'].strip()[:800]
        if isinstance(notes.get('chapter_title'),str) and notes['chapter_title'].strip():user['chapter_title']=notes['chapter_title'].strip()[:160]
        if notes.get('style'):user['style']=notes['style']
        if isinstance(notes.get('context_packet'),dict):user['context_packet']=notes['context_packet']
        from translation_validation import source_constraints
        constraints=source_constraints(chunk[0],self.language,references)
        if '동생' in selected:
            constraints=[c for c in constraints if c['kind']!='unspecified_sibling_gender']
        if constraints:user['source_constraints']=constraints
        return user
    def _short_address(self,user):
        source=user['dialogues'][0]['text']
        return self.language=='en' and bool(re.fullmatch(r'miss[.!?,…\s]*',source,re.I)) and any(re.match(r'\s*(?:she\b|her\b|you\b|please\b)',text,re.I) for text in user.get('following_dialogues') or []) and not any(glossary_matches(word,source,'en') for word in user.get('glossary') or {})

    def _instruction(self,user):
        """Only compact context; the translation task is in the final user turn."""
        parts=[]
        if self.language in ('es','fr','de','it','pt'):
            name={'es':'Spanish','fr':'French','de':'German','it':'Italian','pt':'Portuguese'}[self.language]
            parts.append(f'Source language: {name}. Preserve the source meaning and negation.')
        for field,label,limit in (('story_context','Story',240),('style','Style',120)):
            value=user.get(field)
            if isinstance(value,str) and value.strip():parts.append(label+': '+re.sub(r'\s+',' ',value).strip()[:limit])
        characters=user.get('characters') or []
        if characters:parts.append('Characters: '+'; '.join(re.sub(r'\s+',' ',item)[:100] for item in characters[:3]))
        # The 1.8B model often translates full previous/next lines as if they
        # were part of the target, so use only compact lexical clues from them.
        clues=[]
        for item in (user.get('scene_dictionary_clues') or [])[:2]:
            meanings=item.get('meanings') or []
            if meanings:clues.append(str(item.get('word',''))[:30]+' = '+str(meanings[0])[:70])
        if clues:parts.append('Nearby relationship clues: '+'; '.join(clues))
        glossary=user.get('glossary') or {}
        if glossary:parts.append('Preferred terms: '+'; '.join(str(source)[:60]+' = '+str(target)[:80] for source,target in list(glossary.items())[:5]))
        # References are advisory senses, never replacements for source text.
        source_text=user['dialogues'][0]['text']
        if self._short_address(user):
            parts.insert(0,'Word sense: Miss is a form of address to a woman here. Preferred term: Miss = Cô. This is direct address; keep the translation concise.')
        life_cost=re.search(r"\bcost(?:s|ing)?\s+(?:my|your|his|her|our|their|one['’]s|someone['’]s)\s+life\b(?!['’]|\s+(?:savings|insurance|expectancy|partner|story|style)\b)",source_text,re.I) if self.language=='en' else None
        if life_cost and not any(glossary_matches(word,life_cost.group(),'en') for word in glossary):
            hint='Phrase sense: '+life_cost.group().lower()+' = mất mạng.'
            single=re.search(r'\bone single\b',source_text,re.I)
            if single and not any(glossary_matches(word,single.group(),'en') for word in glossary):hint+=' ONE SINGLE = chỉ một (exactly one, not small).'
            hint+=' Preserve possibility and negation.'
            if re.search(r'\bcould\b',source_text,re.I):hint+=' COULD means có thể.'
            parts.insert(0,hint)
        precise=[]
        user['_ambiguous_dictionary_omitted']=[]
        for reference in user.get('dictionary_reference') or []:
            word=reference.get('word','')
            meanings=[meaning for sense in reference.get('senses',[]) for meaning in sense.get('meanings',[])]
            if not meanings or not word or word in glossary:continue
            # A useful phrase need not have seven senses. Keep alternatives
            # advisory and preserve the reference language in the real prompt.
            if user.get('source_language')=='English':
                matches=list(re.finditer(r'(?<![A-Za-z])'+re.escape(word)+r'(?![A-Za-z])',source_text,re.I))
                if source_text.upper()!=source_text and any(match.group()!=match.group().lower() and (match.start()>0 or match.group().isupper()) for match in matches):continue
            language=reference.get('gloss_language','vi')
            # Supplemental short Chinese entries often join unrelated English
            # senses (e.g. physical board vs a punishment implement). Without
            # a supported sense choice, a first-sense hint can harm translation.
            # Preserve all senses in exact lookup/diagnostics, omit that prompt hint.
            if self.language in ('zh','zt') and language=='en' and len(word)<=2 and len(meanings)>2:
                user['_ambiguous_dictionary_omitted'].append(word);continue
            precise.append(word+' ('+language+' definition): '+' / '.join(meanings[:3])[:150])
            # A long paragraph needs content words from later clauses as well.
            # All references remain within the existing prompt/token budget.
            limit=6 if self.language in ('zh','zt') and len(source_text)>40 else 3
            if len(precise)>=limit:break
        if precise:
            parts.append('Optional lexical references, choose only the sense fitting the source; do not change its negation or relationships: '+'; '.join(precise))
        # Prefer explicit user terms, then lexical evidence, then scene notes.
        # Fit complete clauses instead of chopping a reference halfway through.
        parts.sort(key=lambda p:0 if p.startswith(('Preferred terms:','Word sense:','Phrase sense:','Source language:')) else 1 if p.startswith('Optional lexical') else 2)
        prefix='Context for translating the dialogue (do not translate this context):\n'
        chosen=[]
        for part in parts:
            if len(prefix+'\n'.join([*chosen,part]))<=1200:chosen.append(part)
        result=prefix+'\n'.join(chosen) if chosen else ''
        user['_dictionary_candidates']=[{'word':r.split(' (',1)[0],'reference':r} for r in precise if r in result]
        return result
    def _payload(self,user,temperature=.7,seed=7):
        prompt_tick=time.perf_counter()
        user.pop('_context_snapshot',None)
        source=user['dialogues'][0]['text']
        context=self._instruction(user)
        task=SPANISH_TASK if self.language=='es' else TRANSLATION_TASK
        if self.language in ('zh','zt') and len(source)>40:task=PARAGRAPH_TASK
        constraints=[c for c in user.get('source_constraints',[]) if c['kind']!='double_negation']
        if user.get('_strict_semantic_retry'):constraints=user.get('source_constraints',[])
        if constraints:
            instructions='\n'.join(c['instruction'] for c in constraints)
            if self.language in ('zh','zt'):
                task='[待翻译文本]\n';task_source=source+'\n\n[翻译任务]\n'+instructions+'\n只将待翻译文本翻译成越南语，只输出译文。'
            else:
                task='[Source Text]\n';task_source=source+'\n\n[Translation Tasks]\n'+instructions+'\nTranslate only the source text to Vietnamese. Output only the translation.'
        else:task_source=source
        messages=([{'role':'system','content':context}] if context else [])+[{'role':'user','content':task+task_source}]
        packet=user.get('context_packet') or {}
        if packet.get('mode')=='auto' and (user.get('context') or user.get('following_dialogues') or packet.get('facts') or packet.get('roles') or packet.get('memory')):
            from context_engine import build_context,background_messages
            try:
                snapshot=build_context(user,context,self._token_count)
                snapshot['settings_revision']=packet.get('revision','')
                snapshot['profile_revision']=packet.get('profile_revision','')
                candidate=background_messages(snapshot['text'],source)
                if self.language=='es':
                    from context_engine import BACKGROUND_TASK
                    candidate[0]['content']=candidate[0]['content'].replace(BACKGROUND_TASK,SPANISH_TASK.strip(),1)
                if constraints:
                    candidate[-1]['content']+='\n\n[Translation Tasks]\n'+'\n'.join(c['instruction'] for c in constraints)+'\nOutput only the Vietnamese translation of the source text.'
                # Exact chat template tokens, then output reserve; never truncate the target.
                total=self._message_tokens(candidate)
                reserve=min(1200,max(128,int(len(source)*2.5)+48))
                snapshot['prompt_tokens']=total;snapshot['output_reserve']=reserve
                if snapshot['tokens']<=512 and total+reserve+32<=4096:
                    messages=candidate;user['_context_snapshot']=snapshot
                    self.last_stats['context_tokens']=self.last_stats.get('context_tokens',0)+snapshot['tokens']
                else:self.last_stats['context_warning']='Ngữ cảnh vượt ngân sách; dùng prompt gọn.'
            except (GPUError,requests.RequestException,ValueError,KeyError,TypeError):
                self.last_stats['context_warning']='Không xác minh được ngân sách token; dùng prompt gọn.'
        reserve=min(1200,max(128,int(len(source)*2.5)+48))
        if len(source)>320:
            # A paragraph must fit as a whole. Tokenization failure is a bounded
            # per-dialogue rejection; it must not silently cut the source.
            source_tokens=self._token_count(source)
            reserve=min(1600,max(256,int(source_tokens*2.8)+64))
            total=self._message_tokens(messages)
            if total+reserve+32>4096:
                messages=[{'role':'user','content':task+task_source}];user.pop('_context_snapshot',None)
                total=self._message_tokens(messages)
                self.last_stats['context_warning']='Đoạn dài vượt ngân sách cùng ngữ cảnh; bỏ tham khảo, giữ đủ câu nguồn.'
            if total+reserve+32>4096:raise GPUOutputError('Đoạn nguồn vượt ngân sách GPU; không cắt câu để dịch.')
        actual='\n'.join(message['content'] for message in messages)
        user['_dictionary_prompt']=[r for r in user.get('_dictionary_candidates',[]) if r['reference'] in actual]
        self.last_stats['dictionary_prompt_terms']=self.last_stats.get('dictionary_prompt_terms',0)+len(user['_dictionary_prompt'])
        self.last_stats['prompt_build_seconds']=self.last_stats.get('prompt_build_seconds',0)+time.perf_counter()-prompt_tick
        return {'messages':messages,
            'temperature':temperature,'top_k':20,'top_p':.6,'repeat_penalty':1.05,'seed':seed,'cache_prompt':True,
            'max_tokens':reserve}
    def _runtime_rpc(self,path,value):
        try:
            response=self.session.post(self.configuration['endpoint']+path,json=value,
                headers={'Authorization':'Bearer '+self.configuration['key']},timeout=3)
        except requests.RequestException as exc:
            raise GPUError('Mất kết nối với bộ đếm token GPU; cần dùng bộ dịch dự phòng.') from exc
        if response.status_code!=200:raise GPUOutputError('Không đọc được thông tin tokenizer GPU.')
        try:result=response.json()
        except ValueError as exc:raise GPUOutputError('Tokenizer GPU trả dữ liệu không hợp lệ.') from exc
        if not isinstance(result,dict):raise GPUOutputError('Tokenizer GPU trả dữ liệu không hợp lệ.')
        return result
    def _token_count(self,text):
        key='tokens:'+text
        if key in self.token_cache:
            self.token_cache.move_to_end(key);return self.token_cache[key]
        result=self._runtime_rpc('/tokenize',{'content':text,'add_special':False,'parse_special':True})
        tokens=result.get('tokens')
        if not isinstance(tokens,list):raise GPUOutputError('Tokenizer trả dữ liệu không hợp lệ.')
        self.token_cache[key]=len(tokens)
        while len(self.token_cache)>512:self.token_cache.popitem(last=False)
        return len(tokens)
    def _message_tokens(self,messages):
        if len(messages)==1 and messages[0].get('role')=='user':
            if self.single_user_template is None:
                marker='TD_CONTEXT_TEMPLATE_PROBE_7F94'
                template=self._runtime_rpc('/apply-template',{'messages':[{'role':'user','content':marker}]}).get('prompt')
                if not isinstance(template,str) or template.count(marker)!=1:raise GPUOutputError('Chat template không hỗ trợ tính ngân sách an toàn.')
                self.single_user_template=tuple(template.split(marker))
            prefix,suffix=self.single_user_template
            return self._token_count(prefix+messages[0]['content']+suffix)
        template=self._runtime_rpc('/apply-template',{'messages':messages}).get('prompt')
        if not isinstance(template,str):raise GPUOutputError('Không đọc được chat template.')
        return self._token_count(template)
    def _ask(self,user,count,cancel,temperature=.7,seed=7):
        if count!=1:raise ValueError('The translation model accepts one dialogue per request.')
        source=user['dialogues'][0]['text']
        payload=user.get('_request_payload') or self._payload(user,temperature,seed)
        from measurement import tick,span
        request_tick=tick()
        response=self._request(payload,cancel);self.last_stats['requests']+=1
        user.setdefault('_attempts',[]).append({'messages':copy.deepcopy(payload['messages']),'max_tokens':payload['max_tokens'],
            'dictionary_prompt':copy.deepcopy(user.get('_dictionary_prompt',[])),'finish_reason':(response.get('choices') or [{}])[0].get('finish_reason')})
        self.last_stats['dictionary_sent_terms']=self.last_stats.get('dictionary_sent_terms',0)+len(user.get('_dictionary_prompt',[]))
        self.last_stats.setdefault('request_trace',[]).append(span('gpu_request_wall',request_tick,dialogue_index=self.last_stats['requests']-1))
        usage=response.get('usage') or {};timings=response.get('timings') or {}
        for name in ('prompt_tokens','completion_tokens'):self.last_stats[name]+=usage.get(name,0) or 0
        self.last_stats['prompt_seconds']+=(timings.get('prompt_ms',0) or 0)/1000
        self.last_stats['generation_seconds']+=(timings.get('predicted_ms',0) or 0)/1000
        try:choice=response['choices'][0]
        except (KeyError,IndexError,TypeError) as exc:raise GPUOutputError('GPU trả kết quả không hợp lệ.') from exc
        if choice.get('finish_reason')!='stop':raise GPUOutputError('GPU trả bản dịch bị cắt.')
        value=choice.get('message',{}).get('content')
        if not isinstance(value,str) or not value.strip():raise GPUOutputError('GPU trả lời thoại rỗng.')
        value=value.strip()
        from translation_validation import invalid_output
        if invalid_output(source,value):raise GPUOutputError('GPU trả kết quả trống, lặp hoặc giữ nguyên đoạn nguồn.')
        from translation_validation import semantic_issue
        problem=semantic_issue(source,value,self.language,user.get('glossary'))
        if problem:
            user['_attempts'][-1].update(rejected=problem,output=value)
            raise GPUSemanticError('Cần xem lại nghĩa: '+problem)
        snapshot=user.get('_context_snapshot')
        if snapshot:
            from context_engine import obvious_leakage
            if obvious_leakage(value,source,snapshot):raise GPUOutputError('GPU chép nội dung tham khảo vào lời thoại.')
        if len(value)>max(160,len(source)*8) or any(marker in value for marker in ('[Background Information]','[Source Text]','[Translation Tasks]','[Thông tin','[Văn bản nguồn]','[Nguồn văn bản]','[Văn bản gốc]','[Texte Source]','[Texto fuente]','<think>')):
            raise GPUOutputError('GPU trả bản dịch lẫn nội dung hướng dẫn.')
        cancelled(cancel)
        return [value]
    @staticmethod
    def unusable(original,translated):
        cjk=sum('\u3040'<=char<='\u30ff' or '\u3400'<=char<='\u9fff' or '\uac00'<=char<='\ud7af' for char in translated)
        if cjk>=6 and cjk/max(1,len(translated))>.4:return 'GPU chưa dịch lời thoại sang tiếng Việt.'
        if len(original.split())>=3 and original.strip().casefold()==translated.casefold():return 'GPU trả nguyên câu gốc.'
        return None
    def _context(self,texts,outputs,start,prior,excluded=()):
        page=[{'source':texts[i],'vietnamese':outputs[i] or ''} for i in range(max(0,start-6),start) if i not in excluded]
        context=[*(prior or [])[-max(0,6-len(page)):],*page] if len(page)<6 else page
        from context_engine import source_text
        return [{k:str(v) for k,v in item.items() if k in ('source','vietnamese')} for item in context if source_text(item)]
    def _translate_range(self,texts,start,end,outputs,cancel,terms,prior,notes,following):
        self.last_stats.pop('context_retry_fallback',None)
        protected=[*terms,*(name.split(':',1)[0] for name in (notes or {}).get('characters',[]) if isinstance(name,str))]
        started=time.perf_counter()
        chunk=[normalise_ocr_dialogue(text,self.language,self.dictionary,protected) for text in texts[start:end]]
        from translation_validation import modernise_double_negation,semantic_issue
        chunk=[modernise_double_negation(text,self.language) for text in chunk]
        if self.language=='es':
            from language_detection import translation_case
            chunk=[translation_case(text,self.language,protected) for text in chunk]
        self.last_stats['normalise_seconds']=self.last_stats.get('normalise_seconds',0)+time.perf_counter()-started
        excluded=(notes or {}).get('reference_excluded',[])
        nearby=[*[texts[i] for i in range(end,min(len(texts),end+3)) if i not in excluded],*(following or [])][:3]
        user=self._payload_user(chunk,terms,self._context(texts,outputs,start,prior,excluded),notes,nearby)
        ids=(notes or {}).get('dialogue_ids') or []
        if start<len(ids):user['context_id']=ids[start]
        # Language batches skip interleaved bubbles. Use the page's actual
        # reading order when selecting references for the current region ID.
        packet=user.get('context_packet') or {};dialogue=packet.get('page_dialogues') or []
        position=next((i for i,item in enumerate(dialogue) if item.get('group_id')==user.get('context_id')),None)
        if packet.get('mode')=='auto' and position is not None:
            from context_engine import source_text
            scene=dialogue[position].get('scene_id')
            same=lambda item:not scene or item.get('scene_id')==scene
            before=[item for item in dialogue[:position] if same(item) and source_text(item)][-6:]
            after=[source_text(item) for item in dialogue[position+1:] if same(item) and source_text(item)][:3]
            user['context']=[*(prior or [])[-max(0,6-len(before)):],*before] if len(before)<6 else before
            user['following_dialogues']=after
        try:user['_request_payload']=self._payload(user)
        except GPUOutputError as exc:
            self.last_stats['group_failure']=str(exc);outputs[start:end]=[None]*len(chunk)
            self.last_stats.setdefault('translation_evidence',{})[str(start)]={'source':chunk[0],'original_source':texts[start],'output':None,'rejected':str(exc),'attempts':[]};return
        self.last_stats['preparation_seconds']=self.last_stats.get('preparation_seconds',0)+time.perf_counter()-started
        key=hashlib.sha256(json.dumps([self.configuration['model_id'],PROMPT_VERSION,'cache-request-v2',self.language,self.last_stats['dictionary_identity'],user['_request_payload']],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        started=time.perf_counter();value=self._cached(key)
        self.last_stats['cache_lookup_seconds']=self.last_stats.get('cache_lookup_seconds',0)+time.perf_counter()-started
        was_cached=value is not None
        if value is not None:
            try:
                value=validate_result(json.dumps({'translations':value}),len(chunk))
                if any(semantic_issue(o,t,self.language,terms) for o,t in zip(chunk,value)):value=None
                else:self.last_stats['cache_hits']+=1
            except GPUError:value=None
        if value is None:
            try:value=self._ask(user,len(chunk),cancel)
            except GPUOutputError as exc:
                self.last_stats['group_failure']=str(exc)
                chapter=(user.get('context_packet') or {}).get('chapter_id') or 'editor-session'
                allowed=self.context_retry_counts.get(chapter,0)<12
                if (user.get('_context_snapshot') or isinstance(exc,GPUSemanticError)) and self.last_stats['retries']<3 and allowed:
                    # One bounded retry, no neighbouring lines. Never retry transport failures here.
                    self.last_stats['retries']+=1
                    self.context_retry_counts[chapter]=self.context_retry_counts.get(chapter,0)+1
                    self.context_retry_counts.move_to_end(chapter)
                    while len(self.context_retry_counts)>16:self.context_retry_counts.popitem(last=False)
                    reduced=dict(user);reduced.pop('_request_payload',None);reduced.pop('_context_snapshot',None)
                    reduced['context_packet']={'mode':'off'}
                    if isinstance(exc,GPUSemanticError):
                        reduced['_strict_semantic_retry']=True
                        reduced['dictionary_reference']=[]
                    try:value=self._ask(reduced,len(chunk),cancel,temperature=.2 if isinstance(exc,GPUSemanticError) else .7)
                    except GPUOutputError:value=None
                    if value is not None:
                        self.last_stats['context_retry_fallback']=True
                        if isinstance(exc,GPUSemanticError):
                            self.last_stats['semantic_retry_success']=True
                            self.last_stats.pop('group_failure',None)
                else:value=None
                if len(chunk)==1 and value is None:
                    outputs[start]=None
                    self.last_stats.setdefault('translation_evidence',{})[str(start)]={'context_id':user.get('context_id'),'source':chunk[0],'original_source':texts[start],
                        'dictionary_found':user.get('dictionary_reference',[]),'dictionary_prompt':user.get('_dictionary_prompt',[]),'output':None,
                        'rejected':self.last_stats.get('group_failure'),'attempts':user.get('_attempts',[])};return
                # Retry halves: one bad bubble should not discard its neighbours.
                if value is None:
                    self.last_stats['retries']+=1;middle=start+len(chunk)//2
                    self._translate_range(texts,start,middle,outputs,cancel,terms,prior,notes,following)
                    self._translate_range(texts,middle,end,outputs,cancel,terms,prior,notes,following)
                    return
            value=[align_explicit_relationship(o,t,self.language) for o,t in zip(chunk,value)]
            if self._short_address(user) and re.fullmatch(r'\s*(?:thưa\s+)?cô\s+ấy[.!?,…\s]*',value[0],re.I):
                # The target is direct address; "ấy" was added from the
                # neighboring third-person line and is absent in the source.
                value[0]=re.sub(r'\bcô\s+ấy\b','Cô',value[0],flags=re.I)
            problems=[self.unusable(o,t) for o,t in zip(chunk,value)]
            if not any(problems) and not self.last_stats.get('context_retry_fallback'):self._store(key,[{'id':i,'text':text} for i,text in enumerate(value)])
            for index,problem in enumerate(problems):
                if problem:self.last_stats['group_failure']=problem;value[index]=None
        outputs[start:end]=value
        self.last_stats.setdefault('translation_evidence',{})[str(start)]={'context_id':user.get('context_id'),'source':chunk[0],'original_source':texts[start],
            'dictionary_found':user.get('dictionary_reference',[]),'dictionary_prompt':user.get('_dictionary_prompt',[]),
            'ambiguous_dictionary_omitted':user.get('_ambiguous_dictionary_omitted',[]),
            'source_constraints':user.get('source_constraints',[]),
            'messages':user['_request_payload']['messages'],'output':value[0],'cached':was_cached,
            'attempts':user.get('_attempts',[]),'compact_retry':bool(self.last_stats.get('context_retry_fallback'))}
        snapshot=user.get('_context_snapshot')
        if snapshot:self.last_stats.setdefault('context_snapshots',{})[str(start)]={**snapshot,'context_id':user.get('context_id'),'cached':was_cached,
            'fallback':bool(self.last_stats.get('context_retry_fallback'))}
    def translate_many(self,texts,cancel,terms=None,prior=None,notes=None,following=None):
        """Translate dialogues; unusable single answers are returned as None.

        Connection/server failures still raise GPUError so the caller can move
        the remaining work to CPU."""
        self._new_stats()
        if not texts:return []
        terms=terms or {};outputs=[None]*len(texts);started=time.perf_counter();offset=0
        while offset<len(texts):
            cancelled(cancel)
            if len(texts[offset])>600:
                from translation_validation import sentence_chunks
                try:chunks=sentence_chunks(texts[offset],self._token_count,600)
                except (GPUError,ValueError):
                    self.last_stats['group_failure']='Một câu quá dài hoặc chưa xác minh được ngân sách token; cần xem lại.';offset+=1;continue
                if len(chunks)>1:
                    pieces=[None]*len(chunks);chunk_notes=dict(notes or {})
                    previous_evidence=copy.deepcopy(self.last_stats.get('translation_evidence',{}));chunk_evidence=[]
                    ids=chunk_notes.get('dialogue_ids') or []
                    if offset<len(ids):chunk_notes['dialogue_ids']=[str(ids[offset])+':part'+str(i) for i in range(len(chunks))]
                    for i in range(len(chunks)):
                        self._translate_range(chunks,i,i+1,pieces,cancel,terms,prior,chunk_notes,following)
                        chunk_evidence.append(copy.deepcopy((self.last_stats.get('translation_evidence') or {}).get(str(i),{})))
                        if pieces[i] is None:break
                    if all(isinstance(p,str) and p.strip() for p in pieces):outputs[offset]=' '.join(p.strip() for p in pieces)
                    else:self.last_stats['group_failure']='Có câu trong đoạn dài chưa dịch được; giữ nguyên cả đoạn để xem lại.'
                    self.last_stats['translation_evidence']=previous_evidence
                    self.last_stats['translation_evidence'][str(offset)]={'source':texts[offset],'output':outputs[offset],'chunks':chunk_evidence,
                        'rejected':None if outputs[offset] else self.last_stats.get('group_failure')}
                    self.last_stats['sentence_chunks']=self.last_stats.get('sentence_chunks',0)+len(chunks);offset+=1;continue
            # Dedicated MT stays faithful on one bubble; forcing a JSON batch
            # produced omissions and even translated the metadata in practice.
            end=offset+1
            self._translate_range(texts,offset,end,outputs,cancel,terms,prior,notes,following);offset=end
        self.last_stats['translation_seconds']=round(time.perf_counter()-started,3);return outputs
    def alternatives(self,text,cancel,count=3,terms=None,prior=None,notes=None,following=None):
        """Several distinct candidate translations for one dialogue (editor)."""
        self._new_stats()
        protected=[*(terms or {}),*(name.split(':',1)[0] for name in (notes or {}).get('characters',[]) if isinstance(name,str))]
        text=normalise_ocr_dialogue(text,self.language,self.dictionary,protected)
        if self.language=='es':
            from language_detection import translation_case
            text=translation_case(text,self.language,protected)
        user=self._payload_user([text],terms or {},[{k:str(v)[:180] for k,v in item.items()} for item in (prior or [])[-6:]],notes,following)
        ids=(notes or {}).get('dialogue_ids') or []
        if ids:user['context_id']=ids[0]
        found=[]
        for attempt in range(count+2):
            if len(found)>=count:break
            try:value=self._ask(user,1,cancel,temperature=.75,seed=101+attempt*17)[0]
            except GPUOutputError:continue
            if not self.unusable(text,value) and value not in found:found.append(value)
        return found
    def close(self):
        self.session.close();self.dictionary.close()
        with self._connection_guard:
            for connection in self._connections:connection.close()
            self._connections.clear();self._connection_local=threading.local()
