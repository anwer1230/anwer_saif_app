# -*- coding: utf-8 -*-
"""
task_events.py: إدارة إشعارات المهام عبر SSE بشكل آمن مع Threads في Flask.
كل مهمة لها task_id، والواجهة تشترك عبر EventSource لتستقبل الحالات:
processing -> done / error
"""

import json
import queue
import threading
from collections import defaultdict
from typing import Any, Dict, Generator, List

_LOCK = threading.Lock()
_SUBSCRIBERS: Dict[str, List[queue.Queue]] = defaultdict(list)
# نحتفظ بآخر حدث لكل مهمة لفترة قصيرة حتى لا تضيع الأحداث السريعة قبل اتصال EventSource
_LAST_EVENTS: Dict[str, List[Dict[str, Any]]] = {}
_MAX_CACHED_TASKS = 100


def publish(task_id: str, event: Dict[str, Any]) -> None:
    """إرسال حدث لكل المشتركين في task_id وتخزينه في السجل المؤقت للمهمة."""
    with _LOCK:
        buf = _LAST_EVENTS.setdefault(task_id, [])
        buf.append(event)
        if len(buf) > 30:
            del buf[:-30]
        if len(_LAST_EVENTS) > _MAX_CACHED_TASKS:
            oldest_key = next(iter(_LAST_EVENTS))
            _LAST_EVENTS.pop(oldest_key, None)
        queues = list(_SUBSCRIBERS.get(task_id, []))

    for q in queues:
        try:
            q.put_nowait(event)
        except queue.Full:
            pass


def subscribe(task_id: str, timeout: float = 300.0) -> Generator[str, None, None]:
    """مولّد SSE يبث أحداث المهمة task_id بصيغة data: {...}\\n\\n."""
    q: queue.Queue = queue.Queue(maxsize=100)
    with _LOCK:
        cached = list(_LAST_EVENTS.get(task_id, []))
        _SUBSCRIBERS[task_id].append(q)

    # أرسل الأحداث المخزّنة مسبقاً إن بدأت المهمة قبل اتصال المتصفح
    already_terminal = False
    try:
        for ev in cached:
            yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            if ev.get("status") in ("done", "error"):
                already_terminal = True
                break

        if already_terminal:
            return

        # نبضة ترحيب أولية لتأكيد فتح الاتصال
        if not cached:
            yield f"data: {json.dumps({'status': 'connected', 'message': 'متصل بخط المتابعة المباشر...'}, ensure_ascii=False)}\n\n"

        import time
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                ev = q.get(timeout=15.0)
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                if ev.get("status") in ("done", "error"):
                    break
            except queue.Empty:
                # keep-alive comment
                yield ": ping\n\n"
    finally:
        with _LOCK:
            subs = _SUBSCRIBERS.get(task_id)
            if subs and q in subs:
                subs.remove(q)
            if subs is not None and not subs:
                _SUBSCRIBERS.pop(task_id, None)
