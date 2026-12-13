import io
import json
import os
from datetime import datetime, timezone

from fastapi import FastAPI, Request, Response
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
from mcp.server.fastmcp import FastMCP

# 1. Configuration from Render Environment Variables
MCP_SECRET_TOKEN = os.environ["MCP_SECRET_TOKEN"]
TARGET_FILE_ID = os.environ["DRIVE_FILE_ID"]
SERVICE_ACCOUNT_INFO = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])

SCOPES = ["https://www.googleapis.com/auth/drive"]


def get_drive_service():
    creds = service_account.Credentials.from_service_account_info(
        SERVICE_ACCOUNT_INFO, scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


# 2. Initialize FastMCP Server (Stateless HTTP for Render)
mcp = FastMCP("ProjectContextBridge", stateless_http=True)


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
    """Append a timestamped entry to PROJECT_CONTEXT.md without overwriting existing content.

    Args:
        author: Name or handle of the teammate logging the update.
        summary: Concise summary of decisions, architecture changes, or next steps.
    """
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


# 3. FastAPI App + Shared Secret Middleware + /health Route
mcp_app = mcp.streamable_http_app()
app = FastAPI(lifespan=lambda _: mcp.session_manager.run())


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
    # Lightweight 200 OK — zero Drive API calls
    return {"status": "ok"}


# Mount MCP at /mcp (FastMCP exposes its internal route at /mcp by default)
app.mount("/", mcp_app)
