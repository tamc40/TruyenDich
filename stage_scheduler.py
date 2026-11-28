"""Page boundaries remain the scheduling checkpoint; long-waiting jobs get a turn."""
import time
MAX_WAIT_SECONDS=15.

def ordered(jobs,reading,requested,now=None):
    now=time.monotonic() if now is None else now
    def key(job):
        age=max(0,now-job.get('model_served_at',job.get('queued_at',now)))
        return (0 if age>=MAX_WAIT_SECONDS else 1,
                job.get('chapter')!=reading,job.get('id')!=requested,-age)
    return sorted(jobs,key=key)
