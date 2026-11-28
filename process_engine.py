"""Isolate model startup/OCR from the reader HTTP/API interpreter."""
import multiprocessing as mp
import threading
import time

class WorkerCrashed(RuntimeError):
    """Only loss of this application's own worker permits one bounded restart."""

def worker(connection,cancel,closed,language,gpu_configuration=None,reader_until=None,profile=None):
    from core import OfflineEngine,Cancelled
    engine=None
    def before_gpu():
        from runtime_policy import yield_reader
        waited=yield_reader(reader_until,profile,cancel)
        if engine:engine.reader_wait_seconds+=waited
        connection.send(('gpu_request',None))
    try:
        while not closed.is_set():
            if not connection.poll(.05):continue
            request=connection.recv()
            if request is None:break
            if request==('cancel_prefetch',):
                if engine:engine.cancel_prefetch()
                continue
            try:
                from runtime_policy import yield_reader
                yield_reader(reader_until,profile,cancel)
                import cv2
                cv2.setNumThreads(2 if profile is None or profile.value==0 else 4)
                if engine is None:
                    engine=OfflineEngine(language,gpu_configuration=gpu_configuration,on_gpu_request=before_gpu)
                    engine.reader_until=reader_until;engine.performance_profile=profile
                source,target,*rest=request
                groups=engine.process(source,target,cancel,next_source=rest[0] if rest else None,force_ocr=bool(rest[1]) if len(rest)>1 else False,preserve_groups=rest[2] if len(rest)>2 else None,resume_ocr=bool(rest[3]) if len(rest)>3 else False,reuse_ocr=rest[4] if len(rest)>4 else None)
                connection.send(("ok",groups,engine.stats))
            except Cancelled:connection.send(("cancelled",None))
            except Exception as exc:
                import traceback
                connection.send(("error",str(exc),traceback.format_exc()))
    except (EOFError,BrokenPipeError,OSError):pass
    finally:
        if engine:engine.close()
        connection.close()

class ProcessEngine:
    @property
    def healthy(self):return self.process_handle.is_alive() and not self.closed.is_set()
    def __init__(self,language,gpu_configuration=None,on_cancel=None,performance='smooth'):
        self.language=language;self.context=mp.get_context("spawn")
        self.connection,child=self.context.Pipe();self.cancel=self.context.Event();self.closed=self.context.Event()
        self.on_cancel=on_cancel
        self.reader_until=self.context.Value('d',0.0);self.performance_profile=self.context.Value('i',0 if performance=='smooth' else 1)
        self.gpu_request_started=threading.Event()
        self.process_handle=self.context.Process(target=worker,args=(child,self.cancel,self.closed,language,gpu_configuration,self.reader_until,self.performance_profile),name="TruyenDich-OCR",daemon=True)
        self.process_handle.start();child.close();self.lock=threading.Lock();self.stats={"child_pid":self.process_handle.pid}
        self.set_policy(performance)
    def set_policy(self,performance):
        from runtime_policy import set_process_priority
        self.performance_profile.value=0 if performance=='smooth' else 1
        set_process_priority(self.process_handle.pid,performance=='smooth')
    def reader_activity(self,until):
        self.reader_until.value=until
    supports_prefetch=True
    supports_analysis_cache=True
    supports_region_resume=True
    supports_retranslation=True
    def cancel_prefetch(self):
        with self.lock:
            try:
                if self.process_handle.is_alive() and not self.closed.is_set():self.connection.send(('cancel_prefetch',))
            except (OSError,ValueError,BrokenPipeError):pass
    def process(self,source,target,cancel,next_source=None,force_ocr=False,preserve_groups=None,resume_ocr=False,reuse_ocr=None):
        from core import Cancelled
        import logging
        with self.lock:
            if not self.process_handle.is_alive():raise WorkerCrashed("Tiến trình OCR đã dừng; cần khởi động lại bộ dịch.")
            self.cancel.clear();self.gpu_request_started.clear();cancelled=False;cancel_started=None
            try:self.connection.send((source,target,next_source,force_ocr,preserve_groups,resume_ocr,reuse_ocr))
            except (EOFError,BrokenPipeError,OSError) as exc:
                if cancel.is_set():raise Cancelled() from exc
                raise WorkerCrashed('Mất kết nối với tiến trình OCR; phần đã lưu vẫn được giữ.') from exc
            while True:
                if cancel.is_set():
                    self.cancel.set();cancelled=True
                    if cancel_started is None:
                        cancel_started=time.monotonic()
                        if self.on_cancel:self.on_cancel()
                    if time.monotonic()-cancel_started>3:
                        self.close();raise Cancelled()
                if self.connection.poll(.02):
                    try:result=self.connection.recv()
                    except (EOFError,BrokenPipeError,OSError) as exc:
                        if cancel.is_set():raise Cancelled() from exc
                        raise WorkerCrashed('Tiến trình OCR đóng kết nối bất ngờ; phần đã lưu vẫn được giữ.') from exc
                    if result[0]=='gpu_request':self.gpu_request_started.set();continue
                    if cancelled or result[0]=="cancelled":raise Cancelled()
                    if result[0]=="error":logging.error("OCR child: %s",result[2]);raise ValueError(result[1])
                    startup=self.stats.get('startup_fallback_reason')
                    self.stats={"child_pid":self.process_handle.pid,**(result[2] if len(result)>2 else {})}
                    if startup:self.stats['startup_fallback_reason']=startup;self.stats['fallback_reason']=startup
                    return result[1]
                if not self.process_handle.is_alive():
                    if cancelled:raise Cancelled()
                    raise WorkerCrashed("OCR dừng bất ngờ. Phần đã lưu vẫn được giữ; bấm Dịch tiếp.")
                if self.closed.is_set():raise Cancelled()
    def close(self):
        self.cancel.set();self.closed.set();self.process_handle.join(timeout=.4)
        if self.process_handle.is_alive():
            # Only this application's own OCR child; atomic file replacement keeps
            # the last committed chapter valid even if a model call will not stop.
            self.process_handle.terminate();self.process_handle.join(timeout=1)
        self.connection.close()
