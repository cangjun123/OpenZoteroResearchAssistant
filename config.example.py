"""Example local configuration for OpenZoteroResearchAssistant.

Copy this file to ``config.py`` and fill in your own local values.
Do not commit ``config.py``.
"""

# =========================
# Zotero
# =========================
LIBRARY_ID = "0"
LIBRARY_TYPE = "user"  # "user" or "group"
ZOTERO_API_KEY = ""
ZOTERO_USE_LOCAL_API = True
ZOTERO_LOCAL_API_URL = "http://localhost:23119/api"
ZOTERO_STORAGE_ROOT = ""

# Scan strategy
SCAN_INTERVAL_SECONDS = 30
SCAN_USE_TAG = True
SCAN_TAG = "#mineru_pending"
SCAN_LIMIT = 20
RUN_ONCE = False
IGNORE_LOCAL_STATE = False

# =========================
# MinerU
# =========================
# Required. Set your own MinerU server, for example:
# http://127.0.0.1:7861
MINERU_API_URL = ""
MINERU_UPLOAD_ENDPOINT = "/file_parse"
MINERU_STATUS_ENDPOINT = "/tasks/{task_id}"
MINERU_RESULT_ENDPOINT = "/tasks/{task_id}/markdown"
MINERU_POLL_INTERVAL_SECONDS = 15
MINERU_TIMEOUT_SECONDS = 1800
MINERU_CONNECT_TIMEOUT_SECONDS = 10
MINERU_UPLOAD_TIMEOUT_SECONDS = 600
MINERU_REQUEST_TIMEOUT_SECONDS = 60

# =========================
# Local processing state
# =========================
STATE_DB_PATH = "state/processing_state.json"
RETRY_FAILED_ITEMS = True
FAILED_RETRY_COOLDOWN_SECONDS = 600
PROCESSING_STALE_SECONDS = 7200

# =========================
# LLM (OpenAI-compatible)
# =========================
LLM_API_KEY = ""
LLM_BASE_URL = "https://api.openai.com/v1"
MODEL_NAME = "gpt-4.1-mini"
LLM_INPUT_CHAR_LIMIT = 0  # 0 means no truncation
LLM_TEMPERATURE = 0.1
LLM_REQUEST_TIMEOUT_SECONDS = 900
LLM_CONNECT_TIMEOUT_SECONDS = 100
LLM_MAX_RETRIES = 2
LLM_STREAM = True
LLM_TRUST_ENV_PROXY = False

ANALYST_SYSTEM_PROMPT_TEMPLATE = (
    "You are an expert research assistant. "
    "Analyze the paper critically, explain the real contribution, "
    "and connect it to the user's research profile.\n\n"
    "Research profile:\n"
    "{research_profile}\n"
)

ANALYST_USER_PROMPT_TEMPLATE = (
    "Analyze the following paper and return Markdown only.\n\n"
    "Title: {paper_title}\n\n"
    "Paper Markdown:\n"
    "{paper_markdown}\n\n"
    "Use this structure:\n"
    "# Executive Summary\n"
    "- Main idea\n"
    "- Key contribution\n"
    "- Main limitations\n\n"
    "# Technical Details\n"
    "- Problem\n"
    "- Method\n"
    "- Experiments\n\n"
    "# Actionable Insights\n"
    "- Relevance to my research\n"
    "- Possible follow-up ideas\n"
)

# =========================
# Storage
# =========================
OBSIDIAN_OUTPUT_DIR = ""
RESEARCH_TOPIC_TAG = "research"

# =========================
# Notification
# =========================
# Optional. Leave empty to disable notifications.
SERVERCHAN_KEY = ""

# =========================
# User context for prompting
# =========================
RESEARCH_PROFILE = """
Replace this block with your own research background, constraints, and goals.

Recommended content:
- Your research area
- Important papers or prior work
- Available hardware
- Dataset constraints
- What kind of insights you want from the assistant
""".strip()

# =========================
# Runtime
# =========================
REQUEST_TIMEOUT_SECONDS = 60
LOG_LEVEL = "INFO"
LOG_FILE = "logs/assistant.log"
RUNTIME_STATUS_PATH = "state/runtime_status.json"
STATUS_SERVER_ENABLED = True
STATUS_SERVER_HOST = "127.0.0.1"
STATUS_SERVER_PORT = 8765
STATUS_SERVER_LOG_LINES = 80
