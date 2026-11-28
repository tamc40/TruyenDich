"""TruyenDich: portable Windows comic reader with offline translation."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import shutil
import sys
import threading
import time
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

BOOT_STARTED = time.perf_counter()

from PIL import Image
from core import (Cancelled, AccessError, OfflineEngine, check_cancel, download_image, fetch_chapter,
                  new_session, render_translation, save_json, storage_path)
from viewer import ChapterView

from version import APP_VERSION as VERSION
LANGUAGES = {"Tự động": "auto", "Tiếng Anh": "en", "Tiếng Tây Ban Nha":"es", "Tiếng Pháp":"fr", "Tiếng Đức":"de", "Tiếng Ý":"it", "Tiếng Bồ Đào Nha":"pt", "Trung giản thể": "zh", "Trung phồn thể": "zt", "Tiếng Nhật": "ja", "Tiếng Hàn": "ko"}
BG, PANEL, CARD, INK, MUTED, ACCENT = "#101827", "#162236", "#20304a", "#e5edf7", "#93a6bf", "#55c4a8"


class Reader(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Truyện Dịch · Anh / Trung / Nhật / Hàn → Việt")
        self.geometry("1220x850")
        self.minsize(820, 540)
        self.configure(bg=BG)
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.busy = False
        self.engine = None
        self.chapter = None
        self.folder = None
        self.current = None
        self._bookmark_job = None
        self.job_id = 0
        self.focus_mode = False
        self.sidebar_visible = True
        self.url = tk.StringVar()
        self.status = tk.StringVar(value="Dán link chương truyện. Hỗ trợ E-Hentai, 18comic và các trang đọc ảnh phổ biến.")
        self.language = tk.StringVar(value="Tự động")
        self.original = tk.BooleanVar(value=False)
        self.zoom = tk.StringVar(value="Vừa ngang")
        self.reading_position = tk.StringVar(value="Cuộn chuột để đọc cả chương")
        self._build()
        self._drain_job=self.after(16, self._drain)
        self._restore_job=None
        if "--self-test" not in sys.argv and "--startup-probe" not in sys.argv:
            self._restore_job=self.after(180, self._restore_last)
        self.protocol("WM_DELETE_WINDOW", self._close)

    def _build(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=INK, font=("Segoe UI", 10))
        style.configure("TButton", background=CARD, foreground=INK, borderwidth=0, padding=(12,9), font=("Segoe UI",10))
        style.map("TButton", background=[("active", "#2b4264"), ("disabled", PANEL)], foreground=[("disabled", MUTED)])
        style.configure("Accent.TButton", background=ACCENT, foreground="#08261f", font=("Segoe UI Semibold",10))
        style.map("Accent.TButton", background=[("active", "#7bdfc5"), ("disabled", CARD)])
        style.configure("TEntry", fieldbackground=PANEL, foreground=INK, insertcolor=INK, padding=8)
        style.configure("TCombobox", fieldbackground=PANEL, foreground=INK, padding=5)
        style.map("TCombobox", fieldbackground=[("readonly",PANEL)], foreground=[("readonly",INK)])
        style.configure("TCheckbutton", background=BG, foreground=INK, font=("Segoe UI",10))
        style.map("TCheckbutton", background=[("active",BG)])
        style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=PANEL, borderwidth=0)
        self.header = tk.Frame(self,bg=BG)
        self.header.pack(fill="x",padx=14,pady=(10,7))
        tk.Label(self.header,text="TRUYỆN DỊCH",bg=BG,fg=INK,font=("Segoe UI Semibold",15)).pack(side="left")
        tk.Label(self.header,text="  Anh / Trung / Nhật / Hàn → Việt",bg=BG,fg=ACCENT,font=("Segoe UI",9)).pack(side="left",padx=10)
        self.tools = tk.Menu(self,tearoff=False,bg=PANEL,fg=INK,activebackground=CARD,activeforeground=INK)
        for text,command in (("Mở ảnh trên máy…",self.open_local),("Chương đã lưu…",self.open_history),("Lưu bản dịch…",self.export_chapter),("Sửa lời thoại…",self.edit_dialogue)):
            self.tools.add_command(label=text,command=command)
        ttk.Menubutton(self.header,text="Công cụ",menu=self.tools).pack(side="right")
        # Hidden action widgets retain one state source for both toolbar and menu.
        self.local = ttk.Button(self.header,command=self.open_local)
        self.history = ttk.Button(self.header,command=self.open_history)
        self.export = ttk.Button(self.header,command=self.export_chapter,state="disabled")
        self.edit = ttk.Button(self.header,command=self.edit_dialogue,state="disabled")
        self.toolbar = tk.Frame(self,bg=BG)
        self.toolbar.pack(fill="x",padx=14,pady=(0,8))
        self.entry = ttk.Entry(self.toolbar,textvariable=self.url,font=("Segoe UI",10))
        self.entry.pack(side="left",fill="x",expand=True,padx=(0,8))
        self.entry.bind("<Return>",lambda e:self.start_url())
        self.language_box = ttk.Combobox(self.toolbar,textvariable=self.language,values=list(LANGUAGES),width=14,state="readonly")
        self.language_box.pack(side="left",padx=(0,8))
        self.start = ttk.Button(self.toolbar,text="Mở & dịch",style="Accent.TButton",command=self.start_url)
        self.start.pack(side="left")
        self.reader_bar = tk.Frame(self,bg=BG)
        self.reader_bar.pack(fill="x",padx=14,pady=(0,6))
        self.sidebar_button = ttk.Button(self.reader_bar,text="Ẩn danh sách",command=self.toggle_sidebar)
        self.sidebar_button.pack(side="left",padx=(0,10))
        self.position_label = tk.Label(self.reader_bar,textvariable=self.reading_position,bg=BG,fg=MUTED,font=("Segoe UI",10))
        self.position_label.pack(side="left")
        self.focus_button = ttk.Button(self.reader_bar,text="Tập trung · F11",command=self.toggle_focus)
        self.focus_button.pack(side="right",padx=(8,0))
        ttk.Checkbutton(self.reader_bar,text="Ảnh gốc",variable=self.original,command=self.show_page).pack(side="right",padx=8)
        self.zoom_box = ttk.Combobox(self.reader_bar,textvariable=self.zoom,values=("Vừa ngang","70%","85%","100%","120%","150%"),width=10,state="readonly")
        self.zoom_box.pack(side="right")
        self.zoom_box.bind("<<ComboboxSelected>>",lambda e:self.show_page())
        self.body = tk.Frame(self,bg=BG)
        self.body.pack(fill="both",expand=True,padx=14,pady=(0,6))
        self.sidebar = tk.Frame(self.body,bg=PANEL,width=184)
        self.sidebar.pack(side="left",fill="y",padx=(0,10))
        self.sidebar.pack_propagate(False)
        self.chapter_title = tk.Label(self.sidebar,text="Chưa mở chương",wraplength=162,justify="left",anchor="w",bg=PANEL,fg=INK,font=("Segoe UI Semibold",10))
        self.chapter_title.pack(fill="x",padx=10,pady=10)
        self.page_list = tk.Listbox(self.sidebar,bg=PANEL,fg=INK,selectbackground="#2a6358",selectforeground="white",relief="flat",highlightthickness=0,font=("Segoe UI",9),activestyle="none")
        self.page_list.pack(fill="both",expand=True,padx=8)
        self.page_list.bind("<<ListboxSelect>>",self.select_page)
        nav = tk.Frame(self.sidebar,bg=PANEL)
        nav.pack(fill="x",padx=8,pady=8)
        self.prev = ttk.Button(nav,text="← Chương",command=lambda:self.navigate("previous"),state="disabled",padding=(3,8))
        self.prev.pack(side="left",fill="x",expand=True,padx=(0,4))
        self.next = ttk.Button(nav,text="Chương →",command=lambda:self.navigate("next"),state="disabled",padding=(3,8))
        self.next.pack(side="left",fill="x",expand=True)
        self.viewer = tk.Frame(self.body,bg=BG)
        self.viewer.pack(side="left",fill="both",expand=True)
        self.canvas = ChapterView(self.viewer,bg="#0b1220",on_position=self._reading_changed,on_zoom=self.change_zoom)
        scrollbar = ttk.Scrollbar(self.viewer,orient="vertical",command=self.canvas.scrollbar_yview)
        self.canvas.connect_scrollbar(scrollbar.set)
        scrollbar.pack(side="right",fill="y")
        horizontal = ttk.Scrollbar(self.viewer,orient="horizontal",command=self.canvas.xview)
        horizontal.pack(side="bottom",fill="x")
        self.canvas.configure(xscrollcommand=horizontal.set)
        self.canvas.pack(fill="both",expand=True)
        self.bind("<Control-Left>",lambda e:self.step_page(-1))
        self.bind("<Control-Right>",lambda e:self.step_page(1))
        self.bind("<F11>",lambda e:self.toggle_focus())
        self.bind("<Escape>",lambda e:self.toggle_focus(False))
        self.progress = ttk.Progressbar(self,maximum=100)
        self.progress.pack(fill="x",padx=14)
        self.footer = tk.Frame(self,bg=BG)
        self.footer.pack(fill="x",padx=14,pady=(5,8))
        self.status_label = tk.Label(self.footer,textvariable=self.status,bg=BG,fg=MUTED,font=("Segoe UI",9),anchor="w")
        self.status_label.pack(side="left",fill="x",expand=True)
        self.footer.bind("<Configure>",lambda e:self.status_label.configure(wraplength=max(200,e.width-150)))
        self.stop = ttk.Button(self.footer,text="Dừng",command=lambda:self.cancel.set(),state="disabled",padding=(8,4))
        self.stop.pack(side="right",padx=8)
        tk.Label(self.footer,text=f"v{VERSION}",bg=BG,fg=MUTED,font=("Segoe UI",9)).pack(side="right")
        self.canvas.create_text(400,170,text="Dán link chương truyện ở phía trên",fill=INK,font=("Segoe UI Semibold",19),tags="welcome")
        self.canvas.create_text(400,210,text="Lăn chuột để đọc cả chương. F11 để đọc tập trung.\nỨng dụng nhớ vị trí để lần sau đọc tiếp.",fill=MUTED,font=("Segoe UI",12),justify="center",tags="welcome")
        self.refresh_buttons()

    def toggle_sidebar(self):
        self.sidebar_visible = not self.sidebar_visible
        self._apply_sidebar()

    def _apply_sidebar(self):
        if self.sidebar_visible:
            self.sidebar.pack(side="left",fill="y",padx=(0,10),before=self.viewer)
        else:
            self.sidebar.pack_forget()
        self.sidebar_button.configure(text="Ẩn danh sách" if self.sidebar_visible else "Hiện danh sách")

    def toggle_focus(self, value=None):
        before=self.focus_mode
        self.focus_mode = not self.focus_mode if value is None else bool(value)
        if self.focus_mode and not before:self._focus_sidebar=self.sidebar_visible;self.sidebar_visible=False
        if not self.focus_mode and before:self.sidebar_visible=getattr(self,"_focus_sidebar",True)
        if self.focus_mode:
            self.header.pack_forget();self.toolbar.pack_forget()
        else:
            self.header.pack(fill="x",padx=14,pady=(10,7),before=self.reader_bar)
            self.toolbar.pack(fill="x",padx=14,pady=(0,8),before=self.reader_bar)
        self._apply_sidebar()
        self.attributes("-fullscreen",self.focus_mode)
        self.focus_button.configure(text="Thoát · Esc" if self.focus_mode else "Tập trung · F11")
        return "break"

    def _zoom_options(self):
        return (1.0,True) if self.zoom.get()=="Vừa ngang" else (float(self.zoom.get().rstrip("%"))/100,False)

    def change_zoom(self, direction):
        values=["70%","85%","100%","120%","150%"]
        current=values.index(self.zoom.get()) if self.zoom.get() in values else 2
        self.zoom.set(values[max(0,min(len(values)-1,current+direction))]);self.show_page()

    def set_busy(self, value):
        self.busy = value
        for widget in (self.start,self.local,self.history):
            widget.configure(state="disabled" if value else "normal")
        self.stop.configure(state="normal" if value else "disabled")
        self.entry.configure(state="disabled" if value else "normal")
        self.language_box.configure(state="disabled" if value else "readonly")
        self.refresh_buttons()

    def refresh_buttons(self):
        ready = bool(self.chapter and any(p.get("state")=="done" for p in self.chapter["pages"]))
        self.export.configure(state="normal" if ready and not self.busy else "disabled")
        current_ready = bool(self.chapter and self.current is not None and self.chapter["pages"][self.current].get("state")=="done")
        self.edit.configure(state="normal" if current_ready and not self.busy else "disabled")
        for index,widget in enumerate((self.local,self.history,self.export,self.edit)):
            self.tools.entryconfigure(index,state=str(widget["state"]))
        for kind, button in (("previous",self.prev),("next",self.next)):
            button.configure(state="normal" if self.chapter and self.chapter.get(kind) and not self.busy else "disabled")

    def start_url(self):
        if self.busy:
            return
        url = self.url.get().strip()
        if not url:
            messagebox.showinfo("Nhập link", "Dán link chương truyện hoặc bộ ảnh vào ô phía trên.",parent=self)
            return
        self._start_worker(url=url)

    def open_local(self):
        if self.busy:
            return
        files = filedialog.askopenfilenames(parent=self,title="Chọn ảnh truyện",filetypes=[("Ảnh truyện","*.jpg *.jpeg *.png *.webp *.bmp"),("Tất cả","*.*")])
        if files:
            self._start_worker(files=sorted(files,key=__import__("data").natural_key))

    def _start_worker(self, url=None, files=None):
        self.cancel = threading.Event()
        self.set_busy(True)
        self.status.set("Đang đọc danh sách ảnh…")
        self.progress["value"] = 0
        language=LANGUAGES.get(self.language.get(),"auto")
        self.job_id += 1
        threading.Thread(target=self._worker,args=(url,files,language,self.job_id),daemon=True).start()

    def _worker(self,url,files,language="auto",job_id=None):
        from pipeline import ChapterPipeline
        pipeline=ChapterPipeline(self.engine)
        def post(event):self.events.put(("job",job_id,event) if job_id is not None else event)
        pipeline.run(url,files,language,self.cancel,post)
        self.engine=pipeline.engine

    def _drain(self):
        if self._drain_job:self.after_cancel(self._drain_job)
        self._drain_job=None
        started=time.perf_counter()
        try:
            for _ in range(32):
                if time.perf_counter()-started>.008:break
                event=self.events.get_nowait()
                if event[0]=="job":
                    if event[1]!=self.job_id:continue
                    event=event[2]
                if event[0]=="chapter":
                    anchor=(0,0.0)
                    if self.folder and self.folder.resolve()==Path(event[2]).resolve():anchor=self.canvas.reading_anchor()
                    else:
                        try:
                            saved=json.loads((storage_path().parent/"reader-state.json").read_text(encoding="utf-8"))
                            if Path(saved.get("chapter_folder","")).resolve()==Path(event[2]).resolve():anchor=(saved["index"],saved["fraction"])
                        except (OSError,ValueError,KeyError,TypeError):pass
                    self.load_chapter(event[1],event[2],anchor)
                elif event[0] in ("page","source") and self.chapter:
                    index,page=event[1],event[2]
                    if event[0]=="source":self.chapter["pages"][index].update(page)
                    else:self.chapter["pages"][index]=page
                    self.page_list.delete(index);self.page_list.insert(index,self.page_label(index,self.chapter["pages"][index]))
                    self.canvas.page_updated(index)
                    self.refresh_buttons()
                elif event[0]=="status":self.status.set(event[1])
                elif event[0]=="progress":self.progress["value"]=event[1]
                elif event[0]=="done":self.status.set(event[1]);self.set_busy(False)
                elif event[0]=="error":
                    self.status.set("Không xử lý được chương. Có thể thử lại hoặc mở ảnh trên máy.");self.set_busy(False)
                    messagebox.showerror("Không thể dịch",event[1],parent=self)
        except queue.Empty:pass
        self._drain_job=self.after(16,self._drain)

    @staticmethod
    def page_label(index,page):
        state = {"done":f"Đã dịch · {page.get('dialogues',0)} đoạn","error":"Lỗi","pending":"Đang chờ","source":"Ảnh gốc · đang dịch"}.get(page.get("state"),"Đang chờ")
        return f"Ảnh {index+1:02}   {state}"

    def load_chapter(self,chapter,folder,anchor=(0,0.0)):
        self._save_bookmark()
        self.chapter,self.folder,self.current=chapter,Path(folder),None
        self.chapter_title.configure(text=chapter["title"])
        self.title(f"Truyện Dịch · {chapter['title']}")
        self.page_list.delete(0,"end")
        for index,page in enumerate(chapter["pages"]):
            self.page_list.insert("end",self.page_label(index,page))
        self.canvas.original=self.original.get()
        self.canvas.zoom,self.canvas.fit=self._zoom_options()
        self.canvas.set_chapter(chapter,folder,anchor)
        self.refresh_buttons()

    def select_page(self,event=None):
        selected=self.page_list.curselection()
        if selected:
            self.canvas.jump_to(selected[0])

    def step_page(self,delta):
        if not self.chapter:
            return
        index=max(0,min(len(self.chapter["pages"])-1,(self.current or 0)+delta))
        self.canvas.jump_to(index)

    def show_page(self,refresh=False):
        zoom,fit=self._zoom_options()
        self.canvas.set_options(self.original.get(),zoom,fit)
        if refresh and self.current is not None:
            self.canvas.page_updated(self.current)

    def _reading_changed(self,index,fraction):
        if getattr(self,"_destroying",False) or not self.chapter:
            return
        changed=self.current!=index
        self.current=index
        selected=self.page_list.curselection()
        if not selected or selected[0]!=index:
            self.page_list.selection_clear(0,"end")
            self.page_list.selection_set(index)
            self.page_list.see(index)
        self.reading_position.set(f"Ảnh {index+1} / {len(self.chapter['pages'])} · đọc cuộn")
        if changed:
            self.refresh_buttons()
        if self._bookmark_job:
            self.after_cancel(self._bookmark_job)
        self._bookmark_job=self.after(500,self._save_bookmark)

    def _save_bookmark(self):
        if self._bookmark_job:self.after_cancel(self._bookmark_job)
        self._bookmark_job=None
        if not self.chapter or not self.folder or not self.canvas.layout:
            return
        try:
            index,fraction=self.canvas.reading_anchor()
            save_json(storage_path().parent/"reader-state.json",{"chapter_folder":str(self.folder.resolve()),"index":index,"fraction":fraction,"zoom":self.zoom.get(),"original":self.original.get(),"language":self.language.get(),"sidebar":self.sidebar_visible})
        except (OSError,ValueError):
            logging.exception("Could not save reading position")

    def _restore_last(self):
        if self.busy or self.chapter:
            return
        try:
            state_path=storage_path().parent/"reader-state.json"
            state=json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
            file=Path(state["chapter_folder"])/"chapter.json" if state.get("chapter_folder") else None
            if file is None or not file.exists():
                files=list(storage_path().glob("*/chapter.json"))
                file=max(files,key=lambda item:item.stat().st_mtime) if files else None
                state={}
            if file is None:
                return
            meta=json.loads(file.read_text(encoding="utf-8"))
            if not meta.get("pages"):
                return
            if state.get("zoom") in ("Vừa ngang","70%","85%","100%","120%","150%"):
                self.zoom.set(state["zoom"])
            self.sidebar_visible=bool(state.get("sidebar",True));self._apply_sidebar()
            self.original.set(bool(state.get("original",False)))
            if state.get("language") in LANGUAGES:
                self.language.set(state["language"])
            self.load_chapter(meta,file.parent,(int(state.get("index",0)),float(state.get("fraction",0))))
            self.url.set(meta.get("url") or "")
            self.status.set("Đã mở lại chương đang đọc. Lăn chuột để đọc tiếp.")
        except (OSError,ValueError,KeyError,TypeError):
            logging.exception("Could not restore last chapter")

    def navigate(self,kind):
        if self.chapter and self.chapter.get(kind) and not self.busy:
            self.url.set(self.chapter[kind]);self.start_url()

    def open_history(self):
        entries=[]
        for file in storage_path().glob("*/chapter.json"):
            try:
                meta=json.loads(file.read_text(encoding="utf-8"))
                if any(p.get("state")=="done" for p in meta["pages"]):
                    entries.append((file.stat().st_mtime,file,meta))
            except (ValueError,OSError,KeyError):
                continue
        entries.sort(reverse=True,key=lambda item:item[0])
        if not entries:
            messagebox.showinfo("Chương đã lưu","Chưa có chương nào. Chương đã dịch sẽ tự lưu để đọc lại.",parent=self);return
        dialog=tk.Toplevel(self);dialog.title("Chương đã lưu");dialog.geometry("700x420");dialog.configure(bg=BG);dialog.transient(self)
        listing=tk.Listbox(dialog,bg=PANEL,fg=INK,selectbackground="#2a6358",font=("Segoe UI",11),highlightthickness=0)
        listing.pack(fill="both",expand=True,padx=14,pady=14)
        for _,file,meta in entries:
            label=next((label for label,code in LANGUAGES.items() if code==meta.get("language","en")),"Tiếng Anh")
            listing.insert("end",f"{meta['title']}  ·  {label}  ·  {sum(p.get('state')=='done' for p in meta['pages'])} ảnh")
        def open_selected():
            if listing.curselection():
                _,file,meta=entries[listing.curselection()[0]]
                self.load_chapter(meta,file.parent);self.url.set(meta.get("url") or "");self.status.set("Đang đọc chương đã lưu trên máy.");dialog.destroy()
        ttk.Button(dialog,text="Mở chương",style="Accent.TButton",command=open_selected).pack(pady=(0,14))
        listing.bind("<Double-Button-1>",lambda e:open_selected())

    def export_chapter(self):
        destination=filedialog.askdirectory(parent=self,title="Chọn nơi lưu các ảnh đã dịch")
        if not destination:return
        name="".join(c if c.isalnum() or c in " -_" else "_" for c in self.chapter["title"])[:85].strip() or "Chuong_truyen"
        target=Path(destination)/name
        target.mkdir(parents=True,exist_ok=True)
        try:
            count=0
            for index,page in enumerate(self.chapter["pages"]):
                if page.get("state")=="done":
                    source=self.folder/page['translated']
                    shutil.copy2(source,target/(f"{index+1:03}_tieng_viet"+source.suffix.lower()));count+=1
            save_json(target/"chuong.json",self.chapter)
            self.status.set(f"Đã lưu {count} ảnh tiếng Việt vào: {target}")
            messagebox.showinfo("Đã lưu",f"Đã lưu {count} ảnh tiếng Việt.\n\n{target}",parent=self)
        except OSError as exc:
            messagebox.showerror("Không thể lưu",str(exc),parent=self)

    def edit_dialogue(self):
        if self.current is None or self.busy:return
        page=self.chapter["pages"][self.current]
        if not page.get("details"):return
        from data import edit_context,save_edit
        context=edit_context(self.folder,self.current)
        groups=context["groups"]
        if not groups:
            messagebox.showinfo("Không có lời thoại","Không nhận diện được chữ trong ảnh này. Kiểm tra ngôn ngữ nguồn rồi thử lại.",parent=self);return
        dialog=tk.Toplevel(self);dialog.title("Sửa bản dịch của ảnh");dialog.geometry("690x460");dialog.configure(bg=BG);dialog.transient(self)
        current=[0]
        choice=ttk.Combobox(dialog,values=[f"Đoạn {i+1}: {g['source'][:65]}" for i,g in enumerate(groups)],state="readonly")
        choice.pack(fill="x",padx=16,pady=16);choice.current(0)
        source=tk.Label(dialog,bg=PANEL,fg=MUTED,wraplength=630,justify="left",anchor="w",font=("Segoe UI",11))
        source.pack(fill="x",padx=16,pady=(0,12))
        editor=tk.Text(dialog,bg=PANEL,fg=INK,insertbackground=INK,relief="flat",font=("Segoe UI",13),wrap="word",height=7)
        editor.pack(fill="both",expand=True,padx=16)
        def update_choice(event=None):
            if event:groups[current[0]]["translation"]=editor.get("1.0","end").strip()
            current[0]=choice.current();source.configure(text="Chữ gốc: "+groups[current[0]]["source"])
            editor.delete("1.0","end");editor.insert("1.0",groups[current[0]]["translation"])
        choice.bind("<<ComboboxSelected>>",update_choice);update_choice()
        def save():
            groups[current[0]]["translation"]=editor.get("1.0","end").strip()
            result=save_edit(context,groups)
            if self.folder and self.folder.resolve()==Path(result["folder"]):
                self.chapter["pages"][result["index"]]=result["page"]
                self.canvas.page_updated(result["index"])
            dialog.destroy();self.status.set("Đã lưu bản dịch vừa sửa.")
        ttk.Button(dialog,text="Lưu & chèn vào ảnh",style="Accent.TButton",command=save).pack(pady=16)

    def destroy(self):
        self._destroying=True
        for job in (self._drain_job,self._restore_job,self._bookmark_job):
            if job:
                try:self.after_cancel(job)
                except tk.TclError:pass
        self.update_idletasks()
        super().destroy()

    def _close(self):
        self.cancel.set();self._save_bookmark();self.destroy()


def ensure_qa_profile():
    """A QA executable must not silently reopen the production library."""
    if getattr(sys,'frozen',False) and ' QA ' in VERSION and not os.environ.get('TRUYENDICH_DATA'):
        os.environ['TRUYENDICH_DATA']=str(Path(sys.executable).resolve().parent.parent/'TruyenDich-QA-Data'/'v10'/'chapters')

def main():
    ensure_qa_profile()
    if "--self-test" in sys.argv:
        from selftest import run
        index=sys.argv.index("--self-test")
        target=Path(sys.argv[index+1]) if len(sys.argv)>index+1 else Path.cwd()/"self-test"
        try:
            run(target)
        except Exception:
            import traceback
            target.mkdir(parents=True,exist_ok=True)
            (target/"self-test-error.txt").write_text(traceback.format_exc(),encoding="utf-8")
            raise SystemExit(1)
        return
    logs=storage_path().parent
    logs.mkdir(parents=True,exist_ok=True)
    logging.basicConfig(filename=logs/"truyendich.log",level=logging.WARNING,encoding="utf-8",format="%(asctime)s %(levelname)s %(message)s")
    try:
        from webapp import run
        run()
    except Exception:
        logging.exception("Application startup failed")
        raise


if __name__=="__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    main()
