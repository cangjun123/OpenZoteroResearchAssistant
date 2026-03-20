# zotero_local_module.py
# -*- coding: utf-8 -*-
"""
Zotero 本地 API + Pyzotero 缓存模块（方案 A） + PDF 获取（路径接口 + 文件接口）

你已经验证过的性能目标：
- refresh（top 拉取 + 过滤）≈ 3 秒
- load cache ≈ 10~20 ms
- 内存检索 ≈ 1 ms

本模块的“PDF 获取”支持两种来源：
A) 本地 API /items/<KEY>/file 返回 302 Location: file:///D:/.../storage/<KEY>/xxx.pdf
   - 这是最理想情况：我们直接解析 file:// 并复制或直接返回路径
B) 某些 KEY 的 /file 返回 404，但磁盘上存在 storage/<KEY>/xxx.pdf（你遇到的 JEQSJC92）
   - 这类通常是“孤儿 storage 文件夹”或 API 不认该 key 的 /file
   - 我们提供 storage_root 兜底：直接从 D:\zotero_data\storage\<KEY>\ 找 pdf

模块提供两类接口：
- 文件路径接口：get_pdf_source_path() / get_pdf_path()
- 文件接口：get_pdf_bytes() / open_pdf()

以及可选导出：
- export_pdfs()：父条目 key -> 选 best PDF -> 导出到 out_dir
- export_attachment_pdf()：附件 key 或 storage key -> 导出到 out_dir（/file 或 storage 兜底）

"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Union
from urllib.parse import urlparse, unquote, urljoin

import httpx
from pyzotero import zotero


# -------------------------
# 配置项（可按需修改）
# -------------------------

# refresh 时排除：你只关心文献“条目”，不是附件/笔记/标注
EXCLUDE_TYPES = {"attachment", "note", "annotation"}


# -------------------------
# 工具函数
# -------------------------

def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def safe_lower(s: Optional[str]) -> str:
    return (s or "").strip().lower()


def sanitize_filename(name: str, max_len: int = 180) -> str:
    """
    清理 Windows 不允许的文件名字符，并做长度截断。
    """
    name = (name or "file").strip()
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)  # Windows unsafe chars
    name = re.sub(r"\s+", " ", name).strip()
    if len(name) > max_len:
        name = name[:max_len].rstrip()
    return name or "file"


def normalize_item(raw: dict) -> dict:
    """
    将 Zotero API item 规整到你应用层更易用的结构。
    注意：这里不生成 blob（因为 blob 不落盘，加载后再生成）。
    """
    d = raw.get("data", {})

    creators = d.get("creators", []) or []
    creator_names: List[str] = []
    for c in creators:
        fn = (c.get("firstName") or "").strip()
        ln = (c.get("lastName") or "").strip()
        # 有些条目可能只有 name
        name = (fn + " " + ln).strip() or (c.get("name") or "").strip()
        if name:
            creator_names.append(name)

    tags = d.get("tags", []) or []
    tag_names: List[str] = []
    for t in tags:
        tag = (t.get("tag") or "").strip()
        if tag:
            tag_names.append(tag)

    return {
        "key": d.get("key"),
        "itemType": d.get("itemType"),
        "title": d.get("title") or "",
        "abstract": d.get("abstractNote") or "",
        "doi": d.get("DOI") or d.get("doi") or "",
        "date": d.get("date") or "",
        "creators": creator_names,
        "tags": tag_names,
        "publicationTitle": d.get("publicationTitle") or "",
    }


def make_blob(item: dict) -> str:
    """
    生成用于“简单全文子串检索”的 blob。
    blob 不落盘，只在内存里用。
    """
    title = item.get("title") or ""
    abstract = item.get("abstract") or ""
    creators = " ".join(item.get("creators") or [])
    tags = " ".join(item.get("tags") or [])
    doi = item.get("doi") or ""
    date = item.get("date") or ""
    pub = item.get("publicationTitle") or ""
    blob = " | ".join([title, abstract, creators, tags, doi, date, pub])
    return safe_lower(blob)


def add_blobs(items: List[dict]) -> None:
    for it in items:
        it["blob"] = make_blob(it)


def fetch_top_items(z: zotero.Zotero, page_size: int) -> List[dict]:
    """
    使用 /items/top 拉取顶层条目。
    你的实测：这一步能把 raw 从 2415 降到 1073，刷新时间降到 3 秒级。
    """
    start = 0
    out: List[dict] = []
    while True:
        batch = z.top(limit=page_size, start=start)
        if not batch:
            break
        out.extend(batch)
        start += len(batch)
        if len(batch) < page_size:
            break
    return out


# -------------------------
# 数据结构
# -------------------------

@dataclass
class CacheMeta:
    created_at: str
    page_size: int
    raw_count_top: int
    normalized_count: int


# -------------------------
# 主模块类
# -------------------------

class ZoteroLocalModule:
    """
    一体化模块：
    - 缓存（refresh/load/load_or_refresh）
    - 检索（get_by_key/get_by_doi/search_substring/search_and）
    - PDF（resolve/get_path/get_bytes/open/export）

    本模块默认访问本地 Zotero 登录用户：
    - library_type="user"
    - library_id="0"
    """

    def __init__(
        self,
        cache_path: str = "cache/zotero_cacheA.json",
        page_size: int = 3000,
        library_id: str = "0",
        library_type: str = "user",
        storage_root: Optional[Union[str, Path]] = None,
        http_timeout_s: float = 60.0,
    ):
        # cache
        self.cache_path = str(cache_path)
        self.page_size = int(page_size)

        # ✅ 不依赖 pyzotero 内部属性，避免 users/groups 拼错导致 404（你踩过这个坑）
        self.library_id = str(library_id)
        self.library_type = str(library_type)

        # 本地 API：api_key 可为空
        self.z = zotero.Zotero(self.library_id, self.library_type, api_key="", local=True)

        # storage 根目录：建议你传 D:\zotero_data\storage
        self.storage_root: Optional[Path] = Path(storage_root) if storage_root else None

        # http 超时
        self.http_timeout_s = float(http_timeout_s)

        # in-memory cache
        self.items: List[dict] = []
        self.by_key: Dict[str, dict] = {}
        self.by_doi: Dict[str, dict] = {}
        self.meta: Optional[CacheMeta] = None

    # ================
    # Cache 部分
    # ================

    def _rebuild_indexes(self) -> None:
        self.by_key = {}
        self.by_doi = {}
        for it in self.items:
            k = it.get("key")
            if k:
                self.by_key[k] = it
            doi = safe_lower(it.get("doi"))
            if doi:
                self.by_doi[doi] = it

    def load(self) -> bool:
        """
        从磁盘读取缓存（极快），并在内存里重建 blob 与索引。
        """
        if not os.path.exists(self.cache_path):
            return False

        with open(self.cache_path, "r", encoding="utf-8") as f:
            payload = json.load(f)

        self.items = payload.get("items", [])
        add_blobs(self.items)
        self._rebuild_indexes()

        self.meta = CacheMeta(
            created_at=payload.get("created_at", ""),
            page_size=int(payload.get("page_size", self.page_size)),
            raw_count_top=int(payload.get("raw_count_top", 0)),
            normalized_count=int(payload.get("normalized_count", len(self.items))),
        )
        return True

    def refresh(self) -> CacheMeta:
        """
        强制全量刷新：
        - top 拉取顶层条目
        - 过滤 attachment/note/annotation
        - blob 不落盘
        """
        raw = fetch_top_items(self.z, page_size=self.page_size)
        items_norm_all = [normalize_item(it) for it in raw]
        self.items = [it for it in items_norm_all if it.get("itemType") not in EXCLUDE_TYPES]
        add_blobs(self.items)
        self._rebuild_indexes()

        # 落盘：不写 blob
        items_to_save: List[dict] = []
        for it in self.items:
            it2 = dict(it)
            it2.pop("blob", None)
            items_to_save.append(it2)

        payload = {
            "created_at": now_iso(),
            "page_size": self.page_size,
            "raw_count_top": len(raw),
            "normalized_count": len(self.items),
            "items": items_to_save,
        }
        cache_dir = os.path.dirname(self.cache_path)
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
        with open(self.cache_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)

        self.meta = CacheMeta(
            created_at=payload["created_at"],
            page_size=self.page_size,
            raw_count_top=len(raw),
            normalized_count=len(self.items),
        )
        return self.meta

    def load_or_refresh(self) -> CacheMeta:
        """
        应用启动推荐用这个：
        - 有缓存 -> load（毫秒级）
        - 无缓存 -> refresh（秒级）
        """
        if self.load():
            return self.meta  # type: ignore
        return self.refresh()

    # ================
    # Query 检索部分
    # ================

    def get_by_key(self, key: str) -> Optional[dict]:
        return self.by_key.get(key)

    def get_by_doi(self, doi: str) -> Optional[dict]:
        return self.by_doi.get(safe_lower(doi))

    def search_substring(self, q: str, limit: int = 50) -> List[dict]:
        """
        简单子串检索：对 1000~5000 条规模非常快（你实测 ~1ms）
        """
        q = safe_lower(q)
        if not q:
            return []
        res = [it for it in self.items if q in (it.get("blob") or "")]
        return res[:limit]

    def search_and(self, q: str, limit: int = 50) -> List[dict]:
        """
        简单 AND 检索：空格分词，全部命中才算命中
        """
        terms = [t for t in re.split(r"\s+", safe_lower(q)) if t]
        if not terms:
            return []
        out: List[dict] = []
        for it in self.items:
            blob = it.get("blob") or ""
            if all(t in blob for t in terms):
                out.append(it)
                if len(out) >= limit:
                    break
        return out

    # ================
    # PDF：核心（路径接口 + 文件接口）
    # ================

    def _file_endpoint_url(self, item_key: str) -> str:
        """
        本地 API file endpoint：
          http://localhost:23119/api/users/0/items/<KEY>/file
        注意：对 attachment key 最有效。
        """
        base = getattr(self.z, "endpoint", "http://localhost:23119/api/").rstrip("/") + "/"
        lib_plural = "users" if self.library_type == "user" else "groups"
        return f"{base}{lib_plural}/{self.library_id}/items/{item_key}/file"

    @staticmethod
    def _fix_windows_file_uri_path(path_part: str) -> str:
        # file:///D:/... => parsed.path 是 "/D:/..."
        if re.match(r"^/[A-Za-z]:/", path_part):
            return path_part[1:]
        return path_part

    def debug_file_endpoint(self, key: str) -> None:
        """
        调试 /file 行为：你之前用它定位了 404 vs 302(file://...)
        """
        url = self._file_endpoint_url(key)
        headers = {"Zotero-API-Version": "3"}
        with httpx.Client(follow_redirects=False, timeout=30.0) as client:
            r = client.get(url, headers=headers)
        print("[debug] file_url  =", url)
        print("[debug] status    =", r.status_code)
        print("[debug] headers   =", dict(r.headers))
        if r.status_code in (301, 302, 303, 307, 308):
            print("[debug] location  =", r.headers.get("location"))
        else:
            snippet = ""
            try:
                snippet = (r.text or "")[:300]
            except Exception:
                pass
            print("[debug] body_snip =", snippet)

    def _infer_storage_root_from_file_path(self, src: Path) -> None:
        """
        如果拿到了 D:\\...\\storage\\<KEY>\\xxx.pdf，则推断 storage_root = D:\\...\\storage
        """
        try:
            storage = src.parent.parent
            if storage.name.lower() == "storage":
                self.storage_root = storage
        except Exception:
            pass

    def _pick_pdf_in_storage_folder(self, folder: Path) -> Optional[Path]:
        """
        storage/<KEY>/ 里可能有多个 PDF：默认选择“最近修改的那一个”
        """
        if not folder.exists():
            return None
        pdfs = sorted(folder.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
        return pdfs[0] if pdfs else None

    def resolve_pdf_location(self, key: str) -> dict:
        """
        解析“PDF 在哪里”，不复制不写盘。

        返回：
          {"kind": "file", "path": Path(...)}     # 从 /file 302 得到的 file:// 本地路径
          {"kind": "http", "url": "..."}         # 从 /file 302 得到的 http(s) URL（少见）
          {"kind": "storage", "path": Path(...)} # /file 404，但 storage_root/<KEY>/ 有 pdf
          {"kind": "none"}                       # 找不到
        """
        file_url = self._file_endpoint_url(key)
        headers = {"Zotero-API-Version": "3"}

        # 1) 优先 /file（attachment key 最可靠）
        try:
            with httpx.Client(follow_redirects=False, timeout=30.0) as client:
                r = client.get(file_url, headers=headers)
        except Exception:
            r = None

        if r is not None:
            if r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("location")
                if loc:
                    loc_abs = urljoin(file_url, loc)
                    parsed = urlparse(loc_abs)

                    if parsed.scheme == "file":
                        p = unquote(parsed.path)
                        p = self._fix_windows_file_uri_path(p)
                        src = Path(p)
                        # 顺便推断 storage_root
                        if src.exists() and self.storage_root is None:
                            self._infer_storage_root_from_file_path(src)
                        return {"kind": "file", "path": src}

                    if parsed.scheme in ("http", "https"):
                        return {"kind": "http", "url": loc_abs}

            # 少数：/file 直接 200 返回 bytes
            if r.status_code == 200:
                return {"kind": "http", "url": file_url}

            # 404：走 storage 兜底
            # 其它状态：也继续试 storage（尽量不让调用方崩）

        # 2) storage 兜底（你 JEQSJC92 就是走这个）
        if self.storage_root:
            folder = self.storage_root / key
            p = self._pick_pdf_in_storage_folder(folder)
            if p:
                return {"kind": "storage", "path": p}

        return {"kind": "none"}

    # ---------- 路径接口 ----------

    def get_pdf_source_path(self, key: str) -> Optional[Path]:
        """
        “原始路径接口”（不复制）：
        - 能解析到本地路径（file 或 storage）就返回 Path
        - 若只有 http(s) URL，则返回 None
        """
        info = self.resolve_pdf_location(key)
        if info.get("kind") in ("file", "storage"):
            p: Path = info["path"]
            return p if p.exists() else None
        return None

    def get_pdf_path(self, key: str, out_dir: Union[str, Path] = "./pdfs", overwrite: bool = False) -> Path:
        """
        “保证可用的本地路径接口”：
        - 若有原始本地路径，直接返回它
        - 否则导出/下载到 out_dir 后返回导出路径
        """
        p = self.get_pdf_source_path(key)
        if p is not None:
            return p
        return self.export_attachment_pdf(key, out_dir=out_dir, filename=None, overwrite=overwrite)

    # ---------- 文件接口 ----------

    def get_pdf_bytes(self, key: str, out_dir: Union[str, Path] = "./pdfs") -> bytes:
        """
        返回 PDF bytes：
        - 有本地路径：直接读 bytes
        - 是 http(s)：下载 bytes
        - 都不行：尝试导出到 out_dir 再读
        """
        info = self.resolve_pdf_location(key)

        if info.get("kind") in ("file", "storage"):
            p: Path = info["path"]
            return p.read_bytes()

        if info.get("kind") == "http":
            url = info["url"]
            headers = {"Zotero-API-Version": "3"}
            with httpx.Client(follow_redirects=True, timeout=self.http_timeout_s) as client:
                r = client.get(url, headers=headers)
            r.raise_for_status()
            return r.content

        # none：兜底导出后读
        p2 = self.export_attachment_pdf(key, out_dir=out_dir, filename=None, overwrite=True)
        return p2.read_bytes()

    def open_pdf(self, key: str, mode: str = "rb", out_dir: Union[str, Path] = "./pdfs"):
        """
        返回一个已打开的文件对象（流式读取用）：
        - 有原始路径：直接 open
        - 否则导出到 out_dir 再 open
        """
        p = self.get_pdf_source_path(key)
        if p is None:
            p = self.export_attachment_pdf(key, out_dir=out_dir, filename=None, overwrite=False)
        return open(p, mode)

    # ================
    # PDF：导出（复制/下载到 out_dir）
    # ================

    def export_attachment_pdf(
        self,
        key: str,
        out_dir: Union[str, Path],
        filename: Optional[str] = None,
        overwrite: bool = False,
    ) -> Path:
        """
        “傻瓜导出”：
        - key 可以是 attachment key（/file 302->file:// 直接复制）
        - key 也可以是 storage key（/file 404，但 storage/<key>/ 有 pdf）=> storage_root 兜底复制
        """
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        # 默认 filename：尽量从 item data 取 filename，否则用 key
        if not filename:
            try:
                it = self.z.item(key)
                filename = (it.get("data") or {}).get("filename") or f"{key}.pdf"
            except Exception:
                filename = f"{key}.pdf"

        file_url = self._file_endpoint_url(key)
        headers = {"Zotero-API-Version": "3"}

        with httpx.Client(follow_redirects=False, timeout=self.http_timeout_s) as client:
            r = client.get(file_url, headers=headers)

        # 404：API 不认这个 key 的 file -> 直接从 storage_root 兜底
        if r.status_code == 404:
            if not self.storage_root:
                raise FileNotFoundError(
                    "API /file returned 404 and storage_root is not set. "
                    "Provide storage_root (e.g. D:\\zotero_data\\storage)."
                )
            folder = self.storage_root / key
            src = self._pick_pdf_in_storage_folder(folder)
            if not src:
                raise FileNotFoundError(f"No PDF found in storage folder: {folder}")

            fn = sanitize_filename(filename)
            if not fn.lower().endswith(".pdf"):
                fn += ".pdf"
            dst = out_dir / fn
            if dst.exists() and not overwrite:
                return dst
            shutil.copy2(src, dst)
            return dst

        # 302：最常见，Location: file://...
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location")
            if not loc:
                raise RuntimeError(f"{r.status_code} but no Location header")

            loc_abs = urljoin(file_url, loc)
            parsed = urlparse(loc_abs)

            if parsed.scheme == "file":
                p = unquote(parsed.path)
                p = self._fix_windows_file_uri_path(p)
                src = Path(p)

                if src.exists() and self.storage_root is None:
                    self._infer_storage_root_from_file_path(src)

                if not src.exists():
                    # file:// 指向的源文件不存在，再试 storage 兜底（若可用）
                    if self.storage_root:
                        folder = self.storage_root / key
                        src2 = self._pick_pdf_in_storage_folder(folder)
                        if not src2:
                            raise FileNotFoundError(f"file:// points to missing file and no PDF in storage: {folder}")
                        src = src2
                    else:
                        raise FileNotFoundError(f"Source PDF not found: {src}")

                fn = sanitize_filename(filename)
                if not fn.lower().endswith(".pdf"):
                    fn += ".pdf"
                dst = out_dir / fn
                if dst.exists() and not overwrite:
                    return dst
                shutil.copy2(src, dst)
                return dst

            if parsed.scheme in ("http", "https"):
                # 少见：可能返回本地 storage http(s) 链接
                with httpx.Client(follow_redirects=True, timeout=self.http_timeout_s) as client:
                    r2 = client.get(loc_abs, headers=headers)
                r2.raise_for_status()

                fn = sanitize_filename(filename)
                if not fn.lower().endswith(".pdf"):
                    fn += ".pdf"
                dst = out_dir / fn
                if dst.exists() and not overwrite:
                    return dst
                dst.write_bytes(r2.content)
                return dst

            raise RuntimeError(f"Unsupported redirect scheme: {loc_abs}")

        # 少数：/file 直接 200 返回 bytes
        if r.status_code == 200:
            fn = sanitize_filename(filename)
            if not fn.lower().endswith(".pdf"):
                fn += ".pdf"
            dst = out_dir / fn
            if dst.exists() and not overwrite:
                return dst
            dst.write_bytes(r.content)
            return dst

        raise RuntimeError(f"/file failed: status={r.status_code}, body={(r.text or '')[:200]}")

    # ================
    # 父条目导出 PDF：parent_key -> children pdf attachments
    # ================

    def list_children(self, parent_key: str) -> List[dict]:
        return self.z.children(parent_key)

    def list_pdf_attachments(self, parent_key: str) -> List[dict]:
        """
        从父条目 children 里筛出 PDF attachment。
        返回列表元素包含 att_key/filename/contentType/linkMode 等。
        """
        children = self.list_children(parent_key)
        pdfs: List[dict] = []
        for ch in children:
            d = ch.get("data", {})
            if d.get("itemType") != "attachment":
                continue
            ct = d.get("contentType") or ""
            fn = d.get("filename") or ""
            if ct == "application/pdf" or fn.lower().endswith(".pdf"):
                pdfs.append(
                    {
                        "att_key": d.get("key"),
                        "filename": fn,
                        "linkMode": d.get("linkMode"),
                        "contentType": ct,
                        "raw": ch,
                    }
                )
        return pdfs

    @staticmethod
    def _score_pdf_attachment(att: dict) -> int:
        d = att.get("raw", {}).get("data", {})
        score = 0
        if d.get("contentType") == "application/pdf":
            score += 10
        lm = d.get("linkMode")
        if lm in ("imported_file", "imported_url"):
            score += 5
        elif lm == "linked_file":
            score += 1
        if d.get("filename"):
            score += 1
        return score

    def pick_best_pdf_attachment(self, parent_key: str) -> Optional[dict]:
        pdfs = self.list_pdf_attachments(parent_key)
        if not pdfs:
            return None
        pdfs.sort(key=self._score_pdf_attachment, reverse=True)
        return pdfs[0]

    def build_pdf_filename_from_parent(self, parent_key: str, fallback: str = "paper") -> str:
        """
        用父条目生成友好文件名：第一作者_年份_标题.pdf
        """
        parent = self.get_by_key(parent_key) or {}
        title = parent.get("title") or fallback

        date = parent.get("date") or ""
        m = re.search(r"(19|20)\d{2}", date)
        year = m.group(0) if m else "unknown"

        creators = parent.get("creators") or []
        first_author = creators[0] if creators else "unknown"

        name = f"{first_author}_{year}_{title}.pdf"
        name = sanitize_filename(name, max_len=180)
        if not name.lower().endswith(".pdf"):
            name += ".pdf"
        return name

    def export_pdfs(
        self,
        key: str,
        out_dir: Union[str, Path] = "./pdfs",
        export_all: bool = False,
        overwrite: bool = False,
    ) -> List[Path]:
        """
        “应用层傻瓜入口”：传一个 key，尽可能导出 PDF 到 out_dir，并返回导出路径列表

        策略：
        1) 先把 key 当“父条目”处理：children 中找 PDF attachments
           - 找到 -> 导出 best 或全部
        2) 若 children 没有 PDF -> 把 key 当“附件 key / storage key”导出
        """
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        # 1) 父条目路径：children pdf
        try:
            pdfs = self.list_pdf_attachments(key)
        except Exception:
            pdfs = []

        if pdfs:
            pdfs.sort(key=self._score_pdf_attachment, reverse=True)
            if not export_all:
                best = pdfs[0]
                att_key = best.get("att_key")
                if not att_key:
                    return []
                fn = self.build_pdf_filename_from_parent(key)
                p = self.export_attachment_pdf(att_key, out_dir=out_dir, filename=fn, overwrite=overwrite)
                return [p]

            saved: List[Path] = []
            base = self.build_pdf_filename_from_parent(key)
            base_no_ext = base[:-4] if base.lower().endswith(".pdf") else base
            for i, att in enumerate(pdfs, start=1):
                att_key = att.get("att_key")
                if not att_key:
                    continue
                fn = f"{base_no_ext}_{i:02d}.pdf"
                try:
                    p = self.export_attachment_pdf(att_key, out_dir=out_dir, filename=fn, overwrite=overwrite)
                    saved.append(p)
                except Exception:
                    continue
            return saved

        # 2) 非父条目：当附件 key 或 storage key 导出
        try:
            p = self.export_attachment_pdf(key, out_dir=out_dir, filename=None, overwrite=overwrite)
            return [p]
        except Exception:
            return []


# -------------------------
# CLI（可选）：便于你快速测试/集成
# -------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", default="cache/zotero_cacheA.json")
    ap.add_argument("--page-size", type=int, default=3000)
    ap.add_argument("--refresh", action="store_true")

    ap.add_argument("--storage-root", default="", help=r"例如 D:\zotero_data\storage（用于 /file 404 时兜底）")
    ap.add_argument("--key", default="", help="父条目 key 或 附件 key 或 storage key（傻瓜入口）")
    ap.add_argument("--out-dir", default="./pdfs")
    ap.add_argument("--export-all", action="store_true")
    ap.add_argument("--overwrite", action="store_true")

    ap.add_argument("--debug-file-key", default="", help="调试：GET /items/<KEY>/file 返回什么")
    ap.add_argument("--print-source-path", action="store_true", help="打印 get_pdf_source_path(key)")
    ap.add_argument("--print-resolve", action="store_true", help="打印 resolve_pdf_location(key)")

    args = ap.parse_args()

    print("CWD =", os.getcwd())

    mod = ZoteroLocalModule(
        cache_path=args.cache,
        page_size=args.page_size,
        library_id="0",
        library_type="user",
        storage_root=(args.storage_root or None),
    )

    meta = mod.refresh() if args.refresh else mod.load_or_refresh()
    print("[cache]", meta)

    if args.debug_file_key:
        mod.debug_file_endpoint(args.debug_file_key)

    if args.key:
        if args.print_resolve:
            print("[resolve]", mod.resolve_pdf_location(args.key))

        if args.print_source_path:
            print("[source_path]", mod.get_pdf_source_path(args.key))

        paths = mod.export_pdfs(args.key, out_dir=args.out_dir, export_all=args.export_all, overwrite=args.overwrite)
        print("[exported]")
        for p in paths:
            print(" -", str(p))


if __name__ == "__main__":
    main()
