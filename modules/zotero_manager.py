from __future__ import annotations

import copy
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urljoin, urlparse

import requests
from pyzotero import zotero

NON_PAPER_TYPES = {"attachment", "note", "annotation"}
REDIRECT_CODES = {301, 302, 303, 307, 308}
WINDOWS_DRIVE_PATH = re.compile(r"^/[A-Za-z]:/")
SCAN_PAGE_SIZE = 100


class ZoteroClient:
    """Zotero operations: scan/lock/finalize and local PDF path resolution."""

    def __init__(
        self,
        library_id: str,
        library_type: str,
        api_key: str,
        storage_root: str,
        local_api_url: str,
        use_local_api: bool,
        pending_tag: str = "",
        processing_tag: str = "",
        analyzed_tag: str = "",
        failed_tag: str = "",
        request_timeout: int = 60,
    ) -> None:
        self.logger = logging.getLogger(self.__class__.__name__)
        self.library_id = str(library_id)
        self.library_type = library_type
        self.storage_root = Path(storage_root).expanduser() if storage_root else None
        self.local_api_url = local_api_url.rstrip("/")
        self.pending_tag = pending_tag
        self.processing_tag = processing_tag
        self.analyzed_tag = analyzed_tag
        self.failed_tag = failed_tag
        self.request_timeout = request_timeout
        self.use_local_api = use_local_api
        self.api_key = api_key or ""

        # Read client: local API is fast and works well for scanning and attachment lookup.
        self.read_client = zotero.Zotero(
            self.library_id,
            self.library_type,
            api_key=api_key or "",
            local=use_local_api,
        )

        # Write client: local Zotero API (23119) does not support PATCH/PUT item updates.
        # If local mode is enabled, we prepare a web API client for tag updates.
        self.write_client = None
        if self.api_key and use_local_api:
            self.write_client = zotero.Zotero(
                self.library_id,
                self.library_type,
                api_key=self.api_key,
                local=False,
            )
        elif not use_local_api:
            self.write_client = self.read_client

        self.supports_tag_update = self.write_client is not None

    def scan_items(self, limit: int = 20, tag: Optional[str] = None) -> List[Dict[str, Any]]:
        """Find top-level paper items sorted by dateModified desc.

        - If tag is set, query by tag.
        - If tag is empty/None, scan top-level items without tag filter.
        """
        items: List[Dict[str, Any]]
        tag = (tag or "").strip()
        limit = int(limit)

        if tag:
            try:
                # NOTE: pyzotero defaults to limit=100 when limit is omitted.
                # We page explicitly so SCAN_LIMIT<=0 can truly scan all tagged items.
                items = []
                start = 0
                while True:
                    page_limit = SCAN_PAGE_SIZE
                    if limit > 0:
                        remaining = limit - len(items)
                        if remaining <= 0:
                            break
                        page_limit = min(SCAN_PAGE_SIZE, remaining)

                    batch = self.read_client.items(
                        tag=tag,
                        start=start,
                        limit=page_limit,
                        sort="dateModified",
                        direction="desc",
                    )
                    if not batch:
                        break
                    items.extend(batch)
                    start += len(batch)

                    if len(batch) < page_limit:
                        break
            except Exception as exc:
                self.logger.warning("Tag query failed, fallback to full scan: %s", exc)
                raw_items = self.read_client.everything(self.read_client.top())
                items = [it for it in raw_items if self._has_tag(it, tag)]
        else:
            if limit > 0:
                items = self.read_client.top(
                    limit=limit,
                    sort="dateModified",
                    direction="desc",
                )
            else:
                items = self.read_client.everything(
                    self.read_client.top(
                        sort="dateModified",
                        direction="desc",
                    )
                )

        papers = [it for it in items if it.get("data", {}).get("itemType") not in NON_PAPER_TYPES]
        papers.sort(
            key=lambda x: x.get("data", {}).get("dateModified", ""),
            reverse=True,
        )
        return papers

    def scan_pending_items(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Find top-level pending papers sorted by dateModified desc."""
        return self.scan_items(limit=limit, tag=self.pending_tag)

    def get_latest_pending_item(self) -> Optional[Dict[str, Any]]:
        items = self.scan_pending_items(limit=20)
        return items[0] if items else None

    def lock_item_for_processing(self, item_key: str) -> None:
        self._replace_tags(
            item_key=item_key,
            remove_tags=[self.pending_tag, self.failed_tag],
            add_tags=[self.processing_tag],
        )

    def mark_analyzed(self, item_key: str) -> None:
        self._replace_tags(
            item_key=item_key,
            remove_tags=[self.processing_tag, self.pending_tag, self.failed_tag],
            add_tags=[self.analyzed_tag],
        )

    def mark_failed(self, item_key: str) -> None:
        self._replace_tags(
            item_key=item_key,
            remove_tags=[self.processing_tag],
            add_tags=[self.failed_tag],
        )

    def _replace_tags(self, item_key: str, remove_tags: List[str], add_tags: List[str]) -> None:
        if self.write_client is None:
            raise RuntimeError(
                "Tag update requires Zotero Web API write access. "
                "Current mode is local-read only. Set valid LIBRARY_ID (not 0), "
                "ZOTERO_API_KEY, and keep local API only for reading."
            )

        item = self.write_client.item(item_key)
        current_tags = set(self._extract_tags(item))
        for tag in remove_tags:
            current_tags.discard(tag)
        for tag in add_tags:
            if tag:
                current_tags.add(tag)

        updated = copy.deepcopy(item)
        updated.setdefault("data", {})
        updated["data"]["tags"] = [{"tag": tag} for tag in sorted(current_tags)]
        try:
            self.write_client.update_item(updated)
        except Exception as exc:
            msg = str(exc)
            if "Method not implemented" in msg or "Code: 501" in msg:
                raise RuntimeError(
                    "Zotero local API does not support item write (PATCH). "
                    "Please configure Zotero Web API credentials for tag updates."
                ) from exc
            raise

    def get_pdf_path_for_item(self, item_key: str) -> Path:
        """Resolve absolute local PDF path for a Zotero parent item."""
        attachment = self.get_best_pdf_attachment(item_key)
        if not attachment:
            raise FileNotFoundError(f"No PDF attachment found for item {item_key}")

        att_key = attachment.get("data", {}).get("key")
        if not att_key:
            raise FileNotFoundError(f"PDF attachment key missing for item {item_key}")

        endpoint_path = self._resolve_via_local_file_endpoint(att_key)
        if endpoint_path and endpoint_path.exists():
            return endpoint_path.resolve()

        data_path = self._resolve_from_attachment_data(attachment)
        if data_path and data_path.exists():
            return data_path.resolve()

        storage_path = self._resolve_from_storage_root(att_key, attachment)
        if storage_path and storage_path.exists():
            return storage_path.resolve()

        raise FileNotFoundError(f"Could not resolve local PDF path for item {item_key} attachment {att_key}")

    def get_best_pdf_attachment(self, parent_item_key: str) -> Optional[Dict[str, Any]]:
        children = self.read_client.children(parent_item_key)
        pdf_attachments: List[Dict[str, Any]] = []
        for child in children:
            data = child.get("data", {})
            if data.get("itemType") != "attachment":
                continue
            filename = (data.get("filename") or "").lower()
            content_type = data.get("contentType") or ""
            if content_type == "application/pdf" or filename.endswith(".pdf"):
                pdf_attachments.append(child)

        if not pdf_attachments:
            return None

        pdf_attachments.sort(key=self._attachment_score, reverse=True)
        return pdf_attachments[0]

    def _attachment_score(self, attachment: Dict[str, Any]) -> int:
        data = attachment.get("data", {})
        score = 0
        if data.get("contentType") == "application/pdf":
            score += 10
        link_mode = data.get("linkMode")
        if link_mode in ("imported_file", "imported_url"):
            score += 5
        elif link_mode == "linked_file":
            score += 1
        if data.get("filename"):
            score += 1
        return score

    def _resolve_via_local_file_endpoint(self, attachment_key: str) -> Optional[Path]:
        """Try local API redirect: /items/<ATT_KEY>/file -> file:///..."""
        if not self.local_api_url:
            return None
        endpoint = self._build_local_file_endpoint(attachment_key)
        headers = {"Zotero-API-Version": "3"}

        try:
            resp = requests.get(
                endpoint,
                headers=headers,
                allow_redirects=False,
                timeout=self.request_timeout,
            )
        except Exception as exc:
            self.logger.debug("Local file endpoint request failed: %s", exc)
            return None

        if resp.status_code not in REDIRECT_CODES:
            return None

        location = resp.headers.get("Location") or resp.headers.get("location")
        if not location:
            return None

        absolute_location = urljoin(endpoint, location)
        parsed = urlparse(absolute_location)
        if parsed.scheme != "file":
            return None

        path_text = unquote(parsed.path)
        if WINDOWS_DRIVE_PATH.match(path_text):
            path_text = path_text[1:]
        return Path(path_text)

    def _build_local_file_endpoint(self, item_key: str) -> str:
        lib_plural = "users" if self.library_type == "user" else "groups"
        return f"{self.local_api_url}/{lib_plural}/{self.library_id}/items/{item_key}/file"

    def _resolve_from_attachment_data(self, attachment: Dict[str, Any]) -> Optional[Path]:
        data = attachment.get("data", {})
        path_value = (data.get("path") or "").strip()
        att_key = data.get("key")
        filename = data.get("filename") or ""

        if not path_value:
            return None

        # Typical Zotero imported path: storage:paper.pdf
        if path_value.startswith("storage:"):
            if not self.storage_root or not att_key:
                return None
            relative_name = path_value.split("storage:", 1)[1].strip() or filename
            if not relative_name:
                return None
            return self.storage_root / att_key / relative_name

        # Some clients may write file:// URLs.
        if path_value.startswith("file://"):
            parsed = urlparse(path_value)
            path_text = unquote(parsed.path)
            if WINDOWS_DRIVE_PATH.match(path_text):
                path_text = path_text[1:]
            return Path(path_text)

        # Linked file attachment absolute path.
        candidate = Path(path_value)
        if candidate.is_absolute():
            return candidate

        return None

    def _resolve_from_storage_root(self, att_key: str, attachment: Dict[str, Any]) -> Optional[Path]:
        if not self.storage_root:
            return None

        folder = self.storage_root / att_key
        if not folder.exists():
            return None

        filename = attachment.get("data", {}).get("filename") or ""
        if filename:
            direct = folder / filename
            if direct.exists():
                return direct

        pdfs = sorted(folder.glob("*.pdf"), key=lambda x: x.stat().st_mtime, reverse=True)
        return pdfs[0] if pdfs else None

    def build_zotero_uri(self, item_key: str) -> str:
        if self.library_type == "group":
            return f"zotero://select/groups/{self.library_id}/items/{item_key}"
        return f"zotero://select/library/items/{item_key}"

    def get_item_metadata(self, item: Dict[str, Any]) -> Dict[str, Any]:
        data = item.get("data", {})
        creators = data.get("creators", []) or []
        creator_names = [self._creator_name(c) for c in creators if self._creator_name(c)]
        first_author = creator_names[0] if creator_names else "Unknown"
        year = self._extract_year(data.get("date", ""))

        return {
            "key": data.get("key", ""),
            "title": data.get("title", "Untitled"),
            "first_author": first_author,
            "creators": creator_names,
            "year": year,
            "date": data.get("date", ""),
            "doi": data.get("DOI") or data.get("doi") or "",
            "publication_title": data.get("publicationTitle") or "",
            "zotero_link": self.build_zotero_uri(data.get("key", "")),
        }

    def _extract_tags(self, item: Dict[str, Any]) -> List[str]:
        tags = item.get("data", {}).get("tags", []) or []
        return [t.get("tag", "").strip() for t in tags if t.get("tag", "").strip()]

    def _has_tag(self, item: Dict[str, Any], tag: str) -> bool:
        return tag in self._extract_tags(item)

    def _creator_name(self, creator: Dict[str, Any]) -> str:
        first_name = (creator.get("firstName") or "").strip()
        last_name = (creator.get("lastName") or "").strip()
        if first_name or last_name:
            return f"{first_name} {last_name}".strip()
        return (creator.get("name") or "").strip()

    def _extract_year(self, date_text: str) -> str:
        match = re.search(r"(19|20)\d{2}", date_text or "")
        return match.group(0) if match else "Unknown"
