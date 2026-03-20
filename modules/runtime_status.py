from __future__ import annotations

import copy
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RuntimeStatusStore:
    """Persist lightweight daemon runtime status for external inspection."""

    def __init__(self, path: str, log_file: str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.log_file = str(log_file)
        self._lock = threading.Lock()
        self._state = self._load()

    def mark_started(
        self,
        *,
        scan_interval_seconds: int,
        scan_use_tag: bool,
        scan_tag: str,
        scan_limit: int,
        run_once: bool,
        ignore_local_state: bool,
        web: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = _utc_now_iso()
        payload = {
            "version": 1,
            "pid": os.getpid(),
            "cwd": str(Path.cwd()),
            "log_file": self.log_file,
            "started_at": now,
            "last_heartbeat_at": now,
            "stopped_at": "",
            "status": "starting",
            "message": "Daemon is starting.",
            "next_sleep_seconds": 0,
            "last_error": "",
            "scan": {
                "interval_seconds": int(scan_interval_seconds),
                "use_tag": bool(scan_use_tag),
                "tag": scan_tag if scan_use_tag else "",
                "limit": int(scan_limit),
                "run_once": bool(run_once),
                "ignore_local_state": bool(ignore_local_state),
            },
            "web": web or {"enabled": False},
            "current_item": {},
            "last_scan": {
                "candidate_count": 0,
                "selected_key": "",
                "skipped_reasons": {},
            },
            "last_completed_item": {},
            "last_failed_item": {},
            "local_state_stats": {},
        }
        self._replace(payload)

    def mark_idle(
        self,
        *,
        message: str,
        sleep_seconds: int = 0,
        candidate_count: int = 0,
        selected_key: str = "",
        skipped_reasons: Optional[Dict[str, int]] = None,
        local_state_stats: Optional[Dict[str, int]] = None,
    ) -> None:
        self._update(
            status="idle",
            message=message,
            stopped_at="",
            current_item={},
            next_sleep_seconds=max(0, int(sleep_seconds)),
            last_scan={
                "candidate_count": int(candidate_count),
                "selected_key": selected_key,
                "skipped_reasons": skipped_reasons or {},
            },
            local_state_stats=local_state_stats or {},
        )

    def mark_processing(
        self,
        *,
        item_key: str,
        title: str,
        candidate_count: int = 0,
        skipped_reasons: Optional[Dict[str, int]] = None,
    ) -> None:
        self._update(
            status="processing",
            message=f"Processing {item_key}",
            stopped_at="",
            current_item={
                "item_key": item_key,
                "title": title,
            },
            next_sleep_seconds=0,
            last_scan={
                "candidate_count": int(candidate_count),
                "selected_key": item_key,
                "skipped_reasons": skipped_reasons or {},
            },
        )

    def mark_success(
        self,
        *,
        item_key: str,
        title: str,
        note_path: str,
        local_state_stats: Optional[Dict[str, int]] = None,
    ) -> None:
        self._update(
            status="idle",
            message=f"Completed {item_key}",
            current_item={},
            next_sleep_seconds=0,
            last_completed_item={
                "item_key": item_key,
                "title": title,
                "note_path": note_path,
                "updated_at": _utc_now_iso(),
            },
            local_state_stats=local_state_stats or {},
        )

    def mark_failed(
        self,
        *,
        item_key: str,
        title: str,
        error_message: str,
        local_state_stats: Optional[Dict[str, int]] = None,
    ) -> None:
        self._update(
            status="failed",
            message=f"Last item failed: {item_key}",
            current_item={},
            next_sleep_seconds=0,
            last_failed_item={
                "item_key": item_key,
                "title": title,
                "error": (error_message or "")[:4000],
                "updated_at": _utc_now_iso(),
            },
            local_state_stats=local_state_stats or {},
        )

    def mark_error(
        self,
        *,
        message: str,
        error_message: str,
        retry_in_seconds: int,
        local_state_stats: Optional[Dict[str, int]] = None,
    ) -> None:
        self._update(
            status="error",
            message=message,
            current_item={},
            next_sleep_seconds=max(0, int(retry_in_seconds)),
            last_error=(error_message or "")[:4000],
            local_state_stats=local_state_stats or {},
        )

    def mark_stopped(
        self,
        *,
        reason: str,
        local_state_stats: Optional[Dict[str, int]] = None,
    ) -> None:
        self._update(
            status="stopped",
            message=reason,
            stopped_at=_utc_now_iso(),
            current_item={},
            next_sleep_seconds=0,
            local_state_stats=local_state_stats or {},
        )

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("runtime status is not a dict")
            return data
        except Exception:
            return {}

    def _replace(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            self._state = payload
            self._save_locked()

    def _update(self, **fields: Any) -> None:
        with self._lock:
            self._state.setdefault("version", 1)
            self._state.setdefault("pid", os.getpid())
            self._state.setdefault("cwd", str(Path.cwd()))
            self._state.setdefault("log_file", self.log_file)
            self._state.setdefault("started_at", _utc_now_iso())
            self._state.update(fields)
            self._state["last_heartbeat_at"] = _utc_now_iso()
            self._save_locked()

    def _save_locked(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)
