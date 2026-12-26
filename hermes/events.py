"""Thread-safe Server-Sent Events (SSE) broadcaster for live chat, approval, and run updates."""

from __future__ import annotations

import json
import queue
import threading
from typing import Any, Iterator

from hermes.redaction import redact_structure
from hermes.storage import utc_now_iso


class EventBus:
    """In-process pub/sub hub streaming redacted JSON payloads as SSE frames with `Last-Event-ID` replay."""

    def __init__(self, *, max_queue_size: int = 100, replay_buffer_size: int = 200) -> None:
        self._max_queue_size = max_queue_size
        self._replay_buffer_size = max(10, replay_buffer_size)
        self._lock = threading.Lock()
        self._seq = 0
        self._subscribers: set[queue.Queue[str]] = set()
        self._recent: list[tuple[int, dict[str, Any], str]] = []

    def publish(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            event_id = self._seq
            envelope = {
                "id": event_id,
                "ts": utc_now_iso(),
                "event": event_type,
                "data": redact_structure(payload, max_str_chars=1500),
            }
            frame = f"id: {event_id}\nevent: {event_type}\ndata: {json.dumps(envelope, separators=(',', ':'))}\n\n"
            self._recent.append((event_id, envelope, frame))
            if len(self._recent) > self._replay_buffer_size:
                self._recent = self._recent[-self._replay_buffer_size :]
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
            return [env for _, env, _ in self._recent[-limit:]]

    def replay_since(self, last_event_id: int) -> list[str]:
        """Return serialized SSE frames with `id > last_event_id`."""
        with self._lock:
            return [frame for eid, _, frame in self._recent if eid > last_event_id]

    def subscribe(
        self,
        *,
        max_events: int | None = None,
        timeout: float = 15.0,
        last_event_id: int | str | None = None,
    ) -> Iterator[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=self._max_queue_size)
        replay_frames: list[str] = []
        parsed_last_id: int | None = None
        if last_event_id is not None and str(last_event_id).strip().isdigit():
            parsed_last_id = int(str(last_event_id).strip())

        with self._lock:
            if parsed_last_id is not None:
                replay_frames = [frame for eid, _, frame in self._recent if eid > parsed_last_id]
            self._subscribers.add(q)
        sent = 0
        try:
            yield ": connected\n\n"
            for frame in replay_frames:
                if max_events is not None and sent >= max_events:
                    return
                sent += 1
                yield frame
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

