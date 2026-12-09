"""Stream bounded work counters from a layer or mux subprocess."""
import json
import time

enabled = False
_last = (None, 0.0)


def report(key, label, done, total):
    global _last
    if not enabled or total <= 0:
        return
    now = time.monotonic()
    if _last[0] == key and done < total and now - _last[1] < 1:
        return
    _last = (key, now)
    print("mel_progress " + json.dumps([key, label, done, total]), flush=True)
