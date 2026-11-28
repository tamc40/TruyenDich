"""Read-only storage accounting. Never follows nested links or deletes files."""
import os
from pathlib import Path
import sys
import time
from core import assets_path

def files(root,cancel=None):
    root=Path(root).resolve();stack=[root];skipped=[]
    while stack:
        if cancel and cancel.is_set():return
        current=stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if cancel and cancel.is_set():return
                    try:
                        attributes=getattr(entry.stat(follow_symlinks=False),'st_file_attributes',0)
                        if entry.is_symlink() or attributes & 0x400:skipped.append(entry.path);continue
                        if entry.is_dir(follow_symlinks=False):stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):yield Path(entry.path),entry.stat(follow_symlinks=False).st_size
                    except OSError:skipped.append(entry.path)
        except OSError:skipped.append(str(current))

def inventory(chapters,cancel=None):
    chapters=Path(chapters).resolve();base=chapters.parent
    rows=[]
    def row(kind,label,path,predicate=None):
        path=Path(path);amount=0;count=0
        for file,size in files(path,cancel):
            if predicate is None or predicate(file):amount+=size;count+=1
        rows.append({'kind':kind,'label':label,'path':str(path.resolve()),'bytes':amount,'files':count})
    row('original','Ảnh gốc',chapters,lambda p:p.suffix.lower() in ('.jpg','.jpeg','.png','.webp') and not p.name.startswith('render_') and not p.name.endswith('_vi.jpg'))
    row('translated','Ảnh dịch / phiên bản sửa',chapters,lambda p:p.suffix.lower() in ('.jpg','.jpeg','.png','.webp') and (p.name.startswith('render_') or p.name.endswith('_vi.jpg')))
    row('chapters','Lời thoại, manifest và tệp khác',chapters,lambda p:p.suffix.lower() not in ('.jpg','.jpeg','.png','.webp'))
    for name,label in [('web-display-cache','Cache hiển thị'),('processing-cache','Cache OCR / nền'),('gpu-cache','Cache dịch GPU'),('webview','Cache trình đọc')]:
        row('cache',label,base/name)
    # Some caches are SQLite files directly under the data folder.
    for p in [*base.glob('*cache*.sqlite*'),*base.glob('gpu-translations.sqlite3*'),*base.glob('processing.sqlite3*')]:
        if p.is_file():rows.append({'kind':'cache','label':p.name,'path':str(p.resolve()),'bytes':p.stat().st_size,'files':1})
    row('models','Mô hình GPU của bản đang chạy',assets_path()/'gpu'/'models')
    row('models','Mô hình dịch CPU đi kèm',assets_path()/'translation')
    row('dictionary','Từ điển đi kèm',assets_path()/'dictionary')
    import models
    row('models','Mô hình OCR / xóa chữ tải thêm',models.models_root())
    install=Path(sys.executable).parent if getattr(sys,'frozen',False) else Path(__file__).parent
    row('install','Bản đang chạy (bao gồm mô hình đi kèm)',install)
    if getattr(sys,'frozen',False):
        for p in install.parent.iterdir():
            if p!=install and p.is_dir() and not p.is_symlink() and not getattr(p.stat(follow_symlinks=False),'st_file_attributes',0)&0x400 and (p/'TruyenDich.exe').is_file():row('old_install','Bản cài khác — tự kiểm tra trước khi xóa',p)
    return {'rows':rows,'data_path':str(base),'created':time.strftime('%Y-%m-%d %H:%M:%S'),'note':'Dung lượng là kích thước tệp logic. Dòng mô hình nằm trong bản cài, không cộng hai lần. Không đi vào liên kết con; không xóa dữ liệu.'}
