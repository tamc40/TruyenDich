"""Turn what the reader picks on disk (images, folders, CBZ/ZIP archives, PDF files)
into ordered page images that the local pipeline already understands.

Archives and PDFs are expanded once into ``<data>/imports/<key>/<name>/`` where the
key depends on the file path, size and modification time. Re-opening the same file
reuses the expanded pages, so their signatures stay stable and finished pages are
not translated again. Page files are renamed ``0001.jpg``… in archive order, which
also makes path traversal entries in hostile archives harmless.
"""
import hashlib, json, logging, re, shutil, zipfile
from pathlib import Path

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
ARCHIVE_EXT = {".cbz", ".zip"}
PDF_EXT = {".pdf"}
SUPPORTED = IMAGE_EXT | ARCHIVE_EXT | PDF_EXT
MAX_PAGES = 3000
MAX_ENTRY = 80 * 1024 * 1024          # one decompressed image
MAX_TOTAL = 4 * 1024 * 1024 * 1024    # one archive, decompressed
PDF_WIDTH = 1800                      # rendered page width in pixels (capped)


def natural(text):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", str(text))]


def _key(path):
    stat = path.stat()
    return hashlib.sha1(f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}".encode("utf-8")).hexdigest()[:16]


def _target(path, root):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", path.stem).strip(" .") or "Truyen"
    return Path(root) / "imports" / _key(path) / name[:80]


def _cached(folder):
    marker = folder.parent / "done.json"
    try:
        pages = json.loads(marker.read_text(encoding="utf-8"))["pages"]
        files = [folder / name for name in pages]
        if files and all(f.is_file() for f in files):
            return [str(f) for f in files]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _finish(folder, names):
    if not names:
        shutil.rmtree(folder.parent, ignore_errors=True)
        raise ValueError("Không tìm thấy ảnh truyện nào trong tệp này.")
    (folder.parent / "done.json").write_text(json.dumps({"pages": names}), encoding="utf-8")
    return [str(folder / name) for name in names]


def expand_archive(path, root):
    path = Path(path)
    folder = _target(path, root)
    cached = _cached(folder)
    if cached:
        return cached
    shutil.rmtree(folder.parent, ignore_errors=True)
    folder.mkdir(parents=True)
    try:
        with zipfile.ZipFile(path) as archive:
            entries = [i for i in archive.infolist()
                       if not i.is_dir() and Path(i.filename).suffix.lower() in IMAGE_EXT
                       and not any(part.startswith((".", "__MACOSX")) for part in Path(i.filename).parts)]
            entries.sort(key=lambda i: natural(i.filename))
            if len(entries) > MAX_PAGES:
                raise ValueError(f"Tệp có quá nhiều ảnh ({len(entries)}); tối đa {MAX_PAGES}.")
            if any(i.file_size > MAX_ENTRY for i in entries) or sum(i.file_size for i in entries) > MAX_TOTAL:
                raise ValueError("Ảnh trong tệp nén quá lớn hoặc tệp nén bất thường.")
            names = []
            for number, info in enumerate(entries, 1):
                name = f"{number:04d}{Path(info.filename).suffix.lower()}"
                with archive.open(info) as source, open(folder / name, "wb") as target:
                    shutil.copyfileobj(source, target, 1024 * 1024)
                names.append(name)
    except zipfile.BadZipFile:
        shutil.rmtree(folder.parent, ignore_errors=True)
        raise ValueError("Tệp nén bị hỏng hoặc không phải ZIP/CBZ.")
    except Exception:
        shutil.rmtree(folder.parent, ignore_errors=True)
        raise
    return _finish(folder, names)


def expand_pdf(path, root, cancel=None):
    try:
        import pypdfium2 as pdfium
    except ImportError:
        raise ValueError("Bản cài này chưa có bộ đọc PDF (pypdfium2).")
    path = Path(path)
    folder = _target(path, root)
    cached = _cached(folder)
    if cached:
        return cached
    shutil.rmtree(folder.parent, ignore_errors=True)
    folder.mkdir(parents=True)
    try:
        document = pdfium.PdfDocument(str(path))
        try:
            if len(document) > MAX_PAGES:
                raise ValueError(f"PDF có quá nhiều trang ({len(document)}); tối đa {MAX_PAGES}.")
            names = []
            for number in range(len(document)):
                if cancel is not None and cancel.is_set():
                    raise ValueError("Đã huỷ nhập PDF.")
                page = document[number]
                try:
                    width, _ = page.get_size()
                    scale = max(1.0, min(4.0, PDF_WIDTH / max(1.0, width)))
                    image = page.render(scale=scale).to_pil().convert("RGB")
                finally:
                    page.close()
                name = f"{number + 1:04d}.png"
                image.save(folder / name,format='PNG',compress_level=1)
                image.close()
                names.append(name)
        finally:
            document.close()
    except ValueError:
        shutil.rmtree(folder.parent, ignore_errors=True)
        raise
    except Exception as exc:
        logging.exception("PDF import failed")
        shutil.rmtree(folder.parent, ignore_errors=True)
        raise ValueError("Không đọc được PDF này: " + (str(exc) or "lỗi không rõ"))
    return _finish(folder, names)


def folder_images(folder):
    folder = Path(folder)
    files = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXT]
    if not files:
        raise ValueError("Thư mục không có ảnh JPG/PNG/WEBP/BMP.")
    return [str(p) for p in sorted(files, key=lambda p: natural(p.name))]


def plan(files, root):
    """Split a selection into chapters: loose images form one chapter and every
    archive / PDF becomes its own chapter, in the order they were picked."""
    images, chapters = [], []
    for item in files:
        path = Path(item)
        suffix = path.suffix.lower()
        if path.is_dir():
            chapters.append(folder_images(path))
        elif suffix in IMAGE_EXT:
            images.append(str(path))
        elif suffix in ARCHIVE_EXT:
            chapters.append(expand_archive(path, root))
        elif suffix in PDF_EXT:
            chapters.append(expand_pdf(path, root))
        else:
            raise ValueError(f"Chưa hỗ trợ loại tệp {suffix or path.name}.")
    return ([images] if images else []) + chapters
