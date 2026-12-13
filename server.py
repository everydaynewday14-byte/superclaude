from contextlib import asynccontextmanager
from datetime import datetime, timezone
import io
import json
import os

from fastapi import FastAPI, Request, Response
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

MCP_SECRET_TOKEN = os.environ["MCP_SECRET_TOKEN"]
TARGET_FILE_ID = os.environ["DRIVE_FILE_ID"]
SERVICE_ACCOUNT_INFO = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
SCOPES = ["https://www.googleapis.com/auth/drive"]


def get_drive_service():
    creds = service_account.Credentials.from_service_account_info(
        SERVICE_ACCOUNT_INFO, scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


mcp = FastMCP(
    "ProjectContextBridge",
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["superclaude.onrender.com", "localhost:*", "127.0.0.1:*"],
        allowed_origins=["https://claude.ai", "https://superclaude.onrender.com"],
    ),
)


@mcp.tool()
def read_context() -> str:
    """Read the shared PROJECT_CONTEXT.md file from Google Drive."""
    service = get_drive_service()
    request = service.files().get_media(fileId=TARGET_FILE_ID)
    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buffer.getvalue().decode("utf-8")


@mcp.tool()
def update_context(author: str, summary: str) -> str:
    """Append a timestamped entry to PROJECT_CONTEXT.md without overwriting existing content."""
    service = get_drive_service()
    current_content = read_context()

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    entry = f"\n\n---\n### [{timestamp}] — {author.strip()}\n{summary.strip()}\n"
    updated_content = current_content.rstrip() + entry

    media = MediaIoBaseUpload(
        io.BytesIO(updated_content.encode("utf-8")),
        mimetype="text/markdown",
        resumable=False,
    )
    service.files().update(fileId=TARGET_FILE_ID, media_body=media).execute()
    return f"Successfully appended entry by {author} at {timestamp}."


mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with mcp.session_manager.run():
        yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def verify_mcp_secret(request: Request, call_next):
    if request.url.path.startswith("/mcp"):
        auth_header = request.headers.get("Authorization", "")
        custom_header = request.headers.get("X-MCP-Secret", "")
        api_key_header = request.headers.get("X-API-Key", "")
        valid_bearer = f"Bearer {MCP_SECRET_TOKEN}"
        if (
            auth_header != valid_bearer
            and auth_header != MCP_SECRET_TOKEN
            and custom_header != MCP_SECRET_TOKEN
            and api_key_header != MCP_SECRET_TOKEN
        ):
            return Response(content="Unauthorized", status_code=401)
    return await call_next(request)


@app.get("/health")
async def health_check():
    return {"status": "ok"}


app.mount("/", mcp_app)
