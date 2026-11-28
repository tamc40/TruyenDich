"""End-to-end checks using a neutral, generated speech-bubble fixture."""
import json
import os
import threading
import functools
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
import numpy as np
from core import OfflineEngine, assets_path, parse_chapter, save_json, text_box
from sources import (fetch_ehentai, new_session, download_image, decode_jm_image,
                     jm_photo_meta, AccessError, Cancelled)


def website_checks(target):
    # Synthetic public galleries exercise index pagination -> viewer -> actual image.
    from sources import new_jm_client
    from jmcomic import JmApiClient
    from unittest.mock import patch
    with patch.object(JmApiClient,'after_init',lambda client:None):
        client=new_jm_client()
        assert isinstance(client,JmApiClient) and client.retry_times==0
    from Crypto.Cipher import AES
    cipher=AES.new(b'0'*16,AES.MODE_ECB)
    assert cipher.decrypt(cipher.encrypt(b'neutral-fixture!'))==b'neutral-fixture!'
    directory=target/"site-fixture"
    directory.mkdir(exist_ok=True)
    (directory/"g/123/abcdef").mkdir(parents=True,exist_ok=True)
    (directory/"s/aaa").mkdir(parents=True,exist_ok=True)
    (directory/"s/bbb").mkdir(parents=True,exist_ok=True)
    neutral=Image.new("RGB",(90,117))
    for y in range(117):
        for x in range(90):neutral.putpixel((x,y),(y*2,x*2,70))
    neutral.save(directory/"page.png")
    descriptor={'kind':'jmcomic','aid':'1478284','scramble_id':'220980','filename':'00001','gif':False}
    from jmcomic import JmImageTool
    strips=JmImageTool.get_num(descriptor['scramble_id'],descriptor['aid'],descriptor['filename'])
    scrambled=Image.new('RGB',neutral.size);step,extra=divmod(neutral.height,strips)
    for i in range(strips):
        encoded_y=neutral.height-step*(i+1)-extra
        original_y=step*i+(extra if i else 0)
        length=step+(extra if i==0 else 0)
        scrambled.paste(neutral.crop((0,original_y,neutral.width,original_y+length)),(0,encoded_y))
    scrambled.save(directory/'scrambled.png')
    (directory/"s/aaa/123-1").write_text('<img src="/thumbnail.jpg"><img id="img" src="/page.png">',encoding="utf-8")
    (directory/"s/bbb/123-2").write_text('<img id="img" src="/page.png">',encoding="utf-8")
    class Handler(SimpleHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            if self.path.startswith('/g/123/abcdef'):
                number=2 if '?p=1' in self.path else 1
                viewer='bbb' if number==2 else 'aaa'
                html=f'<h1 id="gn">Neutral Gallery</h1><div id="taglist"><a>chinese</a></div><div id="gdt"><a href="/s/{viewer}/123-{number}"><img src="/thumbnail.jpg"></a></div><table class="ptt"><a href="?p=1">2</a></table>'
                raw=html.encode('utf-8');self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.end_headers();self.wfile.write(raw)
            elif self.path=='/s/quota/123-3':
                self.send_response(200);self.end_headers();self.wfile.write(b'<img id="img" src="/509.gif">')
            elif self.path=='/protected':
                self.send_response(403);self.end_headers();self.wfile.write(b'<title>Just a moment...</title>')
            else:super().do_GET()
    server=ThreadingHTTPServer(("127.0.0.1",0),functools.partial(Handler,directory=str(directory.resolve())))
    threading.Thread(target=server.serve_forever,daemon=True).start()
    base=f'http://127.0.0.1:{server.server_port}'
    cancel=threading.Event()
    try:
        with new_session() as session:
            meta=fetch_ehentai(session,base+'/g/123/abcdef/',cancel,None)
            assert len(meta['images'])==2 and meta['language']=='zh',meta
            assert all('/s/' in p['viewer'] for p in meta['images'])
            download_image(session,meta['images'][0],meta['url'],target/'eh-page.jpg',cancel)
            with Image.open(target/'eh-page.jpg') as page:assert page.size==neutral.size
            download_image(session,{**descriptor,'url':base+'/scrambled.png'},base,target/'jm-page.jpg',cancel)
            with Image.open(target/'jm-page.jpg') as page:
                assert page.size==neutral.size
                assert np.abs(np.asarray(page,dtype=float)-np.asarray(neutral,dtype=float)).mean()<3
            try:download_image(session,{'kind':'ehentai','viewer':base+'/s/quota/123-3'},meta['url'],target/'quota.jpg',cancel)
            except AccessError:pass
            else:raise AssertionError('E-Hentai quota must stop downloading')
            from sources import read_html
            try:read_html(session,base+'/protected',cancel)
            except AccessError:pass
            else:raise AssertionError('Protection must be reported')
            cancel.set()
            try:fetch_ehentai(session,meta['url'],cancel,None)
            except Cancelled:pass
            else:raise AssertionError('Index download must be cancellable')
    finally:server.shutdown();server.server_close()
    # Inverse-encode coloured bands then prove exact reconstruction, including remainder.
    assert np.array_equal(np.asarray(decode_jm_image(scrambled,descriptor)),np.asarray(neutral))
    untouched={**descriptor,'aid':'1'}
    assert np.array_equal(np.asarray(decode_jm_image(neutral,untouched)),np.asarray(neutral))
    from types import SimpleNamespace
    class Photo(list):pass
    photo=Photo([SimpleNamespace(download_url='https://example.org/page.webp',aid='2',scramble_id='1',img_file_name='00001',is_gif=False)])
    photo.photo_id='2';photo.name='Fixture';photo.from_album=SimpleNamespace(episode_list=[(1,'1','Before'),(2,'2','Now'),(3,'3','After')])
    meta=jm_photo_meta(photo,'https://18comic.vip/photo/2')
    assert meta['next']=='https://18comic.vip/photo/3' and meta['previous']=='https://18comic.vip/photo/1'
    assert meta['images'][0]['kind']=='jmcomic' and meta['language']=='zt'
    generic=parse_chapter('<div class="container-chapter-reader"><img data-src="/1.webp"></div>',base+'/chapter')
    assert generic['images']==[base+'/1.webp']
    scripted=parse_chapter('<script>ts_reader.run({"sources":[{"images":["/1.png","/2.png"]}]});</script>',base+'/chapter')
    assert scripted['images']==[base+'/1.png',base+'/2.png']


def language_checks(target):
    reports=[]
    for language,font_name,texts in (
        ('zh','msyh.ttc',['你好，我的朋友。','今天我们去图书馆。']),
        ('zt','msyh.ttc',['你好，我的朋友。','今天我們去圖書館。']),
        ('ja','msgothic.ttc',['こんにちは。','今日は図書館に行きます。']),
    ):
        engine=OfflineEngine(language)
        image=Image.new('RGB',(1000,520),'#9cacc6');draw=ImageDraw.Draw(image)
        draw.ellipse((100,80,850,435),fill='white',outline='black',width=3)
        font=ImageFont.truetype('C:/Windows/Fonts/'+font_name,34)
        for i,text in enumerate(texts):draw.text((475-font.getlength(text)/2,175+i*65),text,font=font,fill='black')
        source=target/f'{language}_original.png';translated=target/f'{language}_vietnamese.jpg'
        image.save(source)
        groups=engine.process(source,translated,threading.Event())
        assert groups and any('图书馆' in g['source'] or '圖書館' in g['source'] or '図書館' in g['source'] for g in groups),(language,groups)
        assert any('thư viện' in g['translation'].lower() for g in groups),(language,groups)
        assert all('▁' not in g['translation'] for g in groups)
        reports.append({'language':language,'groups':[{'source':g['source'],'translation':g['translation']} for g in groups]})
        if language=='ja':
            vertical=Image.new('RGB',(700,600),'#9cacc6');draw=ImageDraw.Draw(vertical)
            draw.ellipse((80,40,590,560),fill='white',outline='black',width=3)
            font=ImageFont.truetype('C:/Windows/Fonts/msgothic.ttc',36)
            for x,text in ((415,'今日は図書館に'),(330,'行きます。')):
                for i,char in enumerate(text):draw.text((x,100+i*40),char,font=font,fill='black')
            vertical.save(target/'ja_vertical_original.png')
            groups=engine.process(target/'ja_vertical_original.png',target/'ja_vertical_vietnamese.jpg',threading.Event())
            assert len(groups)==1 and '今日は図書館に行きます' in groups[0]['source'],groups
            assert 'thư viện' in groups[0]['translation'].lower(),groups
            reports.append({'language':'ja_vertical','groups':[{'source':g['source'],'translation':g['translation']} for g in groups]})
    return reports


def pipeline_checks(target,source):
    import time
    from app import Reader
    files=[]
    for i in range(8):
        path=target/f"pipeline-{i:02}.jpg";path.write_bytes(source.read_bytes());files.append(str(path.resolve()))
    gui=Reader();gui.withdraw();gui.canvas.winfo_width=lambda:760;gui.canvas.winfo_height=lambda:500
    started,release=threading.Event(),threading.Event()
    class BlockingEngine:
        language="en"
        def process(self,source,target,cancel):
            started.set()
            while not release.wait(.01):
                from core import check_cancel
                check_cancel(cancel)
            target.write_bytes(source.read_bytes());return []
    gui.engine=BlockingEngine();gui.job_id=1;gui.set_busy(True)
    worker=threading.Thread(target=gui._worker,args=(None,files,"en",1),daemon=True);worker.start()
    deadline=time.perf_counter()+10
    while time.perf_counter()<deadline and not (started.is_set() and gui.chapter and gui.chapter["pages"][3].get("source")):
        gui.update();time.sleep(.005)
    assert started.is_set() and gui.chapter, "Translation did not start"
    assert gui.chapter["pages"][1].get("source"),"Next image should download while current image is processing"
    assert sum(p.get("source") is not None for p in gui.chapter["pages"])<=4,"Prefetch should stop at its bound"
    wait_deadline=time.perf_counter()+5
    while time.perf_counter()<wait_deadline and not gui.canvas.tiles:gui.update();time.sleep(.005)
    assert gui.canvas.tiles,"Original image should be visible before translation completes"
    assert gui.chapter["pages"][0]["state"]=="source"
    gui.cancel.set();release.set();worker.join(timeout=10)
    assert not worker.is_alive(),"Cancellation must unblock the bounded producer"
    for _ in range(10):gui.update();time.sleep(.005)
    assert not gui.busy
    gui.destroy()


def display_checks(target, source, translated):
    import time
    from app import Reader
    from display_cache import DisplayCache
    from unittest.mock import patch
    def wait_for(gui,predicate,seconds=10):
        deadline=time.perf_counter()+seconds
        while time.perf_counter()<deadline:
            gui.update()
            if predicate():return
            time.sleep(.004)
        raise AssertionError("Background image did not become ready")
    def working_set():
        import ctypes
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_=[("cb",wintypes.DWORD),("PageFaultCount",wintypes.DWORD)]+[(name,ctypes.c_size_t) for name in ("PeakWorkingSetSize","WorkingSetSize","QuotaPeakPagedPoolUsage","QuotaPagedPoolUsage","QuotaPeakNonPagedPoolUsage","QuotaNonPagedPoolUsage","PagefileUsage","PeakPagefileUsage")]
        data=Counters();data.cb=ctypes.sizeof(data)
        kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        kernel.GetCurrentProcess.restype=wintypes.HANDLE
        kernel.K32GetProcessMemoryInfo.argtypes=(wintypes.HANDLE,ctypes.POINTER(Counters),wintypes.DWORD)
        if not kernel.K32GetProcessMemoryInfo(kernel.GetCurrentProcess(),ctypes.byref(data),data.cb):raise ctypes.WinError(ctypes.get_last_error())
        return data.WorkingSetSize
    gui=Reader();gui.withdraw()
    gui.canvas.winfo_width=lambda:760;gui.canvas.winfo_height=lambda:500
    pages=[{"state":"done","source":source.name,"translated":translated.name,"width":900,"height":960} for _ in range(500)]
    chapter={"title":"500 neutral pages","url":None,"pages":pages}
    resize_threads=[]
    resize=Image.Image.resize
    def tracked_resize(image,*args,**kwargs):
        resize_threads.append(threading.current_thread().name)
        return resize(image,*args,**kwargs)
    with patch.object(Image.Image,"resize",tracked_resize):
        gui.load_chapter({**chapter,"pages":pages[:100]},target)
        wait_for(gui,lambda:bool(gui.canvas.tiles))
        memory_100=working_set()
        gui.load_chapter(chapter,target)
        started=time.perf_counter()
        wait_for(gui,lambda: any(key[0]==0 and value[1] for key,value in gui.canvas.tiles.items()))
        first_ready=(time.perf_counter()-started)*1000
        jumps=[]
        for index in range(0,500,10):
            started=time.perf_counter();gui.canvas.jump_to(index,.2)
            jumps.append((time.perf_counter()-started)*1000)
        wait_for(gui,lambda:any(key[0]==490 and value[1] for key,value in gui.canvas.tiles.items()))
        memory_500=working_set()
        assert all(name!=threading.main_thread().name for name in resize_threads),resize_threads
    # Cached photos belonging to an unaffected page must survive another page's update.
    gui.canvas.jump_to(100,.2)
    wait_for(gui,lambda:any(key[0]==100 and value[1] for key,value in gui.canvas.tiles.items()))
    visible={key:value for key,value in gui.canvas.tiles.items()}
    chapter["pages"][1]={"state":"source","source":source.name,"width":900,"height":960}
    gui.canvas.page_updated(1)
    assert all(gui.canvas.tiles.get(key)==value for key,value in visible.items())
    assert gui.canvas.reading_anchor()[0]==100
    # Ignore results queued for a previous job.
    gui.events.put(("job",gui.job_id-1,("source",100,{"state":"error"})))
    gui._drain()
    assert gui.chapter["pages"][100]["state"]=="done"
    gui.toggle_sidebar();assert not gui.sidebar.winfo_manager()
    gui.toggle_sidebar();assert gui.sidebar.winfo_manager()=="pack"
    gui.toggle_focus(True);assert not gui.toolbar.winfo_manager() and not gui.sidebar.winfo_manager()
    gui.toggle_focus(False);assert gui.toolbar.winfo_manager()=="pack" and gui.sidebar.winfo_manager()=="pack"
    tall=target/"display-tall.jpg"
    Image.new("RGB",(900,12000),"#9cacc6").save(tall)
    gui.load_chapter({"title":"Tall neutral image","pages":[{"state":"done","source":tall.name,"translated":tall.name,"width":900,"height":12000}]},target)
    wait_for(gui,lambda:bool(gui.canvas.tiles))
    decoded=gui.canvas.backend.stats["decodes"]
    gui.canvas.jump_to(0,.85)
    wait_for(gui,lambda:any(key[1]>=10 and value[1] for key,value in gui.canvas.tiles.items()))
    assert gui.canvas.backend.stats["decodes"]==decoded,(decoded,gui.canvas.backend.stats)
    assert all(key[1]>=8 for key in gui.canvas.tiles),gui.canvas.tiles
    metrics={"fixture":"500 pages, 900x960 JPEG, Tk viewport 760x500",
             "working_set_100_bytes":memory_100,"working_set_500_bytes":memory_500,"jump_ui_p50_ms":float(np.percentile(jumps,50)),"jump_ui_p95_ms":float(np.percentile(jumps,95)),
             "jump_ui_max_ms":max(jumps),"first_tile_ready_ms":first_ready,
             "ui_callbacks_p95_ms":float(np.percentile(gui.canvas.timings,95)),"ui_callbacks_max_ms":max(gui.canvas.timings)}
    # Exercise LRU eviction with different images, small budgets and real Tk photos.
    gui.canvas.backend.close();gui.canvas.backend=DisplayCache(target/"budget-cache",memory_limit=2*1024**2)
    gui.canvas.photos.clear();gui.canvas.photo_bytes=0;gui.canvas.photo_limit=4*1024**2
    distinct=[]
    for i in range(20):
        file=target/f"display-{i:02}.jpg";Image.new("RGB",(900,960),(80+i*4,120,160)).save(file)
        distinct.append({"state":"done","source":file.name,"translated":file.name,"width":900,"height":960})
    gui.load_chapter({"title":"Bounded cache","pages":distinct},target)
    for index in range(20):
        gui.canvas.jump_to(index,.05)
        wait_for(gui,lambda i=index:any(key[0]==i and value[1] for key,value in gui.canvas.tiles.items()))
        assert gui.canvas.photo_bytes<=gui.canvas.photo_limit
        assert gui.canvas.backend.memory_bytes<=gui.canvas.backend.memory_limit
        assert len(gui.canvas.tiles)<10
    metrics.update(photo_cache_bytes=gui.canvas.photo_bytes,decoded_cache_bytes=gui.canvas.backend.memory_bytes)
    gui.destroy()
    (target/"performance.json").write_text(json.dumps(metrics,indent=2),encoding="utf-8")
    return metrics


def run(target: Path):
    target.mkdir(parents=True,exist_ok=True)
    os.environ["TRUYENDICH_DATA"] = str(target / "cache")
    html = '''<title>Sample Chapter 1 - Reader</title><img src="/ad.jpg">
    <div class="chapter-content"><div class="item-photo"><img src="/pages/1.jpg"></div>
    <div class="item-photo"><img data-src="/pages/2.jpg" src="data:image/gif;base64,abc"></div></div>
    <a href="/chapter-2">Next Chapter</a>'''
    chapter = parse_chapter(html,"https://example.org/chapter-1")
    assert chapter["images"] == ["https://example.org/pages/1.jpg","https://example.org/pages/2.jpg"]
    assert chapter["next"] == "https://example.org/chapter-2"
    assert "ad.jpg" not in " ".join(chapter["images"])
    image = Image.new("RGB",(900,960),"#9cacc6")
    draw=ImageDraw.Draw(image)
    font=ImageFont.truetype(str(assets_path()/"NotoSans-Regular.ttf"),30)
    draw.ellipse((55,80,510,355),fill="white",outline="#222222",width=4)
    draw.ellipse((360,475,860,800),fill="white",outline="#222222",width=4)
    def lines(texts,cx,y):
        for text in texts:
            draw.text((cx-font.getlength(text)/2,y),text,fill="#151515",font=font)
            y+=43
    lines(["HELLO, MY FRIEND.","LET'S GO TO THE","LIBRARY TODAY."],282,135)
    lines(["I FOUND A NEW BOOK.","WOULD YOU LIKE","TO READ IT?"],610,555)
    source=target/"test_original.jpg"
    translated=target/"test_vietnamese.jpg"
    image.save(source,quality=97)
    engine=OfflineEngine()
    groups=engine.process(source,translated,threading.Event())
    assert len(groups)==2, f"Expected 2 speech bubbles, got {len(groups)}: {groups}"
    assert any("library" in g["source"].lower() for g in groups), groups
    assert all(g["translation"].strip() for g in groups)
    assert all("▁" not in g["translation"] for g in groups)
    assert any(any(ord(c)>127 for c in g["translation"]) for g in groups)
    with Image.open(translated) as result:
        assert result.size == image.size
        assert np.asarray(result).shape == (960,900,3)
    # Cover a line crossing the long-image tile overlap, so it is not translated twice.
    long_image=Image.new("RGB",(900,3300),"#9cacc6")
    long_draw=ImageDraw.Draw(long_image)
    long_draw.rectangle((100,1420,780,1560),fill="white")
    long_draw.text((160,1460),"Welcome to the library.",fill="black",font=font)
    detected=engine.recognise(long_image,threading.Event())
    assert len([line for line in detected if "library" in line["text"].lower()])==1,detected
    fixture_html='''<title>Library Chapter 1 - Reader</title><div class="chapter-content"><div class="item-photo"><img src="test_original.jpg"></div></div>'''
    (target/"chapter.html").write_text(fixture_html,encoding="utf-8")
    class QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self,*args):pass
    handler=functools.partial(QuietHandler,directory=str(target.resolve()))
    server=ThreadingHTTPServer(("127.0.0.1",0),handler)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    from app import Reader
    gui=Reader()
    gui.withdraw()
    gui.update_idletasks()
    assert gui.title().startswith("Truyện Dịch")
    assert str(gui.start["state"])=="normal"
    gui.engine=engine
    gui._worker(f"http://127.0.0.1:{server.server_port}/chapter.html",None)
    events=[]
    while not gui.events.empty():events.append(gui.events.get_nowait())
    assert not any(event[0]=="error" for event in events),events
    assert any(event[0]=="page" and event[2]["state"]=="done" for event in events),events
    chapter_event=next(event for event in events if event[0]=="chapter")
    gui.load_chapter(chapter_event[1],chapter_event[2])
    for event in events:
        if event[0]=="page":gui.chapter["pages"][event[1]]=event[2];gui.canvas.page_updated(event[1])
    assert gui.current==0
    gui.set_busy(False)
    assert str(gui.export["state"])=="normal"
    # An already cached chapter remains usable on a second run.
    gui.engine=None
    from unittest.mock import patch
    with patch("pipeline.OfflineEngine",side_effect=AssertionError("Cached chapter must not initialize an engine")):
        gui._worker(f"http://127.0.0.1:{server.server_port}/chapter.html",None)
    events=[]
    while not gui.events.empty():events.append(gui.events.get_nowait())
    assert any(event[0]=="page" and event[2]["state"]=="done" for event in events),events
    server.shutdown();server.server_close()
    # A whole chapter scrolls across page boundaries without clicking a list row.
    gui.canvas.winfo_width=lambda:760
    gui.canvas.winfo_height=lambda:500
    continuous={"title":"Continuous reading test","url":None,"next":None,"previous":None,"pages":[{"state":"done","source":source.name,"translated":translated.name,"dialogues":2} for _ in range(24)]}
    save_json(target/"chapter.json",continuous)
    gui.load_chapter(continuous,target)
    assert len(gui.canvas.layout)==24
    assert all(gui.canvas.layout[i+1]["start"]==gui.canvas.layout[i]["start"]+gui.canvas.layout[i]["height"] for i in range(23))
    gui.canvas.scroll_pixels(gui.canvas.layout[0]["height"]+100)
    gui.canvas.refresh_visible()
    assert gui.current==1,gui.canvas.reading_anchor()
    assert gui.page_list.curselection()==(1,)
    gui.canvas.jump_to(12,.35)
    before=gui.canvas.reading_anchor()
    gui.original.set(True);gui.show_page()
    after=gui.canvas.reading_anchor()
    assert before[0]==after[0]==12 and abs(before[1]-after[1])<.005,(before,after)
    gui.zoom.set("120%");gui.show_page()
    after_zoom=gui.canvas.reading_anchor()
    assert after_zoom[0]==12 and abs(before[1]-after_zoom[1])<.005,(before,after_zoom)
    # Completing an earlier placeholder changes chapter height but preserves reading.
    continuous["pages"][3]={"state":"pending"}
    gui.canvas.page_updated(3)
    gui.canvas.jump_to(12,.35)
    continuous["pages"][3]={"state":"done","source":source.name,"translated":translated.name,"dialogues":2}
    gui.canvas.page_updated(3)
    after_completion=gui.canvas.reading_anchor()
    assert after_completion[0]==12 and abs(.35-after_completion[1])<.005,after_completion
    gui.page_list.selection_clear(0,"end");gui.page_list.selection_set(20);gui.select_page()
    assert gui.current==20,gui.canvas.reading_anchor()
    gui.step_page(1)
    assert gui.current==21,gui.canvas.reading_anchor()
    assert len(gui.canvas.tiles)<10, len(gui.canvas.tiles)
    assert all(abs(key[0]-gui.current)<=3 for key in gui.canvas.tiles),list(gui.canvas.tiles)
    saved_anchor=gui.canvas.reading_anchor()
    gui._save_bookmark()
    gui.destroy()
    resumed=Reader();resumed.withdraw();resumed.canvas.winfo_width=lambda:760;resumed.canvas.winfo_height=lambda:500
    resumed._restore_last()
    restored_anchor=resumed.canvas.reading_anchor()
    assert restored_anchor[0]==saved_anchor[0] and abs(restored_anchor[1]-saved_anchor[1])<.005,(saved_anchor,restored_anchor)
    resumed.destroy()
    pipeline_checks(target,source)
    metrics=display_checks(target,source,translated)
    website_checks(target)
    languages=language_checks(target)
    report={"ok":True,"checks":["chapter extraction excludes advertising", "lazy image URLs and next chapter", "real CPU OCR", "two speech bubbles grouped separately", "offline English to Vietnamese translation", "Vietnamese text inserted into images", "long-image overlap deduplication", "Tkinter application constructs", "URL to downloaded image to translated page", "cached chapter resumes", "GUI image loads and export button enables", "continuous chapter scroll crosses pages without clicks", "sidebar tracks the visible page", "reading position retained when switching original and translation", "reading position retained when zooming", "new translated page does not move the reading position", "sidebar and keyboard page jumps", "image tiles remain bounded for a 24-page chapter", "reading position restored after reopening"],"groups":[{"source":g["source"],"translation":g["translation"],"box":text_box(g,900,960)} for g in groups]}
    report['checks'].extend(['E-Hentai gallery pagination excludes thumbnails', 'E-Hentai viewer resolves and downloads original-size image', 'image quota and protected pages stop with a clear error', 'chapter index fetching is cancellable', '18comic strip reconstruction preserves every pixel including remainder', '18comic chapter navigation and image descriptors', 'additional HTML reader and JSON-script adapters', 'real simplified and traditional Chinese OCR and offline Vietnamese translation', 'real Japanese horizontal OCR and offline Vietnamese translation', 'Japanese vertical columns read right to left'])
    report['checks'].extend(['image resizing occurs off the UI thread', '500-page UI jumps and background rendering', 'unaffected canvas photos survive another page update', 'stale background job events are rejected', 'collapsible sidebar and focus mode restore controls', 'tall images decode once when scrolling to later strips', 'old viewport tiles are discarded', 'decoded-image and Tk photo LRU caches obey byte budgets', 'cached chapters do not initialize translation models', 'bounded downloading overlaps translation without blocking UI', 'original image is visible before translation completes', 'cancellation unblocks the bounded pipeline'])
    report['performance']=metrics
    report['languages']=languages
    (target/"report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")

