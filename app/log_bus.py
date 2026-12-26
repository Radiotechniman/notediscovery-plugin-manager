"""Thread-safe ring-buffer log bus with SSE subscriber fan-out."""

from __future__ import annotations

import logging
import queue
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional


logger = logging.getLogger("ndpm")


class LogBus:
    """Stores recent structured log entries and fans them out to SSE listeners."""

    def __init__(self, max_entries: int = 500) -> None:
        self._lock = threading.RLock()
        self._entries: Deque[Dict[str, Any]] = deque(maxlen=max_entries)
        self._next_id: int = 1
        self._subscribers: List[queue.Queue] = []

    def emit(
        self,
        level: str,
        message: str,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        level_clean = level.lower()
        entry: Dict[str, Any] = {
            "id": 0,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level_clean,
            "message": message,
        }
        if meta:
            entry["meta"] = meta

        with self._lock:
            entry["id"] = self._next_id
            self._next_id += 1
            self._entries.append(entry)
            dead: List[queue.Queue] = []
            for sub in self._subscribers:
                try:
                    sub.put_nowait(entry)
                except queue.Full:
                    try:
                        sub.get_nowait()
                        sub.put_nowait(entry)
                    except queue.Empty:
                        dead.append(sub)
            for d in dead:
                if d in self._subscribers:
                    self._subscribers.remove(d)

        py_level = {
            "error": logging.ERROR,
            "warn": logging.WARNING,
            "warning": logging.WARNING,
            "success": logging.INFO,
            "info": logging.INFO,
            "debug": logging.DEBUG,
        }.get(level_clean, logging.INFO)
        logger.log(py_level, "%s", message)
        return entry

    def info(self, message: str, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.emit("info", message, meta)

    def success(self, message: str, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.emit("success", message, meta)

    def warn(self, message: str, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.emit("warn", message, meta)

    def error(self, message: str, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.emit("error", message, meta)

    def since(self, since_id: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            if since_id <= 0:
                return list(self._entries)
            return [e for e in self._entries if e["id"] > since_id]

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)
