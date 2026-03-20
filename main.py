from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

try:
    import config
except ModuleNotFoundError as exc:
    if exc.name == "config":
        raise SystemExit(
            "Missing config.py. Copy config.example.py to config.py and fill in your local settings."
        ) from exc
    raise

from modules.runtime_status import RuntimeStatusStore
from modules.state_store import ProcessingStateStore

REQUIRED_CONFIG_FIELDS = (
    "ZOTERO_STORAGE_ROOT",
    "MINERU_API_URL",
    "LLM_API_KEY",
    "OBSIDIAN_OUTPUT_DIR",
)


def validate_config() -> None:
    missing = [
        name
        for name in REQUIRED_CONFIG_FIELDS
        if not str(getattr(config, name, "") or "").strip()
    ]
    if missing:
        joined = ", ".join(missing)
        raise RuntimeError(
            "Missing required config values: "
            f"{joined}. Update config.py before running the assistant."
        )


def setup_logging() -> None:
    log_path = Path(config.LOG_FILE)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(log_path, encoding="utf-8")]
    if sys.stderr is not None:
        handlers.insert(0, logging.StreamHandler())
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


class ResearchAssistantDaemon:
    """Main loop daemon for fully-automated Zotero paper workflow."""

    def __init__(self) -> None:
        from modules.analyst import PaperAnalyst
        from modules.mineru_client import MinerUClient
        from modules.notifier import ServerChanNotifier
        from modules.status_server import AssistantStatusServer
        from modules.storage import ObsidianWriter
        from modules.zotero_manager import ZoteroClient

        self.logger = logging.getLogger(self.__class__.__name__)
        self.scan_interval = config.SCAN_INTERVAL_SECONDS
        self.scan_use_tag = bool(config.SCAN_USE_TAG)
        self.scan_tag = (config.SCAN_TAG or "").strip()
        self.scan_limit = int(config.SCAN_LIMIT)
        self.run_once = bool(config.RUN_ONCE)
        self.ignore_local_state = bool(config.IGNORE_LOCAL_STATE)
        self.runtime_seen_keys: set[str] = set()
        self.status_server = None
        web_info = {"enabled": False}

        self.zotero = ZoteroClient(
            library_id=config.LIBRARY_ID,
            library_type=config.LIBRARY_TYPE,
            api_key=config.ZOTERO_API_KEY,
            storage_root=config.ZOTERO_STORAGE_ROOT,
            local_api_url=config.ZOTERO_LOCAL_API_URL,
            use_local_api=config.ZOTERO_USE_LOCAL_API,
            pending_tag=self.scan_tag,
            request_timeout=config.REQUEST_TIMEOUT_SECONDS,
        )
        self.state_store = ProcessingStateStore(
            path=config.STATE_DB_PATH,
            retry_failed_items=config.RETRY_FAILED_ITEMS,
            failed_retry_cooldown_seconds=config.FAILED_RETRY_COOLDOWN_SECONDS,
            processing_stale_seconds=config.PROCESSING_STALE_SECONDS,
        )
        self.runtime_status = RuntimeStatusStore(
            path=config.RUNTIME_STATUS_PATH,
            log_file=config.LOG_FILE,
        )
        if config.STATUS_SERVER_ENABLED:
            try:
                self.status_server = AssistantStatusServer(
                    host=config.STATUS_SERVER_HOST,
                    port=config.STATUS_SERVER_PORT,
                    runtime_status=self.runtime_status,
                    state_store=self.state_store,
                    log_file=config.LOG_FILE,
                    log_lines=config.STATUS_SERVER_LOG_LINES,
                )
                self.status_server.start()
                web_info = self.status_server.describe()
            except OSError as exc:
                web_info = {
                    "enabled": False,
                    "host": config.STATUS_SERVER_HOST,
                    "port": int(config.STATUS_SERVER_PORT),
                    "error": str(exc),
                }
                self.logger.exception(
                    "Failed to start status server at http://%s:%s/",
                    config.STATUS_SERVER_HOST,
                    config.STATUS_SERVER_PORT,
                )
        self.runtime_status.mark_started(
            scan_interval_seconds=self.scan_interval,
            scan_use_tag=self.scan_use_tag,
            scan_tag=self.scan_tag,
            scan_limit=self.scan_limit,
            run_once=self.run_once,
            ignore_local_state=self.ignore_local_state,
            web=web_info,
        )
        self.logger.info("Local state DB: %s", config.STATE_DB_PATH)
        self.logger.info("Runtime status file: %s", config.RUNTIME_STATUS_PATH)
        if web_info.get("enabled"):
            self.logger.info("Status page: %s", web_info.get("url"))
        self.logger.info("State stats at startup: %s", self.state_store.stats())

        self.mineru = MinerUClient(
            api_url=config.MINERU_API_URL,
            upload_endpoint=config.MINERU_UPLOAD_ENDPOINT,
            status_endpoint=config.MINERU_STATUS_ENDPOINT,
            result_endpoint=config.MINERU_RESULT_ENDPOINT,
            poll_interval_seconds=config.MINERU_POLL_INTERVAL_SECONDS,
            timeout_seconds=config.MINERU_TIMEOUT_SECONDS,
            connect_timeout_seconds=config.MINERU_CONNECT_TIMEOUT_SECONDS,
            upload_timeout_seconds=config.MINERU_UPLOAD_TIMEOUT_SECONDS,
            request_timeout_seconds=config.MINERU_REQUEST_TIMEOUT_SECONDS,
        )
        self.analyst = PaperAnalyst(
            api_key=config.LLM_API_KEY,
            base_url=config.LLM_BASE_URL,
            model_name=config.MODEL_NAME,
            research_profile=config.RESEARCH_PROFILE,
            system_prompt_template=config.ANALYST_SYSTEM_PROMPT_TEMPLATE,
            user_prompt_template=config.ANALYST_USER_PROMPT_TEMPLATE,
            input_char_limit=config.LLM_INPUT_CHAR_LIMIT,
            temperature=config.LLM_TEMPERATURE,
            request_timeout_seconds=config.LLM_REQUEST_TIMEOUT_SECONDS,
            connect_timeout_seconds=config.LLM_CONNECT_TIMEOUT_SECONDS,
            max_retries=config.LLM_MAX_RETRIES,
            stream=config.LLM_STREAM,
            trust_env_proxy=config.LLM_TRUST_ENV_PROXY,
        )
        self.writer = ObsidianWriter(config.OBSIDIAN_OUTPUT_DIR)
        self.notifier = ServerChanNotifier(
            send_key=config.SERVERCHAN_KEY,
            timeout_seconds=config.REQUEST_TIMEOUT_SECONDS,
        )
        self.logger.info(
            "Scan mode: use_tag=%s, tag=%s, limit=%s, run_once=%s, ignore_local_state=%s",
            self.scan_use_tag,
            self.scan_tag if self.scan_use_tag else "(disabled)",
            self.scan_limit,
            self.run_once,
            self.ignore_local_state,
        )

    def run(self) -> None:
        self.logger.info("Daemon started. Scan interval: %ss", self.scan_interval)
        while True:
            try:
                tag = self.scan_tag if self.scan_use_tag else None
                candidates = self.zotero.scan_items(limit=self.scan_limit, tag=tag)
                candidate_count = len(candidates)
                if not candidates:
                    if self.run_once:
                        self.runtime_status.mark_stopped(
                            reason="No candidates found. run_once=true, exiting.",
                            local_state_stats=self.state_store.stats(),
                        )
                        self.logger.info("No candidates found. run_once=true, exiting.")
                        return
                    self.runtime_status.mark_idle(
                        message="No candidates found.",
                        sleep_seconds=self.scan_interval,
                        candidate_count=0,
                        local_state_stats=self.state_store.stats(),
                    )
                    self.logger.info("No candidates found. Sleeping %ss.", self.scan_interval)
                    time.sleep(self.scan_interval)
                    continue

                selected_item = None
                skipped_reasons: dict[str, int] = {}
                selected_key = ""
                for item in candidates:
                    item_key = item.get("data", {}).get("key", "")
                    if not item_key:
                        continue

                    if item_key in self.runtime_seen_keys:
                        skipped_reasons["runtime_seen"] = skipped_reasons.get("runtime_seen", 0) + 1
                        continue

                    if self.ignore_local_state:
                        should_process, reason = True, "ignore_state"
                    else:
                        should_process, reason = self.state_store.decide(item_key)
                    if should_process:
                        selected_item = item
                        selected_key = item_key
                        break
                    skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1

                if not selected_item:
                    if self.run_once:
                        self.runtime_status.mark_stopped(
                            reason="No eligible candidates by local state. run_once=true, exiting.",
                            local_state_stats=self.state_store.stats(),
                        )
                        self.logger.info(
                            "No eligible candidates by local state. skipped=%s, run_once=true, exiting.",
                            skipped_reasons,
                        )
                        return
                    self.runtime_status.mark_idle(
                        message="No eligible candidates by local state.",
                        sleep_seconds=self.scan_interval,
                        candidate_count=candidate_count,
                        skipped_reasons=skipped_reasons,
                        local_state_stats=self.state_store.stats(),
                    )
                    self.logger.info(
                        "No eligible candidates by local state. skipped=%s, sleep=%ss.",
                        skipped_reasons,
                        self.scan_interval,
                    )
                    time.sleep(self.scan_interval)
                    continue

                self._handle_item(
                    selected_item,
                    candidate_count=candidate_count,
                    skipped_reasons=skipped_reasons,
                )
                if selected_key:
                    self.runtime_seen_keys.add(selected_key)
                # Keep draining queue quickly.
                time.sleep(2)
            except KeyboardInterrupt:
                self.runtime_status.mark_stopped(
                    reason="Daemon interrupted by user.",
                    local_state_stats=self.state_store.stats(),
                )
                self.logger.info("Daemon interrupted by user.")
                return
            except Exception as exc:
                self.runtime_status.mark_error(
                    message="Unexpected loop error. Retry in 30s.",
                    error_message=str(exc),
                    retry_in_seconds=30,
                    local_state_stats=self.state_store.stats(),
                )
                self.logger.exception("Unexpected loop error. Retry in 30s.")
                time.sleep(30)

    def stop(self) -> None:
        if self.status_server is not None:
            self.status_server.stop()
            self.status_server = None

    def _handle_item(
        self,
        item: dict,
        *,
        candidate_count: int,
        skipped_reasons: dict[str, int],
    ) -> None:
        metadata = self.zotero.get_item_metadata(item)
        item_key = metadata.get("key")
        if not item_key:
            self.logger.warning("Skip item without key: %s", item)
            return

        title = metadata.get("title") or item_key
        self.runtime_status.mark_processing(
            item_key=item_key,
            title=title,
            candidate_count=candidate_count,
            skipped_reasons=skipped_reasons,
        )
        self.logger.info("Processing item %s | %s", item_key, title)

        try:
            existing_note = self.writer.find_existing_note(metadata)
            if existing_note:
                self.logger.info("Existing note found, skip processing: %s", existing_note)
                self.state_store.mark_analyzed(item_key, note_path=str(existing_note))
                self.runtime_status.mark_success(
                    item_key=item_key,
                    title=title,
                    note_path=str(existing_note),
                    local_state_stats=self.state_store.stats(),
                )
                return

            self.state_store.mark_processing(item_key, title=title)

            pdf_path = self.zotero.get_pdf_path_for_item(item_key)
            self.logger.info("Resolved PDF: %s", pdf_path)

            raw_markdown = self.mineru.parse_pdf(pdf_path)
            self.logger.info("MinerU parse completed for %s", item_key)

            llm_output = self.analyst.analyze(raw_markdown, paper_title=title)
            self.logger.info("LLM analysis completed for %s", item_key)

            note_path = self.writer.write_note(
                metadata=metadata,
                llm_output=llm_output,
                raw_markdown=raw_markdown,
                research_topic_tag=config.RESEARCH_TOPIC_TAG,
            )
            self.logger.info("Obsidian note saved: %s", note_path)

            self.state_store.mark_analyzed(item_key, note_path=str(note_path))
            self.logger.info("Marked analyzed in local state: %s", item_key)
            self.runtime_status.mark_success(
                item_key=item_key,
                title=title,
                note_path=str(note_path),
                local_state_stats=self.state_store.stats(),
            )

            try:
                self.notifier.send(
                    title=f"[AI done] {title[:72]}",
                    desp=(
                        f"- Zotero Key: `{item_key}`\n"
                        f"- Author: {metadata.get('first_author', 'Unknown')}\n"
                        f"- Note: `{note_path}`\n"
                        f"- Link: {metadata.get('zotero_link', '')}"
                    ),
                )
            except Exception:
                self.logger.exception("Notify failed after success: %s", item_key)
        except Exception as exc:
            self.logger.exception("Item failed: %s", item_key)
            self.state_store.mark_failed(item_key, str(exc))
            self.runtime_status.mark_failed(
                item_key=item_key,
                title=title,
                error_message=str(exc),
                local_state_stats=self.state_store.stats(),
            )
            try:
                self.notifier.send(
                    title=f"[AI failed] {title[:72]}",
                    desp=f"- Zotero Key: `{item_key}`\n- Error: {exc}",
                )
            except Exception:
                self.logger.exception("Notify failed after error: %s", item_key)


def main() -> None:
    try:
        validate_config()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
    setup_logging()
    daemon = ResearchAssistantDaemon()
    try:
        daemon.run()
    finally:
        daemon.stop()


def build_status_snapshot() -> dict:
    runtime_status = RuntimeStatusStore(
        path=config.RUNTIME_STATUS_PATH,
        log_file=config.LOG_FILE,
    )
    state_store = ProcessingStateStore(
        path=config.STATE_DB_PATH,
        retry_failed_items=config.RETRY_FAILED_ITEMS,
        failed_retry_cooldown_seconds=config.FAILED_RETRY_COOLDOWN_SECONDS,
        processing_stale_seconds=config.PROCESSING_STALE_SECONDS,
    )
    snapshot = runtime_status.snapshot()
    snapshot.setdefault("runtime_status_path", config.RUNTIME_STATUS_PATH)
    snapshot["local_state_stats"] = state_store.stats()
    return snapshot


def print_status() -> None:
    print(json.dumps(build_status_snapshot(), ensure_ascii=False, indent=2))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Zotero Research Assistant")
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=["run", "status"],
        help="run daemon or print current runtime status",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.command == "status":
        print_status()
    else:
        main()
