from __future__ import annotations

import io
import json
import logging
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional

import requests

SUCCESS_STATES = {"success", "completed", "done", "finished"}
FAILED_STATES = {"failed", "error", "cancelled", "canceled", "timeout"}


class MinerUClient:
    """Client for MinerU upload + polling + markdown retrieval flow."""

    def __init__(
        self,
        api_url: str,
        upload_endpoint: str = "/tasks/upload",
        status_endpoint: str = "/tasks/{task_id}",
        result_endpoint: str = "/tasks/{task_id}/markdown",
        poll_interval_seconds: int = 15,
        timeout_seconds: int = 1800,
        connect_timeout_seconds: int = 10,
        upload_timeout_seconds: int = 300,
        request_timeout_seconds: int = 60,
    ) -> None:
        self.logger = logging.getLogger(self.__class__.__name__)
        self.api_url = api_url.rstrip("/")
        self.upload_endpoint = upload_endpoint
        self.status_endpoint = status_endpoint
        self.result_endpoint = result_endpoint
        self.poll_interval_seconds = poll_interval_seconds
        self.timeout_seconds = timeout_seconds
        self.connect_timeout_seconds = connect_timeout_seconds
        self.upload_timeout_seconds = upload_timeout_seconds
        self.request_timeout_seconds = request_timeout_seconds
        self._inline_markdown: Dict[str, str] = {}

    def upload_file(self, file_path: Path) -> str:
        """Upload PDF and return task_id."""
        if not file_path.exists():
            raise FileNotFoundError(f"PDF file not found: {file_path}")

        url = self._build_url(self.upload_endpoint)
        upload_variants = [
            (
                "file",
                {
                    "backend": "pipeline",
                    "return_md": "true",
                    "return_images": "false",
                    "return_content_list": "false",
                    "response_format_zip": "false",
                },
            ),
            (
                "files",
                {
                    "backend": "pipeline",
                    "return_md": "true",
                    "return_images": "true",
                    "return_content_list": "false",
                    "response_format_zip": "true",
                },
            ),
        ]
        if "file_parse" in self.upload_endpoint:
            upload_variants = [upload_variants[1], upload_variants[0]]
        last_error: Optional[str] = None

        for field_name, data in upload_variants:
            with file_path.open("rb") as f:
                if field_name == "file":
                    files: Any = {"file": (file_path.name, f, "application/pdf")}
                else:
                    files = [("files", (file_path.name, f, "application/pdf"))]

                try:
                    resp = requests.post(
                        url,
                        files=files,
                        data=data,
                        timeout=(self.connect_timeout_seconds, self.upload_timeout_seconds),
                    )
                except requests.exceptions.ReadTimeout:
                    last_error = (
                        "upload read timeout. "
                        f"Increase MINERU_UPLOAD_TIMEOUT_SECONDS (current={self.upload_timeout_seconds})."
                    )
                    continue
                except requests.RequestException as exc:
                    last_error = f"request error: {exc}"
                    continue

            if resp.status_code in {400, 404, 405, 415, 422}:
                last_error = f"{resp.status_code} {resp.text[:200]}"
                continue

            resp.raise_for_status()

            # Some MinerU deployments return markdown (or zip with markdown) directly.
            direct_markdown = self._extract_markdown_from_response(resp)
            if direct_markdown:
                task_id = f"inline-{uuid.uuid4().hex}"
                self._inline_markdown[task_id] = direct_markdown
                return task_id

            payload = self._safe_json(resp)
            task_id = self._extract_task_id(payload)
            if task_id:
                return task_id

            last_error = f"no task_id in response: {payload}"

        raise RuntimeError(f"MinerU upload failed for {file_path.name}: {last_error}")

    def wait_for_result(self, task_id: str) -> Dict[str, Any]:
        """Poll task status until success/failure/timeout."""
        if task_id in self._inline_markdown:
            return {"status": "success", "task_id": task_id}

        deadline = time.time() + self.timeout_seconds
        url = self._build_url(self.status_endpoint.format(task_id=task_id))

        while time.time() < deadline:
            resp = requests.get(
                url,
                timeout=(self.connect_timeout_seconds, self.request_timeout_seconds),
            )
            resp.raise_for_status()

            payload = self._safe_json(resp)
            status = str(self._extract_status(payload)).lower()

            # Some deployments return full result payload at status endpoint.
            markdown = self._extract_markdown_from_payload(payload)
            if markdown and status in {"", "none", "null"}:
                self._inline_markdown[task_id] = markdown
                return {"status": "success", "task_id": task_id}

            if status in SUCCESS_STATES:
                return payload
            if status in FAILED_STATES:
                message = (
                    self._extract_by_keys(payload, ["message", "error", "detail"])
                    or "MinerU task failed"
                )
                raise RuntimeError(f"MinerU task {task_id} failed: {message}")

            time.sleep(self.poll_interval_seconds)

        raise TimeoutError(f"MinerU task timeout after {self.timeout_seconds}s: {task_id}")

    def get_markdown(self, task_id: str) -> str:
        """Fetch markdown for completed task."""
        if task_id in self._inline_markdown:
            return self._inline_markdown[task_id]

        url = self._build_url(self.result_endpoint.format(task_id=task_id))
        resp = requests.get(
            url,
            timeout=(self.connect_timeout_seconds, self.request_timeout_seconds),
        )
        resp.raise_for_status()

        markdown = self._extract_markdown_from_response(resp)
        if markdown:
            return markdown

        payload = self._safe_json(resp)
        markdown = self._extract_markdown_from_payload(payload)
        if markdown:
            return markdown
        raise RuntimeError(f"No markdown field found in MinerU result for task {task_id}")

    def parse_pdf(self, file_path: Path) -> str:
        task_id = self.upload_file(file_path)
        self.wait_for_result(task_id)
        return self.get_markdown(task_id)

    def _build_url(self, endpoint: str) -> str:
        if endpoint.startswith("http://") or endpoint.startswith("https://"):
            return endpoint
        if not endpoint.startswith("/"):
            endpoint = "/" + endpoint
        return f"{self.api_url}{endpoint}"

    def _extract_task_id(self, payload: Dict[str, Any]) -> Optional[str]:
        return self._extract_by_keys(
            payload,
            [
                "task_id",
                "id",
                "job_id",
                "data.task_id",
                "data.id",
                "result.task_id",
                "result.id",
            ],
        )

    def _extract_status(self, payload: Dict[str, Any]) -> Any:
        return self._extract_by_keys(
            payload,
            ["status", "state", "task_status", "data.status", "result.status"],
        )

    def _extract_markdown_from_payload(self, payload: Dict[str, Any]) -> Optional[str]:
        return self._extract_by_keys(
            payload,
            ["markdown", "md", "content", "data.markdown", "result.markdown"],
        )

    def _extract_markdown_from_response(self, resp: requests.Response) -> Optional[str]:
        content_type = (resp.headers.get("Content-Type") or "").lower()

        if "text/markdown" in content_type or "text/plain" in content_type:
            text = resp.text.strip()
            return text or None

        if "application/zip" in content_type:
            return self._extract_markdown_from_zip(resp.content)

        if "application/json" in content_type:
            payload = self._safe_json(resp)
            return self._extract_markdown_from_payload(payload)

        # Last-resort: plain text body maybe markdown.
        text = resp.text.strip()
        if text.startswith("#") or text.startswith("---") or "\n" in text:
            return text
        return None

    def _extract_markdown_from_zip(self, payload: bytes) -> Optional[str]:
        try:
            with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
                md_names = [n for n in zf.namelist() if n.lower().endswith(".md")]
                if not md_names:
                    return None
                with zf.open(md_names[0], "r") as f:
                    return f.read().decode("utf-8", errors="ignore")
        except Exception as exc:
            self.logger.error("Failed to parse MinerU zip payload: %s", exc)
            return None

    def _safe_json(self, resp: requests.Response) -> Dict[str, Any]:
        try:
            data = resp.json()
            if isinstance(data, dict):
                return data
            return {"data": data}
        except json.JSONDecodeError:
            return {}

    def _extract_by_keys(self, payload: Dict[str, Any], keys: list[str]) -> Optional[Any]:
        for path in keys:
            current: Any = payload
            ok = True
            for part in path.split("."):
                if not isinstance(current, dict) or part not in current:
                    ok = False
                    break
                current = current[part]
            if ok and current not in (None, ""):
                return current
        return None
