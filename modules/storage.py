from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]+')
MULTI_SPACE = re.compile(r"\s+")


def sanitize_filename(name: str, max_length: int = 180) -> str:
    cleaned = INVALID_FILENAME_CHARS.sub("_", (name or "").strip())
    cleaned = MULTI_SPACE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "Untitled"
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip()
    return cleaned


class ObsidianWriter:
    """Write analysis note to Obsidian vault."""

    def __init__(self, output_dir: str) -> None:
        self.output_dir = Path(output_dir).expanduser()
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def write_note(
        self,
        metadata: Dict[str, str],
        llm_output: str,
        raw_markdown: str,
        research_topic_tag: str,
    ) -> Path:
        title = metadata.get("title") or "Untitled"
        first_author = metadata.get("first_author") or "Unknown"
        year = metadata.get("year") or "Unknown"
        zotero_link = metadata.get("zotero_link") or ""

        filename = self._build_filename(year, title, first_author)
        path = self._unique_path(filename)
        created = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        topic_tag = self._normalize_tag(research_topic_tag)
        author_link = sanitize_filename(first_author)
        year_link = sanitize_filename(year)

        content = (
            "---\n"
            f"created: {created}\n"
            f"zotero_link: {zotero_link}\n"
            "tags:\n"
            "  - paper\n"
            "  - ai_analyzed\n"
            f"  - {topic_tag}\n"
            "rating:\n"
            "---\n"
            f"# {title}\n\n"
            f"关联实体: [[{author_link}]] [[{year_link}]]\n\n"
            "## 🤖 AI Analysis\n"
            f"{llm_output.strip()}\n\n"
            "---\n"
            "## 📄 Raw Content (MinerU)\n"
            f"{raw_markdown.strip()}\n"
        )
        path.write_text(content, encoding="utf-8")
        return path

    def planned_note_path(self, metadata: Dict[str, str]) -> Path:
        title = metadata.get("title") or "Untitled"
        first_author = metadata.get("first_author") or "Unknown"
        year = metadata.get("year") or "Unknown"
        filename = self._build_filename(year, title, first_author)
        return self.output_dir / filename

    def find_existing_note(self, metadata: Dict[str, str]) -> Optional[Path]:
        candidate = self.planned_note_path(metadata)
        return candidate if candidate.exists() else None

    def _build_filename(self, year: str, title: str, first_author: str) -> str:
        final_name = f"{year} - {title} - @{first_author}.md"
        return sanitize_filename(final_name)

    def _unique_path(self, filename: str) -> Path:
        candidate = self.output_dir / filename
        if not candidate.exists():
            return candidate

        stem = candidate.stem
        suffix = candidate.suffix
        i = 2
        while True:
            next_path = self.output_dir / f"{stem} ({i}){suffix}"
            if not next_path.exists():
                return next_path
            i += 1

    def _normalize_tag(self, tag: str) -> str:
        tag = (tag or "research").strip()
        tag = tag.replace("#", "")
        tag = MULTI_SPACE.sub("-", tag)
        return tag.lower()
