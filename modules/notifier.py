from __future__ import annotations

import logging

import requests


class ServerChanNotifier:
    """Send notifications via ServerChan Turbo API."""

    def __init__(self, send_key: str, timeout_seconds: int = 20) -> None:
        self.logger = logging.getLogger(self.__class__.__name__)
        self.send_key = (send_key or "").strip()
        self.timeout_seconds = timeout_seconds

    def send(self, title: str, desp: str = "") -> bool:
        if not self.send_key:
            self.logger.info("ServerChan key is empty. Skip notification.")
            return False

        url = f"https://sctapi.ftqq.com/{self.send_key}.send"
        payload = {"title": title[:128], "desp": desp[:12000]}
        try:
            resp = requests.post(url, data=payload, timeout=self.timeout_seconds)
            resp.raise_for_status()
            return True
        except Exception as exc:
            self.logger.error("ServerChan notify failed: %s", exc)
            return False
