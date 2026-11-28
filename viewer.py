"""Continuous reader: background decoding, incremental layout and bounded caches."""
from bisect import bisect_right
from collections import OrderedDict, deque
from pathlib import Path
import time
import tkinter as tk
from PIL import Image, ImageTk
from core import storage_path
from display_cache import DisplayCache


class ChapterView(tk.Canvas):
    TILE_HEIGHT = DisplayCache.TILE_HEIGHT

    def __init__(self, master, on_position=None, on_zoom=None, **kwargs):
        super().__init__(master, highlightthickness=0, yscrollincrement=1, **kwargs)
        self.on_position, self.on_zoom = on_position, on_zoom
        self.chapter = self.folder = None
        self.original, self.zoom, self.fit = False, 1.0, True
        self.layout, self.starts = [], []
        self.total_height = 1
        self.tiles, self.labels, self.dimensions = {}, {}, {}
        self.photos = OrderedDict()
        self.photo_bytes, self.photo_limit = 0, 128*1024**2
        self.backend = DisplayCache(storage_path().parent/"display-cache")
        self.pending, self.needed = {}, {}
        self.generation = 0
        self._render_job = self._resize_job = self._scroll_job = None
        self._target_top = None
        self._width = 0
        self._scroll_callback = None
        self._rendering = self._closed = False
        self.timings = deque(maxlen=500)
        self.configure(yscrollcommand=self._scrolled)
        self._poll_job = self.after(16,self._poll_tiles)
        self.bind("<Configure>",self._resized)
        self.bind("<MouseWheel>",self._wheel)
        self.bind("<Button-1>",lambda e:self.focus_set())
        for key,amount in (("<Down>",70),("<Up>",-70)):
            self.bind(key,lambda e,a=amount:self.scroll_pixels(a))
        self.bind("<Next>",lambda e:self.scroll_pixels(self.winfo_height()*.85))
        self.bind("<Prior>",lambda e:self.scroll_pixels(-self.winfo_height()*.85))
        self.bind("<space>",lambda e:self.scroll_pixels(self.winfo_height()*.85))
        self.bind("<Home>",lambda e:self.jump_to(0))
        self.bind("<End>",lambda e:self._go_end())

    def scrollbar_yview(self,*args):
        self._stop_motion()
        self.yview(*args)
        self.refresh_visible()

    def connect_scrollbar(self, callback):
        self._scroll_callback = callback

    def _scrolled(self, first, last):
        if self._scroll_callback:self._scroll_callback(first,last)
        self._queue_render()

    def _queue_render(self):
        if self._render_job is None and not self._closed:
            self._render_job = self.after_idle(self._render_idle)

    def _render_idle(self):
        self._render_job = None
        self.refresh_visible()

    def _resized(self, event):
        if event.width != self._width:
            self._width = event.width
            if self._resize_job:self.after_cancel(self._resize_job)
            self._resize_job = self.after(110,self._finish_resize)
        else:self._queue_render()

    def _finish_resize(self):
        self._resize_job = None
        if self.chapter:self.rebuild(self.reading_anchor())

    def _wheel(self, event):
        if event.state & 0x4 and self.on_zoom:
            self.on_zoom(1 if event.delta>0 else -1)
        elif event.delta and self.layout:
            base = self.canvasy(0) if self._target_top is None else self._target_top
            self._target_top = max(0,min(max(0,self.total_height-self.winfo_height()),base-event.delta/120*96))
            if self._scroll_job is None:self._animate_scroll()
        return "break"

    def _animate_scroll(self):
        self._scroll_job = None
        if self._target_top is None:return
        top = self.canvasy(0)
        distance = self._target_top-top
        if abs(distance)<1:
            self.yview_moveto(self._target_top/self.total_height)
            self._target_top = None
        else:
            self.yview_moveto((top+distance*.4)/self.total_height)
            self._scroll_job = self.after(16,self._animate_scroll)
        self._queue_render()

    def _stop_motion(self):
        if self._scroll_job:self.after_cancel(self._scroll_job)
        self._scroll_job = self._target_top = None

    def scroll_pixels(self, amount):
        self._stop_motion()
        if self.layout:
            self.yview_moveto(max(0,self.canvasy(0)+amount)/self.total_height)
            self.refresh_visible()
        return "break"

    def _go_end(self):
        self._stop_motion();self.yview_moveto(1);self.refresh_visible()
        return "break"

    def reading_anchor(self):
        if not self.layout:return 0,0.0
        top = max(0,self.canvasy(0))
        index = max(0,min(len(self.layout)-1,bisect_right(self.starts,top)-1))
        page = self.layout[index]
        return index,max(0,min(1,(top-page["start"])/max(1,page["height"])))

    def set_chapter(self, chapter, folder, anchor=(0,0.0)):
        self.chapter,self.folder = chapter,Path(folder)
        self.generation += 1
        self.dimensions.clear()
        self.rebuild(anchor)

    def set_options(self, original, zoom, fit=None):
        next_fit = self.fit if fit is None else bool(fit)
        changed = self.original!=original or self.zoom!=zoom or self.fit!=next_fit
        self.original,self.zoom,self.fit = bool(original),float(zoom),next_fit
        if changed and self.chapter:self.rebuild(self.reading_anchor())

    def _size(self, path):
        signature = DisplayCache.signature(path)
        if signature not in self.dimensions:
            with Image.open(path) as image:self.dimensions[signature] = image.size
        return self.dimensions[signature]

    def _record(self, index, start):
        page = self.chapter["pages"][index]
        name = page.get("source") if self.original else (page.get("translated") or page.get("source"))
        path = self.folder/name if name else None
        available = max(200,self.winfo_width()-24)
        width,height = page.get("width",available),page.get("height",220)
        signature = None
        if path and path.is_file():
            try:
                signature = DisplayCache.signature(path)
                if not page.get("width") or not page.get("height"):width,height = self._size(path)
            except OSError:path = None
        else:path = None
        display_width = max(100,round((available if self.fit else min(width,available))*self.zoom))
        ratio = display_width/max(1,width)
        display_height = max(1,round(height*ratio))
        return {"index":index,"start":start,"image_top":start+32,"x":max(0,(self.winfo_width()-display_width)//2),"width":display_width,
                "image_height":display_height,"height":display_height+44,"ratio":ratio,"source_height":height,"path":path,"signature":signature,
                "state":page.get("state"),"error":page.get("error"),"fallback":not self.original and not page.get("translated") and path is not None}

    def rebuild(self, anchor=(0,0.0)):
        self._stop_motion()
        self.generation += 1
        self.delete("all");self.tiles.clear();self.labels.clear();self.needed.clear()
        self.layout,self.starts = [],[]
        y = 0
        for index in range(len(self.chapter["pages"])):
            record = self._record(index,y)
            self.layout.append(record);self.starts.append(y);y += record["height"]
        self.total_height = max(1,y)
        self._region()
        self.jump_to(*anchor)

    def _region(self):
        width = max([self.winfo_width()]+[p["x"]+p["width"] for p in self.layout])
        self.configure(scrollregion=(0,0,width,self.total_height))

    def page_updated(self, index):
        if not self.chapter or not 0<=index<len(self.layout):return
        anchor = self.reading_anchor()
        old = self.layout[index]
        new = self._record(index,old["start"])
        self.layout[index] = new
        for key in list(self.tiles):
            if key[0]==index:self.delete(self.tiles.pop(key)[0])
        for item in self.labels.pop(index,[]):self.delete(item)
        delta = new["height"]-old["height"]
        if delta:
            self._stop_motion()
            for i in range(index+1,len(self.layout)):
                self.layout[i]["start"] += delta;self.layout[i]["image_top"] += delta;self.starts[i] += delta
            for key,(item,_) in self.tiles.items():
                if key[0]>index:self.move(item,0,delta)
            for i,items in self.labels.items():
                if i>index:
                    for item in items:self.move(item,0,delta)
            self.total_height += delta;self._region()
            self.yview_moveto((self.layout[anchor[0]]["start"]+anchor[1]*self.layout[anchor[0]]["height"])/self.total_height)
        self.refresh_visible()

    def jump_to(self, index, fraction=0.0):
        self._stop_motion()
        if self.layout:
            page = self.layout[max(0,min(len(self.layout)-1,int(index)))]
            self.yview_moveto((page["start"]+max(0,min(1,float(fraction)))*page["height"])/self.total_height)
            self.refresh_visible()
        return "break"

    def _attach(self, key, spec, photo):
        if key in self.tiles:return
        page = self.layout[key[0]]
        top = round(key[1]*self.TILE_HEIGHT*page["ratio"])
        item = self.create_image(page["x"],page["image_top"]+top,image=photo,anchor="nw")
        self.tiles[key] = item,photo

    def refresh_visible(self):
        if not self.layout or self._rendering or self._closed:return
        start = time.perf_counter();self._rendering = True
        try:
            top = max(0,self.canvasy(0));viewport = max(200,self.winfo_height())
            low,high = max(0,top-viewport),min(self.total_height,top+viewport*2)
            first = max(0,bisect_right(self.starts,low)-1)
            last = min(len(self.layout),bisect_right(self.starts,high))
            needed,visible,requests = {},set(),[]
            for page in self.layout[first:last]:
                index = page["index"];visible.add(index)
                if index not in self.labels:
                    title = f"Ảnh {index+1} / {len(self.layout)}"+((" · ảnh gốc, lỗi dịch" if page["error"] else " · ảnh gốc, đang dịch") if page["fallback"] else "")
                    ids = [self.create_text(page["x"]+8,page["start"]+15,anchor="w",text=title,fill="#93a6bf",font=("Segoe UI",9))]
                    if page["path"] is None:
                        ids += [self.create_rectangle(page["x"],page["image_top"],page["x"]+page["width"],page["image_top"]+page["image_height"],fill="#162236",outline=""),
                                self.create_text(page["x"]+20,page["image_top"]+45,text=page["error"] or "Đang chuẩn bị ảnh…",anchor="nw",width=max(100,page["width"]-40),fill="#93a6bf",font=("Segoe UI",11))]
                    self.labels[index] = ids
                if page["path"] is None:continue
                a = max(0,int((low-page["image_top"])/page["ratio"]))//self.TILE_HEIGHT
                b = min(page["source_height"],max(0,int((high-page["image_top"])/page["ratio"])+1))
                for tile in range(a,(b+self.TILE_HEIGHT-1)//self.TILE_HEIGHT):
                    key = index,tile
                    spec = page["signature"],page["width"],tile
                    needed[key] = spec
                    if key in self.tiles:continue
                    if spec in self.photos:
                        self.photos.move_to_end(spec);self._attach(key,spec,self.photos[spec])
                    else:
                        display_top = page["image_top"]+tile*self.TILE_HEIGHT*page["ratio"]
                        priority = 0 if top-self.TILE_HEIGHT*page["ratio"] <= display_top <= top+viewport else 1
                        requests.append((priority,abs(display_top-top),key,spec))
            self.needed = needed
            for key in list(self.tiles):
                if key not in needed:self.delete(self.tiles.pop(key)[0])
            for index in list(self.labels):
                if index not in visible:
                    for item in self.labels.pop(index):self.delete(item)
            valid = {(self.generation,key,spec) for key,spec in needed.items()}
            for token,future in list(self.pending.items()):
                if token not in valid and future.cancel():self.pending.pop(token,None)
            for _,_,key,spec in sorted(requests):
                token = self.generation,key,spec
                if token not in self.pending and len(self.pending)<6:
                    self.pending[token] = self.backend.submit(*spec)
            if self.on_position:self.on_position(*self.reading_anchor())
        finally:
            self._rendering = False;self.timings.append((time.perf_counter()-start)*1000)

    def _poll_tiles(self):
        self._poll_job = None
        if self._closed:return
        completed = False
        for token,future in list(self.pending.items()):
            if not future.done():continue
            completed = True
            self.pending.pop(token,None)
            generation,key,spec = token
            if future.cancelled() or generation!=self.generation or self.needed.get(key)!=spec:continue
            try:
                image = future.result()
                start = time.perf_counter()
                photo = self.photos.get(spec)
                if photo is None:
                    photo = ImageTk.PhotoImage(image,master=self)
                    amount = photo.width()*photo.height()*4
                    self.photos[spec] = photo;self.photo_bytes += amount
                while self.photo_bytes>self.photo_limit and self.photos:
                    _,old = self.photos.popitem(last=False);self.photo_bytes -= old.width()*old.height()*4
                self._attach(key,spec,photo)
                self.timings.append((time.perf_counter()-start)*1000)
            except Exception as exc:
                page = self.layout[key[0]]
                self.labels.setdefault(key[0],[]).append(self.create_text(page["x"]+20,page["image_top"]+45,text="Không mở được ảnh: "+str(exc),fill="#f0aa99",anchor="nw",width=max(100,page["width"]-40)))
                # Avoid repeatedly scheduling a failed tile until its page changes.
                self.tiles[key] = self.create_rectangle(0,0,0,0,outline=""),None
            break
        if completed:self.refresh_visible()
        self._poll_job = self.after(16,self._poll_tiles)

    def destroy(self):
        self._closed = True
        for job in (self._render_job,self._resize_job,self._scroll_job,self._poll_job):
            if job:
                try:self.after_cancel(job)
                except tk.TclError:pass
        self.backend.close();self.pending.clear();self.tiles.clear();self.photos.clear()
        super().destroy()
