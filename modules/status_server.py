from __future__ import annotations

import json
import logging
import threading
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import parse_qs, urlparse

from modules.runtime_status import RuntimeStatusStore
from modules.state_store import ProcessingStateStore


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class _ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class AssistantStatusServer:
    """Serve a local browser dashboard for daemon runtime status."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        runtime_status: RuntimeStatusStore,
        state_store: ProcessingStateStore,
        log_file: str,
        log_lines: int = 80,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.runtime_status = runtime_status
        self.state_store = state_store
        self.log_file = Path(log_file)
        self.log_lines = max(10, int(log_lines))
        self.logger = logging.getLogger(self.__class__.__name__)
        self._server = _ReusableHTTPServer((self.host, self.port), self._build_handler())
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="assistant-status-server",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def describe(self) -> Dict[str, Any]:
        bound_host, bound_port = self._server.server_address[:2]
        browser_host = bound_host if bound_host not in {"0.0.0.0", "::"} else "127.0.0.1"
        return {
            "enabled": True,
            "host": bound_host,
            "port": bound_port,
            "url": f"http://{browser_host}:{bound_port}/",
        }

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class StatusHandler(BaseHTTPRequestHandler):
            server_version = "ResearchAssistantStatus/1.0"

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path in {"/", "/index.html"}:
                    self._send_html(outer._render_dashboard_html())
                    return
                if parsed.path == "/api/status":
                    self._send_json(outer._build_payload())
                    return
                if parsed.path == "/api/logs":
                    query = parse_qs(parsed.query)
                    lines = outer.log_lines
                    try:
                        if "lines" in query:
                            lines = max(10, min(500, int(query["lines"][0])))
                    except (TypeError, ValueError):
                        lines = outer.log_lines
                    self._send_json({"lines": outer._tail_logs(lines)})
                    return
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

            def log_message(self, format: str, *args: Any) -> None:
                outer.logger.debug("Status page: " + format, *args)

            def _send_html(self, body: str) -> None:
                payload = body.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)

            def _send_json(self, payload_obj: Dict[str, Any]) -> None:
                payload = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)

        return StatusHandler

    def _build_payload(self) -> Dict[str, Any]:
        snapshot = self.runtime_status.snapshot()
        snapshot.setdefault("runtime_status_path", str(self.runtime_status.path))
        snapshot["local_state_stats"] = self.state_store.stats()
        snapshot["recent_logs"] = self._tail_logs(self.log_lines)
        snapshot["server_time"] = _utc_now_iso()
        snapshot["web"] = self.describe()
        snapshot["log_file"] = str(self.log_file)
        return snapshot

    def _tail_logs(self, lines: int) -> list[str]:
        if not self.log_file.exists():
            return [f"Log file not found: {self.log_file}"]
        try:
            with self.log_file.open("r", encoding="utf-8", errors="replace") as handle:
                return [line.rstrip("\n") for line in deque(handle, maxlen=lines)]
        except Exception as exc:
            return [f"Failed to read log file: {exc}"]

    def _render_dashboard_html(self) -> str:
        return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Zotero Research Assistant</title>
  <style>
    :root {
      --bg: #f3efe6;
      --panel: rgba(255, 252, 247, 0.9);
      --ink: #1f2933;
      --muted: #667085;
      --border: rgba(31, 41, 51, 0.1);
      --shadow: 0 18px 50px rgba(61, 48, 35, 0.12);
      --ok: #1f7a4d;
      --warn: #b26a00;
      --bad: #b42318;
      --accent: #0f766e;
      --mono: "Cascadia Code", "Consolas", monospace;
      --sans: "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    }

    * { box-sizing: border-box; }

    body {
      margin: 0;
      font-family: var(--sans);
      color: var(--ink);
      background:
        radial-gradient(circle at top left, rgba(15, 118, 110, 0.16), transparent 26%),
        radial-gradient(circle at top right, rgba(180, 106, 0, 0.12), transparent 24%),
        linear-gradient(180deg, #f7f2e9 0%, #f0ebe1 100%);
      min-height: 100vh;
    }

    .shell {
      width: min(1200px, calc(100vw - 24px));
      margin: 24px auto;
      padding: 24px;
      border: 1px solid var(--border);
      border-radius: 24px;
      background: var(--panel);
      box-shadow: var(--shadow);
      backdrop-filter: blur(18px);
    }

    .hero {
      display: flex;
      justify-content: space-between;
      gap: 16px;
      align-items: flex-start;
      margin-bottom: 20px;
    }

    .title {
      margin: 0;
      font-size: clamp(28px, 4vw, 40px);
      line-height: 1.05;
      letter-spacing: -0.04em;
    }

    .subtitle {
      margin: 10px 0 0;
      color: var(--muted);
      max-width: 680px;
    }

    .meta {
      min-width: 220px;
      padding: 14px 16px;
      border-radius: 18px;
      background: rgba(15, 118, 110, 0.08);
      border: 1px solid rgba(15, 118, 110, 0.14);
      font-size: 14px;
    }

    .meta strong {
      display: block;
      margin-bottom: 4px;
    }

    .grid {
      display: grid;
      grid-template-columns: repeat(12, minmax(0, 1fr));
      gap: 16px;
    }

    .card {
      grid-column: span 4;
      padding: 18px;
      border-radius: 20px;
      border: 1px solid var(--border);
      background: rgba(255, 255, 255, 0.72);
      min-height: 140px;
    }

    .card.wide { grid-column: span 6; }
    .card.full { grid-column: 1 / -1; }

    .eyebrow {
      margin: 0 0 12px;
      color: var(--muted);
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 0.08em;
    }

    .status-line {
      display: flex;
      align-items: center;
      gap: 10px;
      margin-bottom: 10px;
      flex-wrap: wrap;
    }

    .pill {
      display: inline-flex;
      align-items: center;
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 13px;
      font-weight: 700;
      letter-spacing: 0.02em;
      color: white;
      background: var(--accent);
    }

    .pill.idle { background: var(--ok); }
    .pill.processing { background: var(--accent); }
    .pill.failed, .pill.error, .pill.stopped { background: var(--bad); }
    .pill.starting { background: var(--warn); }

    .muted {
      color: var(--muted);
      font-size: 14px;
    }

    dl {
      margin: 0;
      display: grid;
      grid-template-columns: minmax(96px, 120px) 1fr;
      gap: 8px 12px;
      font-size: 14px;
    }

    dt {
      color: var(--muted);
    }

    dd {
      margin: 0;
      word-break: break-word;
    }

    .stats {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 10px;
      margin-top: 14px;
    }

    .stat {
      padding: 14px;
      border-radius: 16px;
      background: rgba(15, 118, 110, 0.05);
      border: 1px solid rgba(15, 118, 110, 0.1);
    }

    .stat strong {
      display: block;
      font-size: 24px;
      margin-top: 6px;
    }

    pre {
      margin: 0;
      padding: 16px;
      border-radius: 18px;
      background: #172026;
      color: #f8fafc;
      overflow: auto;
      font-family: var(--mono);
      font-size: 12px;
      line-height: 1.5;
      min-height: 180px;
    }

    a {
      color: var(--accent);
      text-decoration: none;
    }

    @media (max-width: 920px) {
      .hero {
        flex-direction: column;
      }

      .card, .card.wide {
        grid-column: 1 / -1;
      }

      .stats {
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }
    }

    @media (max-width: 560px) {
      .shell {
        padding: 16px;
        margin: 12px auto;
        border-radius: 18px;
      }

      .stats {
        grid-template-columns: 1fr;
      }
    }
  </style>
</head>
<body>
  <main class="shell">
    <section class="hero">
      <div>
        <p class="eyebrow">Local Dashboard</p>
        <h1 class="title">Zotero Research Assistant</h1>
        <p class="subtitle">This page refreshes automatically and reads local daemon state, queue counters, and recent logs. Nothing is exposed beyond localhost.</p>
      </div>
      <div class="meta">
        <strong id="dashboard-url">Loading...</strong>
        <div class="muted">Auto refresh every 5 seconds</div>
        <div class="muted" id="server-time">Waiting for first payload</div>
      </div>
    </section>

    <section class="grid">
      <article class="card">
        <p class="eyebrow">Daemon</p>
        <div class="status-line">
          <span class="pill" id="daemon-status">Loading</span>
          <span class="muted" id="daemon-message">Connecting...</span>
        </div>
        <dl>
          <dt>PID</dt><dd id="daemon-pid">-</dd>
          <dt>Started</dt><dd id="daemon-started">-</dd>
          <dt>Heartbeat</dt><dd id="daemon-heartbeat">-</dd>
        </dl>
      </article>

      <article class="card">
        <p class="eyebrow">Current Item</p>
        <dl>
          <dt>Key</dt><dd id="current-key">-</dd>
          <dt>Title</dt><dd id="current-title">-</dd>
          <dt>Sleep</dt><dd id="next-sleep">-</dd>
        </dl>
      </article>

      <article class="card">
        <p class="eyebrow">Last Outcome</p>
        <dl>
          <dt>Success</dt><dd id="last-success">-</dd>
          <dt>Failure</dt><dd id="last-failure">-</dd>
          <dt>Note</dt><dd id="last-note">-</dd>
        </dl>
      </article>

      <article class="card wide">
        <p class="eyebrow">Local State Counts</p>
        <div class="stats">
          <div class="stat"><span class="muted">Analyzed</span><strong id="stat-analyzed">0</strong></div>
          <div class="stat"><span class="muted">Processing</span><strong id="stat-processing">0</strong></div>
          <div class="stat"><span class="muted">Failed</span><strong id="stat-failed">0</strong></div>
          <div class="stat"><span class="muted">Other</span><strong id="stat-other">0</strong></div>
        </div>
      </article>

      <article class="card wide">
        <p class="eyebrow">Scan Context</p>
        <dl>
          <dt>Mode</dt><dd id="scan-mode">-</dd>
          <dt>Interval</dt><dd id="scan-interval">-</dd>
          <dt>Last scan</dt><dd id="scan-summary">-</dd>
          <dt>Runtime file</dt><dd id="runtime-file">-</dd>
        </dl>
      </article>

      <article class="card full">
        <p class="eyebrow">Recent Logs</p>
        <pre id="recent-logs">Loading logs...</pre>
      </article>
    </section>
  </main>

  <script>
    const refreshMs = 5000;

    function text(id, value) {
      document.getElementById(id).textContent = value ?? "-";
    }

    function formatItem(item) {
      if (!item || !item.item_key) return "-";
      const title = item.title || "";
      return title ? `${item.item_key} | ${title}` : item.item_key;
    }

    function formatScan(scan) {
      if (!scan) return "-";
      const parts = [];
      parts.push(scan.use_tag ? `tag ${scan.tag || "(empty)"}` : "full library");
      parts.push(`limit ${scan.limit}`);
      parts.push(scan.run_once ? "run once" : "daemon");
      if (scan.ignore_local_state) parts.push("ignore local state");
      return parts.join(" / ");
    }

    function render(data) {
      const status = data.status || "unknown";
      const pill = document.getElementById("daemon-status");
      pill.textContent = status;
      pill.className = `pill ${status}`;

      text("daemon-message", data.message || "-");
      text("dashboard-url", data.web?.url || "Dashboard unavailable");
      text("server-time", `Server time: ${data.server_time || "-"}`);
      text("daemon-pid", data.pid || "-");
      text("daemon-started", data.started_at || "-");
      text("daemon-heartbeat", data.last_heartbeat_at || "-");
      text("current-key", data.current_item?.item_key || "-");
      text("current-title", data.current_item?.title || "-");
      text("next-sleep", data.next_sleep_seconds ? `${data.next_sleep_seconds}s` : "0s");
      text("last-success", formatItem(data.last_completed_item));
      text("last-failure", formatItem(data.last_failed_item));
      text("last-note", data.last_completed_item?.note_path || "-");
      text("stat-analyzed", data.local_state_stats?.analyzed ?? 0);
      text("stat-processing", data.local_state_stats?.processing ?? 0);
      text("stat-failed", data.local_state_stats?.failed ?? 0);
      text("stat-other", data.local_state_stats?.other ?? 0);
      text("scan-mode", formatScan(data.scan));
      text("scan-interval", data.scan?.interval_seconds ? `${data.scan.interval_seconds}s` : "-");

      const skipped = data.last_scan?.skipped_reasons
        ? Object.entries(data.last_scan.skipped_reasons).map(([key, value]) => `${key}:${value}`).join(", ")
        : "";
      const scanSummary = [
        data.last_scan?.candidate_count != null ? `candidates ${data.last_scan.candidate_count}` : "",
        data.last_scan?.selected_key ? `selected ${data.last_scan.selected_key}` : "",
        skipped ? `skipped ${skipped}` : ""
      ].filter(Boolean).join(" / ");
      text("scan-summary", scanSummary || "-");
      text("runtime-file", data.runtime_status_path || "-");

      const logs = Array.isArray(data.recent_logs) ? data.recent_logs.join("\\n") : "No log data.";
      document.getElementById("recent-logs").textContent = logs || "No log data.";
    }

    async function refresh() {
      try {
        const response = await fetch("/api/status", { cache: "no-store" });
        if (!response.ok) {
          throw new Error(`HTTP ${response.status}`);
        }
        render(await response.json());
      } catch (error) {
        document.getElementById("daemon-status").textContent = "offline";
        document.getElementById("daemon-status").className = "pill stopped";
        document.getElementById("daemon-message").textContent = String(error);
      }
    }

    refresh();
    setInterval(refresh, refreshMs);
  </script>
</body>
</html>
"""
