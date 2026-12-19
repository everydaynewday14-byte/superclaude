from contextlib import asynccontextmanager
from datetime import datetime, timezone
import io
import json
import logging
import os
import re
import secrets

from fastapi import FastAPI, Request, Response
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

MCP_SECRET_TOKEN = os.environ["MCP_SECRET_TOKEN"].strip()
STATE_FILE_ID = os.environ["STATE_FILE_ID"]
LOG_FILE_ID = os.environ["LOG_FILE_ID"]
SERVICE_ACCOUNT_INFO = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
SCOPES = ["https://www.googleapis.com/auth/drive"]

VALID_SECTIONS = [
    "Current Architecture & Stack",
    "Active Module Status",
    "Locked Decisions",
    "Active Blockers & Next Steps",
]

DEFAULT_STATE_TEMPLATE = """# Project Hot State

## Current Architecture & Stack
- Not yet populated.

## Active Module Status
- Not yet populated.

## Locked Decisions
- Not yet populated.

## Active Blockers & Next Steps
- Not yet populated.
"""

_MCP_PATH_TOKEN_RE = re.compile(r"(/mcp/)[^/\s?\"']+")


class _RedactMcpPathTokenFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        redacted = _MCP_PATH_TOKEN_RE.sub(r"\1<REDACTED>", msg)
        if redacted != msg:
            record.msg = redacted
            record.args = ()
        return True


for _logger_name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
    _logger = logging.getLogger(_logger_name)
    if not any(isinstance(f, _RedactMcpPathTokenFilter) for f in _logger.filters):
        _logger.addFilter(_RedactMcpPathTokenFilter())


def get_drive_service():
    creds = service_account.Credentials.from_service_account_info(
        SERVICE_ACCOUNT_INFO, scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _read_drive_file(service, file_id: str) -> str:
    request = service.files().get_media(fileId=file_id)
    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buffer.getvalue().decode("utf-8")


def _write_drive_file(service, file_id: str, content: str) -> None:
    media = MediaIoBaseUpload(
        io.BytesIO(content.encode("utf-8")),
        mimetype="text/markdown",
        resumable=False,
    )
    service.files().update(fileId=file_id, media_body=media).execute()


def _replace_section(markdown_text: str, section_name: str, new_body: str) -> str:
    if not markdown_text.strip():
        markdown_text = DEFAULT_STATE_TEMPLATE

    # Match "## <section_name>" up to the next "## " or end of file
    pattern = re.compile(
        rf"(^## {re.escape(section_name)}\s*\n)(.*?)(?=^## |\Z)",
        flags=re.MULTILINE | re.DOTALL,
    )
    replacement = rf"\1{new_body.strip()}\n\n"
    if pattern.search(markdown_text):
        return pattern.sub(replacement, markdown_text, count=1).strip() + "\n"
    return (
        markdown_text.rstrip()
        + f"\n\n## {section_name}\n{new_body.strip()}\n"
    )


def _matches_secret(candidate: str, expected: str) -> bool:
    if not candidate or not expected:
        return False
    return secrets.compare_digest(candidate, expected)


mcp = FastMCP(
    "ProjectContextBridge",
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["superclaude.onrender.com", "localhost:*", "127.0.0.1:*"],
        allowed_origins=[
            "https://claude.ai",
            "https://chatgpt.com",
            "https://superclaude.onrender.com",
        ],
    ),
)


@mcp.tool()
def get_project_brief() -> str:
    """Load PROJECT_STATE.md (Hot State) plus only the last 5 entries from SESSION_LOG.md."""
    service = get_drive_service()
    state_text = _read_drive_file(service, STATE_FILE_ID).strip()
    if not state_text:
        state_text = DEFAULT_STATE_TEMPLATE.strip()

    log_text = _read_drive_file(service, LOG_FILE_ID).strip()
    entries = [e.strip() for e in log_text.split("\n---\n") if e.strip()]
    recent_entries = entries[-5:] if entries else ["No sessions logged yet."]

    return (
        "=== HOT STATE (PROJECT_STATE.md) ===\n"
        f"{state_text}\n\n"
        "=== RECENT SESSIONS (Last 5 from SESSION_LOG.md) ===\n"
        + "\n---\n".join(recent_entries)
    )


@mcp.tool()
def commit_chat_endpoint(
    teammate: str,
    module: str,
    exact_changes: str,
    next_step: str,
    state_section: str = "",
    updated_section_content: str = "",
) -> str:
    """Append a structured 5-line session summary to SESSION_LOG.md and optionally update one section in PROJECT_STATE.md.

    Args:
        teammate: Name or handle of the person finishing the chat.
        module: Area/component worked on (e.g., Auth, MCP Bridge, Frontend).
        exact_changes: Concise summary of exact decisions, code, or outputs produced.
        next_step: Immediate next action for whoever picks this up next.
        state_section: Optional. Must be one of: 'Current Architecture & Stack', 'Active Module Status', 'Locked Decisions', 'Active Blockers & Next Steps'.
        updated_section_content: Full replacement markdown bullets for the chosen state_section (keep concise, ~1500-2000 words total across the whole file).
    """
    service = get_drive_service()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # 1. Append compact 5-line entry to Cold Archive (SESSION_LOG.md)
    log_entry = (
        f"Date: {today}\n"
        f"Teammate: {teammate.strip()}\n"
        f"Module: {module.strip()}\n"
        f"Exact Changes/Outputs: {exact_changes.strip()}\n"
        f"Next Step: {next_step.strip()}"
    )
    current_log = _read_drive_file(service, LOG_FILE_ID).rstrip()
    new_log = f"{current_log}\n---\n{log_entry}\n" if current_log else f"{log_entry}\n"
    _write_drive_file(service, LOG_FILE_ID, new_log)

    # 2. Update targeted section in Hot State (PROJECT_STATE.md) if provided
    state_msg = "No Hot State section modified."
    if state_section.strip() and updated_section_content.strip():
        if state_section not in VALID_SECTIONS:
            return (
                f"Logged session to SESSION_LOG.md, but skipped PROJECT_STATE.md update: "
                f"invalid state_section '{state_section}'. Valid options: {VALID_SECTIONS}"
            )
        current_state = _read_drive_file(service, STATE_FILE_ID)
        new_state = _replace_section(
            current_state, state_section, updated_section_content
        )
        _write_drive_file(service, STATE_FILE_ID, new_state)
        state_msg = f"Updated '{state_section}' in PROJECT_STATE.md."

    return f"Committed session for {teammate} ({module}) to SESSION_LOG.md. {state_msg}"


@mcp.tool()
def search_history(query: str, max_results: int = 10) -> str:
    """Search SESSION_LOG.md by keyword or module on demand without loading the entire archive."""
    service = get_drive_service()
    log_text = _read_drive_file(service, LOG_FILE_ID).strip()
    if not log_text:
        return "SESSION_LOG.md is empty."

    q = query.strip().lower()
    entries = [e.strip() for e in log_text.split("\n---\n") if e.strip()]
    matches = [e for e in entries if q in e.lower()]

    if not matches:
        return f"No past sessions matched '{query}'."

    selected = matches[-max_results:]
    return (
        f"Found {len(matches)} matching session(s) (showing latest {len(selected)}):\n\n"
        + "\n---\n".join(selected)
    )


mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with mcp.session_manager.run():
        yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def verify_mcp_secret(request: Request, call_next):
    path = request.url.path.rstrip("/") or "/"

    # Secret-path route for clients that cannot attach custom auth headers (e.g., ChatGPT)
    if path.startswith("/mcp/"):
        remainder = path.removeprefix("/mcp/")
        parts = remainder.split("/", 1)
        path_token = parts[0]
        subpath = f"/{parts[1]}" if len(parts) > 1 else ""

        if not _matches_secret(path_token, MCP_SECRET_TOKEN):
            return Response(content="Unauthorized", status_code=401)

        rewritten = f"/mcp{subpath}"
        request.scope["path"] = rewritten
        request.scope["raw_path"] = rewritten.encode("utf-8")
        return await call_next(request)

    # Standard header auth route (unchanged for Claude)
    if path == "/mcp":
        auth_header = request.headers.get("Authorization", "")
        custom_header = request.headers.get("X-MCP-Secret", "")
        api_key_header = request.headers.get("X-API-Key", "")
        valid_bearer = f"Bearer {MCP_SECRET_TOKEN}"
        if not (
            _matches_secret(auth_header, valid_bearer)
            or _matches_secret(auth_header, MCP_SECRET_TOKEN)
            or _matches_secret(custom_header, MCP_SECRET_TOKEN)
            or _matches_secret(api_key_header, MCP_SECRET_TOKEN)
        ):
            return Response(content="Unauthorized", status_code=401)

    return await call_next(request)


@app.get("/health")
async def health_check():
    return {"status": "ok"}


app.mount("/", mcp_app)
