"""Versioned, source-backed context. Profiles are explicitly linked by the reader."""
import copy
import hashlib
import json
import logging
from pathlib import Path
import re
import uuid
from functools import lru_cache

from data import atomic_json, chapter_file, digest_file, folder_lock, load_groups, load_manifest, stored_page_id

SCHEMA = 1
MAX_EXCERPTS = 1500

def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

def root_for(folder):
    return Path(folder).resolve().parent.parent / 'context'

def chapter_key(folder):
    folder=Path(folder).resolve()
    identity='chapter:'+folder.name if re.fullmatch(r'[a-f0-9]{20}',folder.name) else str(folder).casefold()
    return hashlib.sha256(identity.encode()).hexdigest()[:24]

def read_json(path, default):
    try:
        result = json.loads(Path(path).read_text(encoding='utf-8'))
        return result if isinstance(result, dict) and result.get('schema_version') == SCHEMA else copy.deepcopy(default)
    except (OSError, ValueError, TypeError):
        return copy.deepcopy(default)

def settings(folder):
    defaults={'schema_version': SCHEMA, 'mode': 'inherit', 'note': '', 'profile_id': '', 'chapter_order': 0, 'roles': [], 'scene_start': 0, 'revision': ''}
    result=read_json(root_for(folder)/'chapters'/(chapter_key(folder)+'.json'),defaults)
    if result.get('mode') not in ('inherit','off','auto'):result['mode']='inherit'
    for field in ('note','profile_id','revision'):
        if not isinstance(result.get(field),str):result[field]=''
    result['note']=result['note'][:1200]
    if result['profile_id'] and not re.fullmatch(r'[a-f0-9]{32}',result['profile_id']):result['profile_id']=''
    for field in ('chapter_order','scene_start'):
        if type(result.get(field)) is not int or not 0<=result[field]<=100000:result[field]=0
    roles=result.get('roles')
    result['roles']=[r for r in roles[:500] if isinstance(r,dict) and isinstance(r.get('group_id'),str) and re.fullmatch(r'[a-f0-9]{24}',r['group_id']) and type(r.get('page_index')) is int] if isinstance(roles,list) else []
    return {**defaults,**result}

def profile_path(folder, identity):
    if not isinstance(identity, str) or not re.fullmatch(r'[a-f0-9]{32}', identity):
        raise ValueError('Hồ sơ ngữ cảnh không hợp lệ.')
    return root_for(folder) / 'profiles' / (identity + '.json')

def profiles(folder):
    result = []
    for path in (root_for(folder) / 'profiles').glob('*.json'):
        value = read_json(path, {})
        if isinstance(value.get('name'),str) and value['name'] and re.fullmatch(r'[a-f0-9]{32}', path.stem):
            result.append({'id': path.stem, 'name': value['name']})
    return sorted(result, key=lambda item: item['name'].casefold())

def save_profile(folder, name, note):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or not isinstance(note, str) or len(note) > 1200:
        raise ValueError('Tên hoặc ghi chú hồ sơ không hợp lệ.')
    identity = uuid.uuid4().hex
    atomic_json(profile_path(folder, identity), {'schema_version': SCHEMA, 'name': name.strip(), 'note': note.strip(), 'revision': uuid.uuid4().hex})
    return identity

def update_profile(folder,identity,note,expected_revision):
    path=profile_path(folder,identity)
    if not isinstance(note,str) or len(note)>1200:raise ValueError('Ghi chú hồ sơ không hợp lệ.')
    with folder_lock(path.parent):
        value=read_json(path,{})
        if not value.get('name'):raise ValueError('Hồ sơ không còn tồn tại.')
        if value.get('revision')!=expected_revision:raise ValueError('Hồ sơ đã được sửa. Mở lại để đối chiếu.')
        value['note']=note.strip();value['revision']=uuid.uuid4().hex;atomic_json(path,value)
        return value

def group_id(page_id, group, index):
    # Depends on source grouping, never on the model's Vietnamese output.
    if isinstance(group.get('region_id'),str) and re.fullmatch(r'[a-f0-9]{20,32}',group['region_id']):
        return digest([page_id,'region',group['region_id']])[:24]
    return digest([page_id, index, group.get('source', ''), group.get('rect')])[:24]

def eligible(group):
    return bool(isinstance(group.get('source'), str) and group['source'].strip() and not group.get('keep_original')
                and not group.get('context_exclude') and (not group.get('ocr_unresolved') or group.get('manual')))

def save_settings(folder, value, expected_revision=None):
    with folder_lock(folder):
        old = settings(folder)
        if expected_revision is not None and old.get('revision', '') != expected_revision:
            raise ValueError('Ngữ cảnh đã được sửa ở cửa sổ khác. Mở lại để đối chiếu.')
        mode = value.get('mode', old.get('mode', 'inherit'))
        note = value.get('note', old.get('note', ''))
        profile_id = value.get('profile_id', old.get('profile_id', ''))
        order = value.get('chapter_order', old.get('chapter_order', 0))
        scene = value.get('scene_start', old.get('scene_start', 0))
        roles = value.get('roles', old.get('roles', []))
        if mode not in ('inherit', 'off', 'auto') or not isinstance(note, str) or len(note) > 1200:
            raise ValueError('Chế độ hoặc ghi chú ngữ cảnh không hợp lệ.')
        if profile_id and not read_json(profile_path(folder, profile_id), {}).get('name'):
            raise ValueError('Không tìm thấy hồ sơ truyện đã chọn.')
        if type(order) is not int or not 0 <= order <= 100000 or type(scene) is not int or scene < 0:
            raise ValueError('Thứ tự chương hoặc điểm bắt đầu cảnh không hợp lệ.')
        if not isinstance(roles, list) or len(roles) > 500:
            raise ValueError('Danh sách xưng hô quá dài.')
        normalized = []
        for item in roles:
            if not isinstance(item, dict) or not isinstance(item.get('group_id'), str) or not re.fullmatch(r'[a-f0-9]{24}', item['group_id']):
                raise ValueError('Ô thoại xưng hô không hợp lệ.')
            if type(item.get('page_index')) is not int or item['page_index'] < 0:
                raise ValueError('Trang xưng hô không hợp lệ.')
            speaker, listener = item.get('speaker', ''), item.get('listener', '')
            choices = ('', 'tôi', 'bạn', 'mình', 'cậu', 'anh', 'chị', 'em', 'con', 'bố', 'mẹ', 'cháu', 'ông', 'bà', 'thầy', 'cô', 'sếp')
            if speaker not in choices or listener not in choices:
                raise ValueError('Cách xưng hô không hợp lệ.')
            entry={'group_id':item['group_id'],'page_index':item['page_index'],'speaker':speaker,'listener':listener}
            for field in ('speaker_id','listener_id','scene_id'):
                name=item.get(field,'')
                if not isinstance(name,str) or len(name)>80:raise ValueError('Tên nhân vật hoặc cảnh quá dài.')
                entry[field]=name.strip()
            scope=item.get('relation_scope','region')
            if scope not in ('region','scene','chapter'):raise ValueError('Phạm vi xưng hô không hợp lệ.')
            entry['relation_scope']=scope;normalized.append(entry)
        result = {'schema_version': SCHEMA, 'mode': mode, 'note': note.strip(), 'profile_id': profile_id,
                  'chapter_order': order, 'scene_start': scene, 'roles': normalized, 'revision': uuid.uuid4().hex}
        atomic_json(root_for(folder) / 'chapters' / (chapter_key(folder) + '.json'), result)
        return result

def publish(folder, manifest):
    """Derived index only. Rechecked on read; never publish a discarded worker snapshot."""
    with folder_lock(folder):
        current = load_manifest(folder)
        if digest(current) != digest(manifest):
            return False
        path = root_for(folder) / 'memory' / (chapter_key(folder) + '.json')
        old = read_json(path, {})
        old_pages = {item.get('page_id'): item for item in old.get('pages', []) if isinstance(item, dict)}
        pages = []
        for index, page in enumerate(current.get('pages', [])):
            if page.get('state') != 'done' or not page.get('details') or page.get('use_original'):
                continue
            try:
                details = chapter_file(folder, page['details'])
                revision = page.get('revision') or digest_file(details)
                identity = stored_page_id(page, folder)
                prior = old_pages.get(identity)
                if prior and prior.get('revision') == revision and prior.get('details') == page['details']:
                    record = copy.deepcopy(prior)
                    record['index'] = index
                else:
                    groups = load_groups(details)
                    record = {'page_id': identity, 'index': index, 'details': page['details'], 'revision': revision,
                              'excerpts': [{'source': g['source'], 'group_id': group_id(identity, g, i), 'source_hash': digest(g['source'])}
                                           for i, g in enumerate(groups) if eligible(g)]}
                pages.append(record)
            except (OSError, ValueError, TypeError):
                continue
        # A bounded source index, not an unverified narrative generated by a model.
        count = 0
        bounded = []
        for page in reversed(pages):
            available = MAX_EXCERPTS - count
            if available <= 0: break
            page['excerpts'] = page['excerpts'][-available:]
            count += len(page['excerpts'])
            bounded.append(page)
        atomic_json(path, {'schema_version': SCHEMA, 'chapter_id': chapter_key(folder), 'pages': list(reversed(bounded))})
        return True

def safe_publish(folder, manifest):
    try:
        from core import load_style
        config=settings(folder)
        if config.get('mode')!='auto' and load_style().get('context_mode')!='auto' and not config.get('profile_id') and not config.get('note') and not config.get('roles'):
            return
        publish(folder, manifest)
    except (OSError, ValueError, TypeError):
        logging.warning('Could not update derived context index; committed chapter remains readable.', exc_info=True)

def excerpts(folder, before_index):
    """Use only the matching committed source revision and earlier pages."""
    manifest = load_manifest(folder)
    memory = read_json(root_for(folder) / 'memory' / (chapter_key(folder) + '.json'), {})
    valid = {stored_page_id(p, folder): p for p in manifest.get('pages', [])}
    result = []
    raw_pages=memory.get('pages')
    if not isinstance(raw_pages,list):return []
    records = [r for r in raw_pages if isinstance(r,dict) and type(r.get('index')) is int and r['index'] < before_index and isinstance(r.get('excerpts'),list)]
    # Bound disk work before checking hashes, including 500-page chapters.
    count = 0
    selected = []
    for record in reversed(records):
        selected.append(record)
        count += len(record.get('excerpts', []))
        if count >= 80: break
    for record in reversed(selected):
        if type(record.get('index')) is not int or record['index'] >= before_index:
            continue
        page = valid.get(record.get('page_id'))
        if not page or page.get('state') != 'done' or page.get('use_original') or page.get('details') != record.get('details'):
            continue
        try:
            if digest_file(chapter_file(folder, page['details'])) != record.get('revision'): continue
        except (OSError, ValueError):
            continue
        for item in record.get('excerpts', []):
            if isinstance(item, dict) and isinstance(item.get('source'), str) and digest(item['source']) == item.get('source_hash'):
                result.append({**item, 'page_id': record['page_id'], 'page_index': record['index'], 'chapter_id': chapter_key(folder)})
    return result

@lru_cache(maxsize=16)
def _linked_chapters(parent,signature):
    result=[]
    for candidate in Path(parent).iterdir():
        if candidate.is_symlink() or not candidate.is_dir() or not (candidate/'chapter.json').is_file():continue
        linked=settings(candidate)
        if linked.get('profile_id') and linked.get('chapter_order',0)>0:
            result.append((linked['profile_id'],linked['chapter_order'],candidate))
    return result

def packet(folder, page_index, groups, global_mode='off'):
    """Same snapshot contract for background translation and editor suggestions."""
    config = settings(folder)
    mode = config.get('mode', 'inherit')
    mode = global_mode if mode == 'inherit' else mode
    manifest = load_manifest(folder)
    page = manifest['pages'][page_index] if 0 <= page_index < len(manifest['pages']) else {}
    identity = stored_page_id(page, folder)
    ids = [group_id(identity, group, i) for i, group in enumerate(groups)]
    # Keep reader-confirmed roles created before persistent region identities.
    roles={r['group_id']:r for r in config.get('roles',[]) if r.get('page_index')==page_index}
    for i,group in enumerate(groups):
        legacy=digest([identity,i,group.get('source',''),group.get('rect')])[:24]
        if ids[i] not in roles and legacy in roles:roles[ids[i]]={**roles[legacy],'group_id':ids[i]}
    # Reuse a confirmed directional relation only for a manually assigned pair.
    # No speaker/listener is inferred from appearance, source or translation.
    for role in roles.values():
        if not role.get('speaker_id') or not role.get('listener_id'):continue
        candidates=[r for r in config.get('roles',[]) if r.get('speaker_id')==role['speaker_id'] and r.get('listener_id')==role['listener_id']
                    and (r.get('relation_scope')=='chapter' or (r.get('relation_scope')=='scene' and r.get('scene_id') and r.get('scene_id')==role.get('scene_id')))]
        pairs={(r.get('speaker',''),r.get('listener','')) for r in candidates if r.get('speaker') or r.get('listener')}
        if len(pairs)==1:
            speaker,listener=next(iter(pairs));role['speaker']=role.get('speaker') or speaker;role['listener']=role.get('listener') or listener
    page_dialogues=[{'group_id':ids[i],'source':group.get('source',''),'scene_id':group.get('scene_id'),
                    'keep_original':bool(group.get('keep_original')),'context_exclude':bool(group.get('context_exclude')),
                    'ocr_unresolved':bool(group.get('ocr_unresolved')),'manual':bool(group.get('manual'))} for i,group in enumerate(groups)]
    notes = []
    profile_revision=''
    if config.get('note'): notes.append({'text': config['note'], 'kind': 'user_confirmed', 'scope': 'chapter'})
    if config.get('profile_id'):
        profile = read_json(profile_path(folder, config['profile_id']), {})
        profile_revision=profile.get('revision','')
        if profile.get('note'): notes.append({'text': profile['note'], 'kind': 'user_confirmed', 'scope': 'explicit_profile'})
    recent = excerpts(folder, page_index) if mode == 'auto' else []
    if mode=='auto' and not (root_for(folder)/'memory'/(chapter_key(folder)+'.json')).exists():
        safe_publish(folder,manifest)
        recent=excerpts(folder,page_index)
    recent = [item for item in recent if item['page_index'] >= config.get('scene_start', 0)]
    # Cross-chapter source memory requires an explicit profile AND known order.
    if mode == 'auto' and config.get('profile_id') and config.get('chapter_order', 0) > 0 and config.get('scene_start',0)==0:
        parent=Path(folder).resolve().parent
        config_dir=root_for(folder)/'chapters'
        signature=(parent.stat().st_mtime_ns,config_dir.stat().st_mtime_ns if config_dir.exists() else 0)
        earlier=[(order,candidate) for profile,order,candidate in _linked_chapters(str(parent),signature)
                 if candidate!=Path(folder).resolve() and profile==config['profile_id'] and 0<order<config['chapter_order']]
        # Do not choose an arbitrary chapter among duplicate explicit positions.
        unique = [(order, candidate) for order, candidate in earlier if sum(o == order for o, _ in earlier) == 1]
        for _, candidate in sorted(unique, key=lambda item: item[0])[-2:]:
            recent = excerpts(candidate, 1000000)[-30:] + recent
    return {'mode': mode, 'chapter_id': chapter_key(folder), 'page_index': page_index, 'group_ids': ids,
            'revision': config.get('revision', ''), 'profile_revision':profile_revision, 'facts': notes, 'memory': recent[-80:],
            'roles': roles,'page_dialogues':page_dialogues,
            'scene_start': config.get('scene_start', 0)}
