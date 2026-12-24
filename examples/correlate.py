"""Join open and close events. Match closes to the oldest open with the same stream and tag.
A close with no matching open is ignored. Return elapsed ticks in close order."""

from collections import defaultdict, deque


def durations(rows):
    pending = defaultdict(deque)
    result = []
    for stamp, stream, tag, kind in rows:
        key = stream, tag
        queue = pending[key]
        if kind == "open":
            queue.append(stamp)
        elif kind == "close" and queue:
            started = queue.pop()
            elapsed = stamp - started
            result.append(elapsed)
    return result
