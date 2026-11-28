"""Export the exact saved page and local processing evidence, with no credentials."""
import copy
import datetime
import json
import shutil
import uuid
from pathlib import Path
from data import atomic_json,chapter_file,digest_file,folder_lock,load_groups,load_manifest

SECRET_KEYS={'key','api_key','authorization','password','access_token','endpoint'}
def redacted(value):
    if isinstance(value,dict):return {k:redacted(v) for k,v in value.items() if k.casefold() not in SECRET_KEYS}
    if isinstance(value,list):return [redacted(v) for v in value]
    return value
def export_page(folder,index,destination):
    folder=Path(folder).resolve();destination=Path(destination).resolve()
    with folder_lock(folder):
        m=load_manifest(folder)
        if type(index) is not int or not 0<=index<len(m['pages']):raise ValueError('Trang không hợp lệ.')
        page=copy.deepcopy(m['pages'][index]);groups=load_groups(chapter_file(folder,page['details'])) if page.get('details') else []
        case=destination/(folder.name+'-p'+str(index+1)+'-'+uuid.uuid4().hex[:8]);case.mkdir(parents=True)
        hashes={}
        for field in ('source','translated','details'):
            if not page.get(field):continue
            src=chapter_file(folder,page[field]);dst=case/src.name
            if field=='details' and redacted(groups)!=groups:
                atomic_json(dst,redacted(groups));hashes[field]={'file':dst.name,'sha256':digest_file(dst),'original_sha256':digest_file(src),'redacted':True}
            else:
                shutil.copy2(src,dst);hashes[field]={'file':dst.name,'sha256':digest_file(dst)}
        from version import DOCUMENT_VERSION
        from ocr_audit import ledger
        stats=page.get('translation_engine',{});audit=stats.get('coverage_ledger') or ledger(groups,[],hashes.get('source',{}).get('sha256','unknown'),stats)
        record={'schema':1,'app_version':DOCUMENT_VERSION,'exported_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),
                'data_root':str(folder.parent),'chapter_folder':str(folder),'chapter_id':folder.name,'page_index':index,
                'url':m.get('url'),'title':m['title'],'session':m.get('session'),'page':page,'hashes':hashes,'audit':audit,'groups':groups,
                'scope':'Exact saved page. Export does not run OCR or alter the chapter.'}
        atomic_json(case/'diagnostic.json',redacted(record))
        (case/'README.txt').write_text('Ca chẩn đoán cục bộ: ảnh nguồn, bản dịch đang dùng, lời thoại, phiên bản và hash.\nXuất chẩn đoán không thay dữ liệu truyện. Chỉ gửi tệp này khi bạn muốn chia sẻ ảnh và nội dung trong đó.\n',encoding='utf-8')
        return {'folder':str(case),'record':str(case/'diagnostic.json')}
