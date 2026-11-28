"""Chapter export helpers: a small PDF writer that embeds page JPEGs as-is
(no re-compression, low memory) and ComicInfo.xml metadata for CBZ readers
(Komga, Kavita, Tachiyomi/Mihon, CDisplayEx…)."""
import zlib
from pathlib import Path
from xml.sax.saxutils import escape
from PIL import Image

MAX_POINTS = 14400  # largest page side most PDF readers accept (200 inches)


def _jpeg(path):
    """Return bytes, dimensions, colour space and the matching PDF filter."""
    with Image.open(path) as image:
        width, height = image.size
        if image.format == "JPEG" and image.mode in ("RGB", "L"):
            return Path(path).read_bytes(), width, height, "/DeviceRGB" if image.mode == "RGB" else "/DeviceGray", '/DCTDecode'
        return zlib.compress(image.convert('RGB').tobytes(),1),width,height,'/DeviceRGB','/FlateDecode'


def write_pdf(paths, target, title="Truyen",checkpoint=None):
    """Write one page per image. Pages keep the image aspect ratio; very tall
    webtoon strips are scaled so no side exceeds the PDF size limit."""
    target = Path(target)
    offsets, count = [], len(paths)
    # Object numbers: 1 catalog, 2 pages, 3 info, then 3 objects per page.
    page_ids = [4 + 3 * i for i in range(count)]
    with open(target, "wb") as out:
        def obj(number, body):
            while len(offsets) < number:
                offsets.append(0)
            offsets[number - 1] = out.tell()
            out.write(f"{number} 0 obj\n".encode())
            out.write(body if isinstance(body, bytes) else body.encode("latin-1"))
            out.write(b"\nendobj\n")

        out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        obj(1, "<< /Type /Catalog /Pages 2 0 R >>")
        obj(2, "<< /Type /Pages /Count %d /Kids [%s] >>" % (count, " ".join(f"{n} 0 R" for n in page_ids)))
        safe_title = title.encode("utf-16-be")
        obj(3, b"<< /Producer (Truyen Dich) /Title <feff" + safe_title.hex().encode() + b"> >>")
        for i, path in enumerate(paths):
            if checkpoint:checkpoint(i)
            data, width, height, space, encoding = _jpeg(path)
            scale = min(0.75, MAX_POINTS / max(width, height))  # 0.75 pt per px = 96 dpi
            w, h = width * scale, height * scale
            number = page_ids[i]
            obj(number, f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w:.2f} {h:.2f}] "
                        f"/Resources << /XObject << /Im0 {number + 1} 0 R >> >> /Contents {number + 2} 0 R >>")
            obj(number + 1, f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} /ColorSpace {space} "
                            f"/BitsPerComponent 8 /Filter {encoding} /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream")
            content = f"q {w:.2f} 0 0 {h:.2f} 0 0 cm /Im0 Do Q".encode()
            obj(number + 2, f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream")
        start = out.tell()
        out.write(f"xref\n0 {len(offsets) + 1}\n0000000000 65535 f \n".encode())
        for offset in offsets:
            out.write(f"{offset:010d} 00000 n \n".encode())
        out.write(f"trailer\n<< /Size {len(offsets) + 1} /Root 1 0 R /Info 3 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    return target


def comic_info(manifest, pages, right_to_left=False):
    """ComicInfo.xml (Anansi schema v2) describing the exported chapter."""
    fields = [("Title", manifest.get("title") or ""), ("PageCount", str(pages)), ("LanguageISO", "vi"),
              ("Notes", "Bản dịch tiếng Việt tạo bằng Truyện Dịch (chạy offline).")]
    if manifest.get("url"):
        fields.append(("Web", manifest["url"]))
    if right_to_left:
        fields.append(("Manga", "YesAndRightToLeft"))
    body = "".join(f"  <{key}>{escape(value)}</{key}>\n" for key, value in fields if value)
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            '<ComicInfo xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsd="http://www.w3.org/2001/XMLSchema">\n'
            + body + "</ComicInfo>\n")
