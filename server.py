# Copyright 2026 everydaynewday
# SPDX-License-Identifier: Apache-2.0
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import functools
import io
import json
import logging
import os
import re
import secrets
import threading

import anyio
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

# Character limits per field
MAX_NAME = 80
MAX_CHANGES = 600
MAX_NEXT = 300
MAX_SECTION = 3000

# Render sets RENDER_EXTERNAL_HOSTNAME automatically; elsewhere set it yourself.
PUBLIC_HOST = os.environ.get("RENDER_EXTERNAL_HOSTNAME")

DEFAULT_STATE_TEMPLATE = "# Project Hot State\n\n" + "\n\n".join(
    f"## {name}\n- Not yet populated." for name in VALID_SECTIONS
) + "\n"

_MCP_PATH_TOKEN_RE = re.compile(r"(/mcp/)[^/\s?\"']+")


def _redact(value):
    if isinstance(value, str):
        return _MCP_PATH_TOKEN_RE.sub(r"\1<REDACTED>", value)
    return value


class _RedactMcpPathTokenFilter(logging.Filter):
    # Redacts in place: uvicorn's access formatter needs record.args intact.
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact(a) for a in record.args)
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


def _one_line(field: str, value: str, limit: int) -> str:
    text = " ".join(value.split())
    if not text:
        raise ValueError(f"{field} is empty.")
    if len(text) > limit:
        raise ValueError(f"{field} is {len(text)} characters; limit is {limit}. Shorten it.")
    return text


def _check_section(name: str, body: str) -> str:
    if name not in VALID_SECTIONS:
        raise ValueError(f"Invalid section '{name}'. Valid options: {VALID_SECTIONS}")
    body = body.strip()
    if not body:
        raise ValueError(f"Content for '{name}' is empty.")
    if len(body) > MAX_SECTION:
        raise ValueError(
            f"'{name}' is {len(body)} characters; limit is {MAX_SECTION}. Summarise it."
        )
    for line in body.splitlines():
        if line.strip() and not line.lstrip().startswith("- "):
            raise ValueError(f"'{name}' must contain only '- ' bullets, not raw text or JSON.")
    return body


def _replace_section(markdown_text: str, section_name: str, new_body: str) -> str:
    if not markdown_text.strip():
        markdown_text = DEFAULT_STATE_TEMPLATE

    # Match "## <section_name>" up to the next "## " or end of file
    pattern = re.compile(
        rf"(^## {re.escape(section_name)}[ \t\r]*\n)(.*?)(?=^## |\Z)",
        flags=re.MULTILINE | re.DOTALL,
    )
    if pattern.search(markdown_text):
        # A function replacement keeps backslashes in new_body literal
        return pattern.sub(
            lambda m: f"{m.group(1)}{new_body}\n\n", markdown_text, count=1
        ).strip() + "\n"
    return markdown_text.rstrip() + f"\n\n## {section_name}\n{new_body}\n"


def _write_sections(service, sections: dict[str, str]) -> None:
    state = _read_drive_file(service, STATE_FILE_ID)
    for name, body in sections.items():
        state = _replace_section(state, name, body)
    _write_drive_file(service, STATE_FILE_ID, state)


def _matches_secret(candidate: str, expected: str) -> bool:
    if not candidate or not expected:
        return False
    return secrets.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


mcp = FastMCP(
    "ProjectContextBridge",
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[PUBLIC_HOST, "localhost:*", "127.0.0.1:*"],
        allowed_origins=[
            "https://claude.ai",
            "https://chatgpt.com",
            f"https://{PUBLIC_HOST}",
        ],
    ),
)


# One Drive operation at a time, so read-modify-write cycles cannot overlap
_DRIVE_LOCK = threading.Lock()


def _in_thread(func):
    """Run a blocking tool in a worker thread so the event loop stays responsive."""

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        def locked():
            with _DRIVE_LOCK:
                return func(*args, **kwargs)

        return await anyio.to_thread.run_sync(locked)

    return wrapper


@mcp.tool()
@_in_thread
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
@_in_thread
def update_state(sections: dict[str, str]) -> str:
    """Fix or tidy PROJECT_STATE.md WITHOUT adding a session log entry.

    Args:
        sections: Map of section name to its full replacement '- ' bullets. Several
            sections can be updated at once. Names: 'Current Architecture & Stack',
            'Active Module Status', 'Locked Decisions', 'Active Blockers & Next Steps'.
    """
    if not sections:
        raise ValueError("No sections given.")
    checked = {name: _check_section(name, body) for name, body in sections.items()}
    _write_sections(get_drive_service(), checked)
    return f"Updated {', '.join(checked)} in PROJECT_STATE.md. No log entry added."


@mcp.tool()
@_in_thread
def commit_chat_endpoint(
    teammate: str,
    module: str,
    exact_changes: str,
    next_step: str,
    state_section: str = "",
    updated_section_content: str = "",
) -> str:
    """Log the end of a work session: one 5-line entry in SESSION_LOG.md, optionally updating one PROJECT_STATE.md section.

    Call once per session. To only tidy the state file, use update_state instead.

    Args:
        teammate: The person's own name or handle, the same every time (not 'user').
        module: Area/component worked on (e.g., Auth, MCP Bridge, Frontend).
        exact_changes: What was decided or produced, at most 600 characters.
        next_step: Immediate next action, at most 300 characters.
        state_section: Optional. Must be one of: 'Current Architecture & Stack', 'Active Module Status', 'Locked Decisions', 'Active Blockers & Next Steps'.
        updated_section_content: Full replacement '- ' bullets for state_section.
    """
    # Validate everything before writing anything
    teammate = _one_line("teammate", teammate, MAX_NAME)
    module = _one_line("module", module, MAX_NAME)
    exact_changes = _one_line("exact_changes", exact_changes, MAX_CHANGES)
    next_step = _one_line("next_step", next_step, MAX_NEXT)

    state_section = state_section.strip()
    sections = {}
    if state_section or updated_section_content.strip():
        sections[state_section] = _check_section(state_section, updated_section_content)

    service = get_drive_service()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    log_entry = (
        f"Date: {today}\n"
        f"Teammate: {teammate}\n"
        f"Module: {module}\n"
        f"Exact Changes/Outputs: {exact_changes}\n"
        f"Next Step: {next_step}"
    )
    current_log = _read_drive_file(service, LOG_FILE_ID).rstrip()
    new_log = f"{current_log}\n---\n{log_entry}\n" if current_log else f"{log_entry}\n"
    _write_drive_file(service, LOG_FILE_ID, new_log)

    state_msg = "No Hot State section modified."
    if sections:
        _write_sections(service, sections)
        state_msg = f"Updated '{state_section}' in PROJECT_STATE.md."

    return f"Committed session for {teammate} ({module}) to SESSION_LOG.md. {state_msg}"


@mcp.tool()
@_in_thread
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

    selected = matches[-max(1, min(max_results, 50)):]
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


@app.api_route("/health", methods=["GET", "HEAD"])
async def health_check():
    return {"status": "ok"}


app.mount("/", mcp_app)
