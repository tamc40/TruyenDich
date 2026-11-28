"""Shared monotonic timestamps; overlapping spans are never summed as chapter wall time."""
import os
import platform
import time
import uuid

def tick():return time.perf_counter(),time.process_time()
def span(name,started,**metadata):
    end,cpu=tick()
    return {'stage':name,'pid':os.getpid(),'start':started[0],'end':end,'wall_seconds':end-started[0],'process_cpu_seconds':max(0,cpu-started[1]),**metadata}
def environment(**metadata):
    import psutil
    from version import APP_VERSION
    from gpu_runtime import MODEL_ID,PROMPT_VERSION
    import hashlib
    from pathlib import Path
    fingerprints={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (Path(__file__).parent/name for name in ('core.py','pipeline.py','gpu_runtime.py','process_engine.py','webapp.py','display_cache.py')) if p.is_file()}
    return {'session_id':uuid.uuid4().hex,'version':APP_VERSION,'model_id':MODEL_ID,'prompt_version':PROMPT_VERSION,'source_sha256':fingerprints,'platform':platform.platform(),'cpu':platform.processor(),'physical_cores':psutil.cpu_count(logical=False),'logical_cores':psutil.cpu_count(),'ram_bytes':psutil.virtual_memory().total,'clock':'perf_counter shared across local processes; CPU spans may overlap with prefetch','pid':os.getpid(),**metadata}
