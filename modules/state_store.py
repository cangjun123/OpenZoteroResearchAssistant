from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_ts(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class ProcessingStateStore:
    """Persistent local state for item processing lifecycle."""

    def __init__(
        self,
        path: str,
        retry_failed_items: bool = True,
        failed_retry_cooldown_seconds: int = 600,
        processing_stale_seconds: int = 7200,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.retry_failed_items = retry_failed_items
        self.failed_retry_cooldown_seconds = max(0, int(failed_retry_cooldown_seconds))
        self.processing_stale_seconds = max(30, int(processing_stale_seconds))
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = self._load()

    def decide(self, item_key: str) -> Tuple[bool, str]:
        """Return (should_process, reason)."""
        item = self._state.get("items", {}).get(item_key)
        if not item:
            return True, "new"

        status = item.get("status", "")
        now = datetime.now(timezone.utc)
        updated_at = _parse_iso_ts(item.get("updated_at", "")) or now
        age_seconds = (now - updated_at).total_seconds()

        if status == "analyzed":
            return False, "already_analyzed"

        if status == "processing":
            if age_seconds >= self.processing_stale_seconds:
                return True, "stale_processing_retry"
            return False, "still_processing"

        if status == "failed":
            if not self.retry_failed_items:
                return False, "failed_no_retry"
            if age_seconds < self.failed_retry_cooldown_seconds:
                return False, "failed_cooldown"
            return True, "failed_retry"

        return True, "unknown_status_retry"

    def mark_processing(self, item_key: str, title: str = "") -> None:
        with self._lock:
            items = self._state.setdefault("items", {})
            current = dict(items.get(item_key, {}))
            attempts = int(current.get("attempts", 0)) + 1
            items[item_key] = {
                **current,
                "item_key": item_key,
                "title": title or current.get("title", ""),
                "status": "processing",
                "attempts": attempts,
                "updated_at": _utc_now_iso(),
                "last_error": "",
            }
            self._save_locked()

    def mark_analyzed(self, item_key: str, note_path: str) -> None:
        with self._lock:
            items = self._state.setdefault("items", {})
            current = dict(items.get(item_key, {}))
            items[item_key] = {
                **current,
                "item_key": item_key,
                "status": "analyzed",
                "note_path": note_path,
                "updated_at": _utc_now_iso(),
                "last_error": "",
            }
            self._save_locked()

    def mark_failed(self, item_key: str, error_message: str) -> None:
        with self._lock:
            items = self._state.setdefault("items", {})
            current = dict(items.get(item_key, {}))
            items[item_key] = {
                **current,
                "item_key": item_key,
                "status": "failed",
                "updated_at": _utc_now_iso(),
                "last_error": (error_message or "")[:4000],
            }
            self._save_locked()

    def stats(self) -> Dict[str, int]:
        with self._lock:
            counts = {"analyzed": 0, "processing": 0, "failed": 0, "other": 0}
            items = self._state.get("items", {})
            for v in items.values():
                status = v.get("status", "")
                if status in counts:
                    counts[status] += 1
                else:
                    counts["other"] += 1
            return counts

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "updated_at": _utc_now_iso(), "items": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("state is not dict")
            data.setdefault("version", 1)
            data.setdefault("updated_at", _utc_now_iso())
            data.setdefault("items", {})
            return data
        except Exception:
            # Keep a safe fallback instead of crashing daemon startup.
            return {"version": 1, "updated_at": _utc_now_iso(), "items": {}}

    def _save_locked(self) -> None:
        self._state["updated_at"] = _utc_now_iso()
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)
