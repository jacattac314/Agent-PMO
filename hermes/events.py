"""Thread-safe Server-Sent Events (SSE) broadcaster for live chat, approval, and run updates."""

from __future__ import annotations

import json
import queue
import threading
from typing import Any, Iterator

from hermes.redaction import redact_structure
from hermes.storage import utc_now_iso


class EventBus:
    """In-process pub/sub hub streaming redacted JSON payloads as SSE frames."""

    def __init__(self, *, max_queue_size: int = 100) -> None:
        self._max_queue_size = max_queue_size
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[str]] = set()
        self._recent: list[dict[str, Any]] = []

    def publish(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        envelope = {
            "ts": utc_now_iso(),
            "event": event_type,
            "data": redact_structure(payload, max_str_chars=1500),
        }
        frame = f"event: {event_type}\ndata: {json.dumps(envelope, separators=(',', ':'))}\n\n"
        with self._lock:
            self._recent.append(envelope)
            if len(self._recent) > 50:
                self._recent = self._recent[-50:]
            dead: list[queue.Queue[str]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(frame)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subscribers.discard(q)
        return envelope

    def recent_events(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent[-limit:])

    def subscribe(self, *, max_events: int | None = None, timeout: float = 15.0) -> Iterator[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=self._max_queue_size)
        with self._lock:
            self._subscribers.add(q)
        sent = 0
        try:
            yield ": connected\n\n"
            while True:
                if max_events is not None and sent >= max_events:
                    break
                try:
                    frame = q.get(timeout=timeout)
                    sent += 1
                    yield frame
                except queue.Empty:
                    yield ": keepalive\n\n"
                    if max_events is not None:
                        break
        finally:
            with self._lock:
                self._subscribers.discard(q)
