"""Re-read a single saved page and publish only if its source/edit is unchanged."""
import copy
import threading
import uuid
from pathlib import Path
from core import Cancelled
from data import atomic_json,chapter_file,digest_file,folder_lock,load_groups,load_manifest,groups_valid,validate_image

def automatic_repair_key(page):
    """One automatic continuation per source/OCR/meaning-guard revision."""
    import hashlib
    from language_detection import LANGUAGE_REVISION
    from cjk_ocr import CJK_REVISION
    from translation_validation import SEMANTIC_REVISION
    from ocr_orientation import ENGLISH_REVISION
    from mixed_ocr import REVISION as MIXED_REVISION
    return hashlib.sha256('|'.join((page.get('source_hash',''),LANGUAGE_REVISION,CJK_REVISION,ENGLISH_REVISION,MIXED_REVISION,SEMANTIC_REVISION)).encode()).hexdigest()

def snapshot(folder,index,allow_manual=False):
    with folder_lock(folder):
        manifest=load_manifest(folder)
        if type(index) is not int or not 0<=index<len(manifest['pages']):raise ValueError('Trang không hợp lệ.')
        page=manifest['pages'][index]
        source=chapter_file(folder,page['source']);validate_image(source)
        groups=load_groups(chapter_file(folder,page['details'])) if page.get('details') else []
        if not allow_manual and (page.get('manual') or any(g.get('manual') for g in groups)):
            raise ValueError('Trang có sửa tay. Dùng “Dịch bản mới từ ảnh gốc” trong Soát lỗi để giữ bản sửa hiện tại.')
        return {'index':index,'page':copy.deepcopy(page),'session':manifest.get('session'),
                'source_hash':digest_file(source),'details_hash':digest_file(chapter_file(folder,page['details'])) if page.get('details') else None,
                'language':manifest.get('language','en'),'groups':groups}

def publish(folder,before,groups,target,stats,cancel,backup=True):
    if not groups_valid(groups):raise ValueError('OCR trả về dữ liệu không hợp lệ.')
    validate_image(target)
    details=target.with_suffix('.json');atomic_json(details,groups)
    with folder_lock(folder):
        if cancel.is_set():raise Cancelled()
        manifest=load_manifest(folder);index=before['index'];old=before['page']
        if manifest.get('session')!=before['session'] or index>=len(manifest['pages']):raise ValueError('Chương đã đổi; kết quả cũ được giữ nguyên.')
        page=manifest['pages'][index]
        keys=('id','source','details','revision','manual')
        if any(page.get(k)!=old.get(k) for k in keys) or digest_file(chapter_file(folder,page['source']))!=before['source_hash']:
            raise ValueError('Trang đã có thay đổi mới; kết quả cũ được giữ nguyên.')
        if page.get('details') and digest_file(chapter_file(folder,page['details']))!=before['details_hash']:
            raise ValueError('Lời thoại đã có thay đổi mới; kết quả cũ được giữ nguyên.')
        if backup:
            backup_file=Path(folder)/('chapter-before-refresh-'+uuid.uuid4().hex[:16]+'.json')
            atomic_json(backup_file,manifest)
        updated=copy.deepcopy(page)
        for field in ('error','warning','language_note'):updated.pop(field,None)
        updated.update(translated=target.name,details=details.name,translation_hash=digest_file(target),revision=digest_file(details),
                       dialogues=len(groups),state='done',translation_engine=copy.deepcopy(stats))
        from ocr_audit import summary
        updated['completion']=summary(groups,stats);updated['processed']=True;updated['translation_complete']=updated['completion']['complete']
        from language_detection import LANGUAGE_NAMES
        lang=stats.get('source_language')
        if lang and lang!=before['language']:updated['language_note']='Nhận chữ trong ảnh: '+LANGUAGE_NAMES.get(lang,lang)+'.'
        issues=[g for g in groups if g.get('ocr_unresolved') or g.get('layout_conflict') or g.get('low_confidence')]
        if issues:updated['warning']=f'{len(issues)} ô cần xem lại; có thể bấm Sửa để đối chiếu.'
        if stats.get('unread_text_regions'):updated['warning']=f"Còn {stats['unread_text_regions']} vùng chữ chưa đọc; có thể bấm Sửa để chọn vùng."
        manifest['pages'][index]=updated;atomic_json(Path(folder)/'chapter.json',manifest)
        from context_store import safe_publish
        safe_publish(folder,manifest)
        from story_terms import observe_page
        observe_page(folder,manifest,updated)
        return copy.deepcopy(updated)

def outdated_indices(manifest,start=0):
    """Only unattended old OCR, beginning at the reader's current position."""
    from language_detection import LANGUAGE_REVISION
    from ocr_orientation import korean_ocr_outdated,ENGLISH_REVISION
    from cjk_ocr import CJK_REVISION
    from translation_validation import SEMANTIC_REVISION
    pages=manifest['pages']
    if type(start) is not int or not 0<=start<len(pages):raise ValueError('Trang bắt đầu không hợp lệ.')
    eligible=[]
    for index,page in enumerate(pages):
        stats=page.get('translation_engine') or {}
        if page.get('state') not in ('done','source') or page.get('manual') or page.get('use_original') or 'ocr_seconds' not in stats:continue
        if page.get('state')=='source' and (not page.get('source') or not page.get('details')):continue
        languages=stats.get('source_languages') or [stats.get('source_language') or manifest.get('language')]
        cjk_old=any(lang in ('zh','zt','ja') for lang in languages) and stats.get('cjk_revision')!=CJK_REVISION
        english_old='en' in languages and 'english_revision' in stats and stats['english_revision']!=ENGLISH_REVISION
        semantic_old='semantic_guard_revision' in stats and stats['semantic_guard_revision']!=SEMANTIC_REVISION
        if stats.get('language_revision')!=LANGUAGE_REVISION or korean_ocr_outdated(stats) or cjk_old or english_old or semantic_old:eligible.append(index)
    return [i for i in eligible if i>=start]+[i for i in eligible if i<start]
