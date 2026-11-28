"""Bounded pauses between stages, never cancelling an active model request."""
import os
import time


def set_process_priority(pid,smooth):
    if os.name!='nt':return
    import psutil
    try:psutil.Process(pid).nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if smooth else psutil.NORMAL_PRIORITY_CLASS)
    except (psutil.NoSuchProcess,psutil.AccessDenied):pass


def yield_reader(until,profile,cancel,maximum=2.0):
    started=time.monotonic()
    if until is None or profile is None:return 0.
    while profile.value==0 and time.monotonic()<until.value and time.monotonic()-started<maximum:
        if cancel.wait(.025):
            from core import Cancelled
            raise Cancelled()
    return time.monotonic()-started
