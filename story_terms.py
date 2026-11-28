"""Bounded, source-backed story terminology; no generated relationship becomes a fact."""
import copy
import hashlib
import json
import re
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from data import atomic_json, folder_lock

SCHEMA=1
MAX_TERMS=1200
ID=re.compile(r'[a-f0-9]{24}')
STOP_NAMES=set('I A An The This That These Those You Your We Our He She His Her They Their It Its Yes No Please Hello Thanks Thank Hey Miss Mister Mr Mrs Sir Madam Okay OK WHAT WHY HOW WHEN WHERE ONE TWO THREE'.casefold().split())

def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()).hexdigest()

def story_identity(url=None,files=None,explicit=None):
    if isinstance(explicit,str) and ID.fullmatch(explicit):return explicit
    if url:
        parsed=urlsplit(url);path=parsed.path.rstrip('/')
        manga=re.match(r'(/manga/[^/]+)',path)
        if manga:path=manga.group(1)
        elif '/read-hentai/' in path:
            path=re.sub(r'-chapter-\d+(?:[.-]\d+)?(?:-.*)?$','',path,flags=re.I)
        # Gallery IDs stay distinct. Similar titles never merge unrelated work.
        key=parsed.netloc.lower()+path
    elif files:key='local:'+str(Path(files[0]).resolve().parent).casefold()
    else:key='unbound'
    return digest(key)[:24]

def path_for(folder,story_id):
    if not isinstance(story_id,str) or not ID.fullmatch(story_id):raise ValueError('Hồ sơ truyện không hợp lệ.')
    from core import storage_path
    return storage_path().parent/'story-memory'/story_id/'terms.v1.json'

def read(folder,story_id):
    try:
        value=json.loads(path_for(folder,story_id).read_text(encoding='utf-8'))
        if value.get('schema_version')==SCHEMA and isinstance(value.get('terms'),list):
            value['terms']=[t for t in value['terms'][:MAX_TERMS] if isinstance(t,dict) and ID.fullmatch(str(t.get('term_id','')))
                            and isinstance(t.get('source_forms'),list) and isinstance(t.get('preferred_vi'),str)]
            value.setdefault('revision','')
            return value
    except (OSError,ValueError,AttributeError):pass
    return {'schema_version':SCHEMA,'story_id':story_id,'revision':'','terms':[]}

def _write_change(path,value,before,action):
    """Keep a recoverable snapshot before replacing reader-confirmed choices."""
    revision=uuid.uuid4().hex
    snapshot=path.parent/'history'/(revision+'.json')
    atomic_json(snapshot,before)
    value['history']=(before.get('history',[])+[{'id':revision,'action':action}])[-20:]
    value['revision']=revision
    atomic_json(path,value)
    return copy.deepcopy(value)

def import_preview(folder,story_id,document):
    from language_detection import SUPPORTED
    if not isinstance(document,dict) or document.get('schema_version')!=SCHEMA or not isinstance(document.get('terms'),list):
        raise ValueError('JSON cần schema_version: 1 và danh sách terms.')
    if len(document['terms'])>MAX_TERMS:raise ValueError('Một lần nhập tối đa 1200 thuật ngữ.')
    current=read(folder,story_id);known={t['term_id']:t for t in current['terms']};candidates={};conflicts=[]
    for item in document['terms']:
        if not isinstance(item,dict):raise ValueError('Mục từ không hợp lệ.')
        language=item.get('source_language','any');forms=item.get('source_forms');target=item.get('preferred_vi')
        if language not in (*SUPPORTED,'any'):raise ValueError('Ngôn ngữ thuật ngữ chưa được hỗ trợ.')
        if not isinstance(forms,list) or not 1<=len(forms)<=12 or any(not isinstance(s,str) or not s.strip() or len(s)>200 for s in forms):
            raise ValueError('Mỗi mục cần 1–12 dạng nguồn, tối đa 200 ký tự mỗi dạng.')
        if not isinstance(target,str) or not target.strip() or len(target)>200:raise ValueError('Cách dịch cần 1–200 ký tự.')
        forms=list(dict.fromkeys(s.strip() for s in forms));target=target.strip()
        term_id=digest([language,unicodedata.normalize('NFKC',forms[0]).casefold()])[:24]
        candidate={'term_id':term_id,'source_language':language,'source_forms':forms,'preferred_vi':target,
                   'category':'reader_term','status':'proposal','locked_by_user':False,'evidence_refs':[],
                   'conflicts':[],'origin':'reader_json'}
        old=known.get(term_id)
        # A same-language alias cannot silently override another confirmed entry.
        aliases={unicodedata.normalize('NFKC',s).casefold() for s in forms}
        overlaps=[t for t in current['terms'] if t.get('source_language') in (language,'any') and
                  aliases.intersection(unicodedata.normalize('NFKC',s).casefold() for s in t['source_forms'])]
        if any(t.get('locked_by_user') or t.get('preferred_vi')!=target for t in overlaps):
            conflicts.append({'source':forms[0],'incoming':target,'existing':[t['preferred_vi'] for t in overlaps]});continue
        if old:continue
        if term_id in candidates and candidates[term_id]['preferred_vi']!=target:raise ValueError('Tệp có hai cách dịch xung đột cho cùng mục.')
        candidates[term_id]=candidate
    if len(known)+len(candidates)>MAX_TERMS:raise ValueError('Kho truyện vượt 1200 mục; chưa nhập.')
    return {'revision':current['revision'],'terms':list(candidates.values()),'conflicts':conflicts,
            'count':len(candidates),'skipped':len(document['terms'])-len(candidates)}

def import_apply(folder,story_id,document,expected_revision):
    path=path_for(folder,story_id)
    with folder_lock(path.parent):
        before=read(folder,story_id)
        if before['revision']!=expected_revision:raise ValueError('Bộ từ đã thay đổi; xem trước tệp lại trước khi nhập.')
        preview=import_preview(folder,story_id,document)
        if not preview['terms']:return before
        value=copy.deepcopy(before);value['terms'].extend(preview['terms'])
        return _write_change(path,value,before,'Nhập JSON: '+str(len(preview['terms']))+' đề xuất')

def rollback(folder,story_id,history_id,expected_revision):
    if not isinstance(history_id,str) or not re.fullmatch(r'[a-f0-9]{32}',history_id):raise ValueError('Mốc hoàn tác không hợp lệ.')
    path=path_for(folder,story_id)
    with folder_lock(path.parent):
        current=read(folder,story_id)
        if current['revision']!=expected_revision:raise ValueError('Bộ từ đã thay đổi; mở lại trước khi hoàn tác.')
        if not any(h.get('id')==history_id for h in current.get('history',[])):raise ValueError('Không tìm thấy mốc hoàn tác.')
        previous=json.loads((path.parent/'history'/(history_id+'.json')).read_text(encoding='utf-8'))
        if previous.get('story_id')!=story_id or previous.get('schema_version')!=SCHEMA:raise ValueError('Bản sao thuộc truyện khác.')
        value=copy.deepcopy(current);value['terms']=previous['terms']
        return _write_change(path,value,current,'Hoàn tác '+history_id[:8])

def active(folder,story_id,language=None,include_auto=True):
    result={}
    for term in read(folder,story_id)['terms']:
        if term.get('status')!='confirmed' and not (include_auto and term.get('status')=='auto'):continue
        if language and term.get('source_language') not in (language,'any'):continue
        for form in term.get('source_forms',[]):
            if isinstance(form,str) and form and isinstance(term.get('preferred_vi'),str):result[form]=term['preferred_vi']
    return result

def update(folder,story_id,term_id,target,status,expected_revision=None):
    if status not in ('confirmed','rejected','proposal'):raise ValueError('Trạng thái thuật ngữ không hợp lệ.')
    if not isinstance(target,str) or not target.strip() or len(target)>200:raise ValueError('Cách dịch cần từ 1 đến 200 ký tự.')
    path=path_for(folder,story_id)
    with folder_lock(path.parent):
        value=read(folder,story_id)
        if expected_revision is not None and value['revision']!=expected_revision:raise ValueError('Bộ từ đã thay đổi; mở lại để đối chiếu.')
        before=copy.deepcopy(value);term=next((t for t in value['terms'] if t.get('term_id')==term_id),None)
        if term is None:raise ValueError('Không tìm thấy thuật ngữ.')
        term.update(preferred_vi=target.strip(),status=status,locked_by_user=status!='proposal')
        return _write_change(path,value,before,'Sửa thuật ngữ: '+term['source_forms'][0][:80])

def observe(folder,story_id,page_id,groups,confirmed_terms=None):
    """Mine only anchored names/explicit glossary pairs. Uncertain OCR is excluded.

    A recurring exact Latin proper name in source AND translation may be used
    unchanged; multi-meaning vocabulary and relationships are never auto-mined.
    """
    observations=[];confirmed_terms=confirmed_terms or {}
    for group in groups:
        if group.get('ocr_unresolved') or group.get('low_confidence') or group.get('translation_rejected') or group.get('keep_original') or group.get('unchanged_original'):continue
        source=group.get('source','');target=group.get('translation','')
        if not source or not target:continue
        names=[]
        for match in re.finditer(r'\b[A-Z][a-z]{2,}(?:[-\s][A-Z][a-z]{2,}){0,2}\b',source):
            name=match.group().strip()
            parts=name.split()
            while parts and parts[0].casefold() in STOP_NAMES:parts.pop(0)
            while parts and parts[-1].casefold() in STOP_NAMES:parts.pop()
            name=' '.join(parts)
            if not name or any(p.casefold() in STOP_NAMES for p in parts):continue
            if re.search(r'(?<!\w)'+re.escape(name)+r'(?!\w)',target):names.append((name,name,'person_name',True))
        for original,translated in confirmed_terms.items():
            if original and original in source and translated and translated in target:names.append((original,translated,'reader_term',False))
        ref={'page_id':page_id,'region_id':group.get('region_id') or digest([group.get('rect'),source])[:20],
             'source_hash':digest(source),'source':source[:500]}
        for original,translated,category,auto in names[:20]:
            language=group.get('language','en');term_id=digest([language,unicodedata.normalize('NFKC',original).casefold()])[:24]
            observations.append((term_id,original,translated,category,language,auto,ref))
    if not observations:return read(folder,story_id)
    path=path_for(folder,story_id)
    with folder_lock(path.parent):
        value=read(folder,story_id);by_id={t['term_id']:t for t in value['terms']};changed=False
        for term_id,source,target,category,language,auto,ref in observations:
            if term_id not in by_id:
                if len(by_id)>=MAX_TERMS:continue
                by_id[term_id]={'term_id':term_id,'source_language':language,'source_forms':[source],'preferred_vi':target,
                    'category':category,'status':'proposal','locked_by_user':False,'evidence_refs':[],'conflicts':[]}
                changed=True
            term=by_id[term_id]
            if term.get('locked_by_user'):continue
            if term['preferred_vi']!=target:
                if target not in term['conflicts']:term['conflicts'].append(target);term['status']='proposal';changed=True
                continue
            key=(ref['page_id'],ref['region_id'],ref['source_hash'])
            if not any((r['page_id'],r['region_id'],r['source_hash'])==key for r in term['evidence_refs']):
                term['evidence_refs']=(term['evidence_refs']+[ref])[-12:];changed=True
            occurrences={(r['page_id'],r['region_id']) for r in term['evidence_refs']}
            if auto and len(occurrences)>=2 and not term['conflicts'] and term['status']!='auto':term['status']='auto';changed=True
        if changed:
            value.update(terms=list(by_id.values()),revision=uuid.uuid4().hex);atomic_json(path,value)
        return value

def resolve(folder,manifest=None,config=None,frozen=False,language=None):
    """Same contract for job workers and the editor; series scope beats global UI selection."""
    from core import load_terms,translation_notes
    if manifest is None:
        from data import load_manifest
        manifest=load_manifest(folder)
    config=config if config is not None else manifest.get('translation_config')
    glossary=config.get('glossary','') if isinstance(config,dict) else None
    terms=copy.deepcopy(config['terms']) if isinstance(config,dict) and isinstance(config.get('terms'),dict) else load_terms(glossary)
    notes=copy.deepcopy(config['notes']) if isinstance(config,dict) and isinstance(config.get('notes'),dict) else translation_notes(glossary)
    identity=manifest.get('story_id') or story_identity(manifest.get('url'),manifest.get('images') if not manifest.get('url') else None)
    if frozen and isinstance(config,dict) and 'story_terms' in config:
        auto={form:t['preferred_vi'] for t in read(folder,identity)['terms'] if t.get('status')=='auto' and (not language or t.get('source_language') in (language,'any')) for form in t['source_forms']}
        bound=config.get('story_terms_by_language',{}).get(language,config['story_terms']) if language else config['story_terms']
        terms={**auto,**terms,**bound}
    else:terms.update(active(folder,identity,language))
    return terms,notes or {},identity

def capture(url=None,files=None,story_id=None,glossary=None):
    """Freeze reader choices for a job; another open story cannot change them."""
    from core import load_style,load_terms,translation_notes
    identity=story_identity(url,files,story_id);style=load_style()
    binding=path_for(None,identity).with_name('binding.v1.json')
    try:bound=json.loads(binding.read_text(encoding='utf-8'))
    except (OSError,ValueError):bound={}
    if glossary is None:glossary=bound.get('glossary',style.get('glossary',''))
    config={'glossary':glossary,'terms':load_terms(glossary),'notes':translation_notes(glossary) or {},
            'story_terms':active(None,identity,include_auto=False),'story_terms_revision':read(None,identity)['revision'],
            'context_mode':bound.get('context_mode',style.get('context_mode','off')),
            'reading_direction':bound.get('reading_direction','vertical')}
    from language_detection import SUPPORTED
    config['story_terms_by_language']={code:active(None,identity,code,include_auto=False) for code in SUPPORTED}
    config['revision']=digest(config)
    return identity,config

def bind(folder,story_id,glossary,context_mode='auto',reading_direction='vertical'):
    from core import GLOSSARY_ID
    if glossary and (not isinstance(glossary,str) or not GLOSSARY_ID.fullmatch(glossary)):raise ValueError('Bộ từ không hợp lệ.')
    if context_mode not in ('off','auto') or reading_direction not in ('vertical','ltr','rtl'):raise ValueError('Thiết lập truyện không hợp lệ.')
    path=path_for(folder,story_id).with_name('binding.v1.json')
    with folder_lock(path.parent):
        atomic_json(path,{'glossary':glossary,'context_mode':context_mode,'reading_direction':reading_direction,'revision':uuid.uuid4().hex})

def observe_page(folder,manifest,page):
    """Only index a durable, revision-verified page. This index is replaceable."""
    import logging
    from data import chapter_file,digest_file,load_groups
    if page.get('state')!='done' or not page.get('details') or page.get('use_original'):return
    try:
        path=chapter_file(folder,page['details'])
        if page.get('revision') and digest_file(path)!=page['revision']:return
        identity=manifest.get('story_id') or story_identity(manifest.get('url'),manifest.get('images'))
        observe(folder,identity,page.get('id') or page.get('source') or digest(str(path)),load_groups(path),(manifest.get('translation_config') or {}).get('terms'))
    except (OSError,ValueError,KeyError,TypeError):logging.exception('Story term index unavailable; saved page remains valid')
