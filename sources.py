"""Website adapters. Network access is limited to public chapter/image endpoints."""
from __future__ import annotations

import io
import hashlib
import json
import re
import threading
from pathlib import Path
from decimal import Decimal
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse, urlencode

import requests
from bs4 import BeautifulSoup
from PIL import Image


class Cancelled(Exception):
    pass


class AccessError(ValueError):
    """Authentication, website protection or an image viewing quota needs attention."""


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def new_session():
    from network_health import tls_ready
    tls_ready()
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TruyenDich/0.3"})
    return session


def _check_access(response, text=""):
    lower = text.lower()
    if response.status_code == 509 or any(t in lower for t in ("exceeded your image viewing limit", "509 bandwidth", "image viewing limit has been reached")):
        raise AccessError("Trang đã báo hết hạn mức xem ảnh. Hãy chờ hạn mức phục hồi rồi mở lại link để tiếp tục.")
    if response.status_code in (401, 403, 429) or any(t in lower for t in ("<title>just a moment", "cf-chl-", "enable javascript and cookies to continue", "sad panda")):
        raise AccessError("Trang đang yêu cầu xác thực, đăng nhập hoặc giới hạn truy cập. Mở trang trong trình duyệt để kiểm tra; có thể dùng Mở ảnh trên máy với các ảnh bạn đã lưu.")
    response.raise_for_status()


def read_html(session, url, cancel=None):
    check_cancel(cancel)
    with session.get(url, timeout=(12, 40), stream=True) as response:
        _check_access(response)
        chunks, size = [], 0
        for chunk in response.iter_content(65536):
            check_cancel(cancel)
            size += len(chunk)
            if size > 12_000_000:
                raise ValueError("Trang quá lớn, vui lòng thử link một chương.")
            chunks.append(chunk)
        raw = b"".join(chunks)
        encoding = response.encoding if response.encoding and response.encoding.lower() != "iso-8859-1" else "utf-8"
        html = raw.decode(encoding, errors="replace")
        _check_access(response, html)
        return html, response.url


def _title(soup):
    heading = soup.select_one("#gn") or soup.title
    title = heading.get_text(" ", strip=True) if heading else "Chương truyện"
    return re.sub(r"\s+-\s+[^-]+$", "", title).strip()


def source_language(soup):
    """Use chapter metadata, never the site's navigation or recommendation text."""
    aliases = {"en": "en", "english": "en", "zh": "zh", "zh-cn": "zh", "chinese": "zh",
               "zh-tw": "zt", "zh-hant": "zt", "traditional chinese": "zt", "zt": "zt",
               "ja": "ja", "jp": "ja", "japanese": "ja", "ko": "ko", "kr": "ko", "korean": "ko",
               "es":"es","spanish":"es","español":"es","fr":"fr","french":"fr","de":"de","german":"de","it":"it","italian":"it","pt":"pt","pt-br":"pt","portuguese":"pt"}
    for node in soup.select('[data-source-language], meta[name="source-language"], meta[itemprop="inLanguage"]'):
        value = str(node.get("data-source-language") or node.get("content") or "").strip().lower()
        if value in aliases:
            return aliases[value], "chapter metadata: " + value
    texts = []
    for node in soup.select('#gn, h1, title, meta[property="og:title"]'):
        text = str(node.get("content") or node.get_text(" ", strip=True)).lower()
        if text:
            texts.append(text)
    for text in texts:
        # An explicitly translated English edition may also mention its origin.
        if re.search(r'\benglish\s+(?:translation|translated|scan|version|online)\b|\btranslated\s+(?:into|to|in)\s+english\b', text):
            return "en", "English edition in chapter title"
        if re.search(r'\bspanish\s+(?:translation|translated|scan|version|online)\b|\btranslated\s+(?:into|to|in)\s+spanish\b|\bespañol\b',text):
            return 'es','Spanish edition in chapter title'
        for code, names in (("zt", "traditional chinese|chinese traditional"), ("zh", "simplified chinese|chinese simplified|chinese"),
                            ("ko", "korean"), ("ja", "japanese"), ("en", "english"), ('fr','french'),('de','german'),('it','italian'),('pt','portuguese')):
            pattern = (rf'\b(?:{names})\s+(?:scan|raw|original|version|language|translation|online)\b'
                       rf'|\b(?:raw|language)\s*[:=-]?\s*(?:{names})\b'
                       rf'|[\[(]\s*(?:{names})\s*[\])]')
            if re.search(pattern, text):
                return code, "Language marker in chapter title"
    return "en", "No source-language marker; default English"


def _image_url(img, url):
    for key in ("data-url", "data-src", "data-original", "data-lazy-src", "data-cfsrc", "src"):
        src = str(img.get(key) or "").strip()
        if src and not src.startswith("data:"):
            break
    else:
        candidates = img.get("data-srcset", img.get("srcset", "")).split(",")
        src = candidates[-1].strip().split(" ")[0] if candidates else ""
    if not src or any(word in src.lower() for word in ("banner", "advert", "loading.gif", "logo.", "bg_transparency.png", "pixel.gif", "blank.gif")):
        return None
    resolved = urljoin(url, src)
    return resolved if urlparse(resolved).scheme in ("http", "https") else None


def _balanced_json(text, start):
    """Read a reader config without evaluating the website's JavaScript."""
    opener = text[start:start+1]
    if opener not in ("{", "["):
        return None
    stack, quote, escaped = [], None, False
    pairs = {"{": "}", "[": "]"}
    for position in range(start, len(text)):
        char = text[position]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in ('"', "'"):
            quote = char
        elif char in pairs:
            stack.append(pairs[char])
        elif char in ("}", "]"):
            if not stack or stack.pop() != char:
                return None
            if not stack:
                return text[start:position+1]
    return None


def _script_images(soup, url):
    for script in soup.find_all("script"):
        text = script.string or ""
        arrays = []
        for match in re.finditer(r"ts_reader\.run\s*\(\s*(?=\{)", text):
            raw = _balanced_json(text, match.end())
            try:
                config = json.loads(raw) if raw else {}
                arrays.extend(source.get("images", []) for source in config.get("sources", []) if isinstance(source, dict))
            except (ValueError, AttributeError, TypeError):
                pass
        for match in re.finditer(r"\b(?:chapterImages|readerImages|images)\s*[:=]\s*(?=\[)", text):
            raw = _balanced_json(text, match.end())
            try:
                arrays.append(json.loads(raw) if raw else [])
            except ValueError:
                pass
        for array in arrays:
            images = []
            for src in array if isinstance(array, list) else []:
                resolved = _image_url({"src": src}, url) if isinstance(src, str) else None
                if resolved and resolved not in images:
                    images.append(resolved)
            if images:
                return images
    return []


NAVIGATION_REVISION = 1


def _hentai_chapter(url):
    parsed=urlparse(url or '')
    if (parsed.hostname or '').lower() not in ('hentai18.net','www.hentai18.net'):return None
    match=re.fullmatch(r'/read-hentai/(.+)-chapter-(\d+(?:[-.]\d+)?)-ch\d+/?',parsed.path)
    return (match[1],Decimal(match[2].replace('-','.'))) if match else None


def _navigation_target(href,url,kind=None):
    if not isinstance(href,str) or not href.strip() or href.strip().startswith('#'):return None
    target=urljoin(url,href.strip());parsed=urlparse(target);current=urlparse(url)
    if parsed.scheme not in ('http','https') or not parsed.hostname:return None
    if parsed.path.rstrip('/')==current.path.rstrip('/') and parsed.query==current.query:return None
    # A placeholder home link is not an adjacent chapter.
    if parsed.path in ('','/') and not parsed.query:return None
    original=_hentai_chapter(url)
    if original:
        other=_hentai_chapter(target)
        if not other or other[0]!=original[0]:return None
        if kind=='next' and other[1]<=original[1]:return None
        if kind=='previous' and other[1]>=original[1]:return None
    return target


def chapter_navigation_state(manifest):
    url=manifest.get('url') or ''
    # Very old/imported manifests can keep absolute chapter links without a URL.
    nav={kind:_navigation_target(manifest.get(kind),url,kind) for kind in ('next','previous')}
    stale=bool(_hentai_chapter(url)) and manifest.get('navigation_revision')!=NAVIGATION_REVISION
    invalid=any(manifest.get(kind) and not nav[kind] for kind in nav)
    return {**nav,'navigation_revision':manifest.get('navigation_revision'), 'navigation_refresh':bool(url and (stale or invalid))}


def parse_navigation(soup,url):
    host=(urlparse(url).hostname or '').lower();nav={'next':None,'previous':None}
    for anchor in soup.find_all('a',href=True):
        label=anchor.get_text(' ',strip=True).lower();rel=anchor.get('rel',[]);classes=anchor.get('class',[])
        kind='next' if 'next' in rel or 'next chapter' in label or 'next episode' in label or 'chương sau' in label or '_nextEpisode' in classes or (host.endswith('asurascans.com') and label=='next') else 'previous' if 'prev' in rel or 'prev chapter' in label or 'previous chapter' in label or 'prev episode' in label or 'previous episode' in label or 'chương trước' in label or '_prevEpisode' in classes or (host.endswith('asurascans.com') and label=='prev') else None
        if not kind and host in ('manhwa18.com','www.manhwa18.com') and anchor.find_parent(class_='chapter-navigator'):
            kind='next' if anchor.select_one('i.fa-forward') else 'previous' if anchor.select_one('i.fa-backward') else None
        if kind and not nav[kind]:nav[kind]=_navigation_target(anchor['href'],url,kind)
    # Some Hentai18 buttons are populated only by JavaScript (empty or "/").
    # Use URLs actually listed for this same series, including decimal extras.
    current=_hentai_chapter(url)
    if current:
        chapters={}
        for node in soup.select('a[href], option[value]'):
            target=_navigation_target(node.get('href',node.get('value')),url)
            identity=_hentai_chapter(target) if target else None
            if identity and identity[0]==current[0]:chapters.setdefault(identity[1],target)
        after=[number for number in chapters if number>current[1]];before=[number for number in chapters if number<current[1]]
        if after:nav['next']=chapters[min(after)]
        if before:nav['previous']=chapters[max(before)]
    return {**nav,'navigation_revision':NAVIGATION_REVISION}


def parse_chapter(html: str, url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    images = []
    host = (urlparse(url).hostname or "").lower()
    if host == "webtoons.com" or host.endswith(".webtoons.com"):
        selectors = ("#_imageList img",)
    elif host == "asurascans.com" or host.endswith(".asurascans.com"):
        selectors = ('img[alt^="Page "]',)
    elif host in ("manhwa18.cc", "www.manhwa18.cc"):
        selectors = (".read-content img",)
    else:
        selectors = (".chapter-content .item-photo img", ".reading-content img", ".chapter-content img", "#chapter-content img", "#readerarea img", ".reader-area img", ".page-break img", ".container-chapter-reader img", ".reading-detail img", ".vung-doc img", "#image-container img", ".comic-page img", "#all img", "#img", ".wp-manga-chapter-img", ".chapter-images img", ".chapter-reader img", ".reader-content img")
    for selector in selectors:
        for img in soup.select(selector):
            resolved = _image_url(img, url)
            if resolved and resolved not in images:
                images.append(resolved)
        if images:
            break
    if not images:
        images = _script_images(soup, url)
    if not images:
        raise ValueError("Không tìm thấy ảnh trên trang này. Hãy dán link một chương hoặc dùng Mở ảnh trên máy. Trang yêu cầu JavaScript/đăng nhập có thể chưa được hỗ trợ.")
    nav=parse_navigation(soup,url)
    language, hint = source_language(soup)
    site = "WEBTOON" if host == "webtoons.com" or host.endswith(".webtoons.com") else "Asura Scans" if host == "asurascans.com" or host.endswith(".asurascans.com") else "Manhwa18.cc" if host in ("manhwa18.cc", "www.manhwa18.cc") else "Manhwa18" if host in ("manhwa18.com", "www.manhwa18.com") else "generic"
    return {"title": _title(soup), "url": url, "images": images, **nav, "language": language, "language_hint": hint, "site": site}


def ehentai_index(html, url):
    soup = BeautifulSoup(html, "html.parser")
    parsed = urlparse(url)
    gallery_id = parsed.path.split("/")[2]
    pages = []
    for anchor in soup.select("#gdt a[href]"):
        link = urljoin(url, anchor["href"])
        target = urlparse(link)
        if target.hostname == parsed.hostname and re.fullmatch(rf"/s/[a-z0-9]+/{re.escape(gallery_id)}-\d+", target.path):
            if link not in pages:
                pages.append(link)
    last = 0
    for anchor in soup.select(".ptt a[href], .ptb a[href]"):
        target = urlparse(urljoin(url, anchor["href"]))
        if target.hostname == parsed.hostname and target.path == parsed.path:
            value = parse_qs(target.query).get("p", ["0"])[0]
            if value.isdigit():
                last = max(last, int(value))
    if last > 250:
        raise ValueError("Bộ ảnh quá lớn. Vui lòng chọn một chương ngắn hơn.")
    info=soup.select_one('#gdd')
    length_match=re.search(r'Length:\s*([\d,]+)\s+pages?',info.get_text(' ',strip=True)) if info else None
    length=int(length_match[1].replace(',','')) if length_match else None
    tag_text = " ".join(a.get_text(" ", strip=True) for a in soup.select("#taglist a"))
    tag_lower=tag_text.lower()
    language = "ko" if "korean" in tag_lower or "한국어" in tag_text else "ja" if "japanese" in tag_lower else "zh" if "chinese" in tag_lower else "en"
    return {"title": _title(soup), "pages": pages, "last": last, "language": language,"length":length}


def _ehentai_viewers(value,url,length):
    """Accept only a complete, ordered table for this exact gallery."""
    if not length or not isinstance(value,dict) or value.get('url')!=url:return None
    images=value.get('images')
    if not isinstance(images,list) or len(images)!=length or length>5000:return None
    parsed=urlparse(url);gallery=parsed.path.split('/')[2];viewers=[]
    for number,item in enumerate(images,1):
        if not isinstance(item,dict) or item.get('kind')!='ehentai':return None
        link=item.get('viewer');target=urlparse(link) if isinstance(link,str) else None
        if not target or target.scheme!='https' or target.hostname!=parsed.hostname or target.query or target.fragment or not re.fullmatch(rf'/s/[a-z0-9]+/{re.escape(gallery)}-{number}',target.path):return None
        viewers.append(link)
    return viewers


def _ehentai_cache_path(url):
    from core import storage_path
    return storage_path().parent/'source-index'/('eh-'+hashlib.sha256(url.encode()).hexdigest()[:20]+'.json')


def _saved_ehentai_viewers(url,length):
    from core import storage_path
    paths=[_ehentai_cache_path(url)]
    # Seed the small index from an existing gallery without rewriting its data.
    paths.extend(storage_path().glob('*/chapter.json'))
    for path in paths:
        try:
            if not path.is_file() or path.stat().st_size>25_000_000:continue
            viewers=_ehentai_viewers(json.loads(path.read_text('utf-8')),url,length)
            if viewers:return viewers
        except (OSError,ValueError,TypeError):continue
    return None


def _cache_ehentai(meta):
    from data import atomic_json
    try:atomic_json(_ehentai_cache_path(meta['url']),{'url':meta['url'],'images':meta['images']})
    except OSError:pass  # The reader remains usable on a read-only data disk.


def fetch_ehentai(session, url, cancel, progress):
    parsed = urlparse(url)
    # Index from the start even when the pasted URL contains ?p=...
    base = urlunparse(parsed._replace(query="", fragment=""))
    html, base = read_html(session, base, cancel)
    index = ehentai_index(html, base)
    saved=_saved_ehentai_viewers(base,index['length']) if index['pages'] else None
    probed={}
    if saved and all(p in saved for p in index['pages']):
        # A saved manifest is not evidence of current access. Always read the
        # live first and last thumbnail pages and check their viewer identities.
        last=index
        if index['last']:
            check_cancel(cancel)
            if progress:progress('E-Hentai: đang kiểm tra danh sách ảnh đã lưu…')
            html,last_url=read_html(session,base+'?'+urlencode({'p':index['last']}),cancel)
            probed[index['last']]=(html,last_url);last=ehentai_index(html,last_url)
        if last['length']==index['length'] and last['pages'] and all(p in saved for p in last['pages']) and int(urlparse(last['pages'][-1]).path.rsplit('-',1)[1])==index['length']:
            meta={'title':index['title'],'url':base,'images':[{'kind':'ehentai','viewer':p} for p in saved],'next':None,'previous':None,'language':index['language'],'site':'E-Hentai','source_index_cached':True}
            _cache_ehentai(meta);return meta
    viewers = list(index["pages"])
    for number in range(1, index["last"]+1):
        check_cancel(cancel)
        if progress:
            progress(f"E-Hentai: đang lấy danh sách trang {number+1}/{index['last']+1}…")
        if cancel is not None and cancel.wait(.25):
            raise Cancelled()
        html, page_url = probed[number] if number in probed else read_html(session, base+"?"+urlencode({"p": number}), cancel)
        viewers.extend(p for p in ehentai_index(html, page_url)["pages"] if p not in viewers)
    if not viewers:
        raise AccessError("Không lấy được danh sách ảnh E-Hentai. Trang có thể cần đăng nhập hoặc đã bị gỡ.")
    viewers.sort(key=lambda link: int(urlparse(link).path.rsplit("-", 1)[1]))
    if index['length'] and len(viewers)!=index['length']:
        raise ValueError(f"Danh sách ảnh E-Hentai chưa đầy đủ ({len(viewers)}/{index['length']}). Hãy thử mở lại link.")
    meta={"title": index["title"], "url": base, "images": [{"kind": "ehentai", "viewer": p} for p in viewers], "next": None, "previous": None, "language": index["language"], "site": "E-Hentai",'source_index_cached':False}
    _cache_ehentai(meta);return meta


def new_jm_client():
    import jmcomic
    # Standard public mobile API, using Requests. No browser challenge solver,
    # login credentials, proxy rotation, or retrying across domains on denial.
    jmcomic.JmModuleConfig.FLAG_API_CLIENT_AUTO_UPDATE_DOMAIN = False
    option = jmcomic.JmOption.construct({"log": False, "client": {"impl": "api", "domain": ["www.cdnhjk.net"], "retry_times": 0, "postman": {"type": "requests", "meta_data": {"timeout": (12, 35)}}}})
    return option.new_jm_client()


def jm_photo_meta(photo, url):
    images = [{"kind": "jmcomic", "url": image.download_url, "aid": image.aid, "scramble_id": image.scramble_id, "filename": image.img_file_name, "gif": image.is_gif} for image in photo]
    series = photo.from_album.episode_list if photo.from_album else []
    ids = [str(episode[0]) for episode in series]
    position = ids.index(str(photo.photo_id)) if str(photo.photo_id) in ids else -1
    parsed = urlparse(url)
    def nav(offset):
        index = position+offset
        return urlunparse(parsed._replace(path="/photo/"+ids[index], query="", fragment="")) if position >= 0 and 0 <= index < len(ids) else None
    return {"title": photo.name, "url": url, "images": images, "next": nav(1), "previous": nav(-1), "language": "zt", "site": "18comic"}


def mangadex_meta(chapter, server, url):
    attributes = chapter.get("data", {}).get("attributes", {})
    if attributes.get("externalUrl"):
        raise AccessError("Chương MangaDex này chuyển sang trang khác. Hãy mở link ngoài trên trình duyệt rồi dán link chương thật nếu trang đó được hỗ trợ.")
    if attributes.get("isUnavailable"):
        raise AccessError("Chương MangaDex hiện không còn cho đọc.")
    base = server.get("baseUrl", "")
    body = server.get("chapter", {})
    image_hash = body.get("hash", "")
    filenames = body.get("data", [])
    parsed = urlparse(base)
    if parsed.scheme != "https" or not parsed.hostname or not re.fullmatch(r"[a-zA-Z0-9]+", image_hash) or not isinstance(filenames, list) or not 0 < len(filenames) <= 250:
        raise ValueError("MangaDex trả về danh sách ảnh không hợp lệ.")
    if any(not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9._-]+", name) for name in filenames):
        raise ValueError("MangaDex trả về tên ảnh không hợp lệ.")
    images = [f"{base.rstrip('/')}/data/{image_hash}/{name}" for name in filenames]
    language = {**{lang:lang for lang in ('en','es','fr','de','it','pt','ja','ko','zh')}, "pt-br":"pt", "zh-hk": "zt", "zh-tw": "zt"}.get(attributes.get("translatedLanguage"), "en")
    number = attributes.get("chapter") or "?"
    name = attributes.get("title")
    title = f"MangaDex · Chương {number}" + (f" · {name}" if name else "")
    return {"title": title, "url": url, "images": images, "next": None, "previous": None, "language": language,
            "language_hint": "MangaDex translatedLanguage", "site": "MangaDex"}


def fetch_mangadex(session, url, cancel=None, progress=None):
    chapter_id = re.fullmatch(r"/chapter/([0-9a-fA-F-]{36})/?", urlparse(url).path)
    if not chapter_id:
        raise ValueError("Hãy dán link chương MangaDex có dạng /chapter/<mã chương>.")
    identifier = chapter_id[1]
    if progress:
        progress("MangaDex: đang lấy danh sách ảnh qua API…")
    endpoint = "https://api.mangadex.org/"
    check_cancel(cancel)
    with session.get(endpoint + "chapter/" + identifier, timeout=(12, 30)) as response:
        _check_access(response)
        chapter = response.json()
    check_cancel(cancel)
    attributes = chapter.get("data", {}).get("attributes", {})
    if attributes.get("externalUrl"):
        raise AccessError("Chương MangaDex này chuyển sang trang khác. Hãy mở link ngoài trên trình duyệt rồi dán link chương thật nếu trang đó được hỗ trợ.")
    if attributes.get("isUnavailable") or not attributes.get("pages"):
        raise AccessError("Chương MangaDex hiện không còn cho đọc hoặc không có ảnh trên MangaDex.")
    with session.get(endpoint + "at-home/server/" + identifier, timeout=(12, 30)) as response:
        _check_access(response)
        server = response.json()
    check_cancel(cancel)
    return mangadex_meta(chapter, server, url)


def fetch_chapter(url: str, cancel=None, progress=None) -> dict:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Link phải bắt đầu bằng https:// hoặc http://.")
    check_cancel(cancel)
    if parsed.hostname == "18comic.vip" or parsed.hostname.endswith(".18comic.vip"):
        match = re.fullmatch(r"/photo/(\d+)/?", parsed.path)
        if not match:
            raise ValueError("Hãy dán link chương 18comic có dạng /photo/123456.")
        if progress:
            progress("18comic: đang lấy danh sách ảnh qua API…")
        try:
            client = new_jm_client()
            photo = client.get_photo_detail(match[1], fetch_album=True, fetch_scramble_id=True)
            check_cancel(cancel)
            return jm_photo_meta(photo, url)
        except Cancelled:
            raise
        except Exception as exc:
            raise AccessError("Không lấy được chương 18comic qua API. Trang có thể đang giới hạn truy cập hoặc API đã thay đổi. Thử lại sau hoặc mở các ảnh đã lưu trên máy.") from exc
    with new_session() as session:
        if parsed.hostname in ("mangadex.org", "www.mangadex.org"):
            return fetch_mangadex(session, url, cancel, progress)
        if parsed.hostname in ("manhwa18.cc", "www.manhwa18.cc"):
            if not re.fullmatch(r"/webtoon/[^/]+/chapter-[^/]+/?", parsed.path):
                raise ValueError("Manhwa18.cc: hãy dán link một chương có dạng /webtoon/ten-truyen/chapter-1.")
            # Some local DNS resolvers sinkhole the apex, while www and the image
            # subdomain still resolve normally. Keep TLS on the same site and use
            # its www endpoint with the apex Host header; no OS DNS change needed.
            session.headers["Host"] = "manhwa18.cc"
            session.max_redirects = 0
            endpoint = urlunparse(parsed._replace(scheme="https", netloc="www.manhwa18.cc", fragment=""))
            html, _ = read_html(session, endpoint, cancel)
            canonical = urlunparse(parsed._replace(scheme="https", netloc="manhwa18.cc", fragment=""))
            return parse_chapter(html, canonical)
        if parsed.hostname in ("e-hentai.org", "www.e-hentai.org") and re.fullmatch(r"/g/\d+/[a-z0-9]+/?", parsed.path):
            return fetch_ehentai(session, url, cancel, progress)
        html, resolved = read_html(session, url, cancel)
        return parse_chapter(html, resolved)


def resolve_ehentai_image(html, viewer):
    soup = BeautifulSoup(html, "html.parser")
    image = soup.select_one("#img")
    resolved = _image_url(image, viewer) if image else None
    if resolved and ("509.gif" in resolved.lower() or "509.jpg" in resolved.lower()):
        raise AccessError("E-Hentai đã báo hết hạn mức xem ảnh. Chờ hạn mức phục hồi rồi mở lại link.")
    if not resolved:
        raise AccessError("Không lấy được ảnh từ trang E-Hentai. Trang có thể cần đăng nhập hoặc đã hết hạn mức xem.")
    return resolved


def decode_jm_image(image, descriptor):
    from jmcomic import JmImageTool
    strips = 0 if descriptor.get("gif") else JmImageTool.get_num(descriptor["scramble_id"], descriptor["aid"], descriptor["filename"])
    if not strips:
        return image.convert("RGB")
    width, height = image.size
    if strips > height:
        raise ValueError("Ảnh 18comic không đúng định dạng chia dải.")
    decoded = Image.new("RGB", image.size)
    base, remainder = divmod(height, strips)
    for i in range(strips):
        source_y = height-base*(i+1)-remainder
        target_y = base*i+(remainder if i else 0)
        length = base+(remainder if i == 0 else 0)
        decoded.paste(image.crop((0, source_y, width, source_y+length)), (0, target_y))
    return decoded


def download_image(session, item, referer: str, path: Path, cancel: threading.Event):
    check_cancel(cancel)
    descriptor = item if isinstance(item, dict) else {"url": item}
    kind = descriptor.get("kind", "direct")
    if kind == "ehentai":
        html, viewer = read_html(session, descriptor["viewer"], cancel)
        url = resolve_ehentai_image(html, viewer)
        referer = viewer
        if cancel.wait(.25):
            raise Cancelled()
    else:
        url = descriptor["url"]
    headers = {"Referer": referer}
    if kind == "jmcomic":
        headers.update({"Referer": "https://www.cdnhjk.net/", "X-Requested-With": "com.JMComic3.app"})
    with session.get(url, headers=headers, timeout=(12, 45), stream=True) as response:
        _check_access(response)
        if "text/html" in response.headers.get("Content-Type", "").lower():
            raise AccessError("Máy chủ trả về trang xác thực thay vì ảnh. Hãy thử lại sau hoặc mở ảnh trên máy.")
        chunks, size = [], 0
        for chunk in response.iter_content(65536):
            check_cancel(cancel)
            size += len(chunk)
            if size > 40_000_000:
                raise ValueError("Ảnh vượt quá 40 MB.")
            chunks.append(chunk)
    with Image.open(io.BytesIO(b"".join(chunks))) as opened:
        if opened.width*opened.height > 65_000_000:
            raise ValueError("Ảnh quá lớn để xử lý trên máy.")
        from PIL import ImageOps
        image = opened.convert("RGB") if kind=="jmcomic" else ImageOps.exif_transpose(opened).convert("RGB")
        if kind == "jmcomic":
            image = decode_jm_image(image, descriptor)
        check_cancel(cancel)
        from data import atomic_image
        atomic_image(image,path)
        image.close()
