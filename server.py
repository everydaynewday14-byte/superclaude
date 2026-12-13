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


# 2. Initialize FastMCP Server (Stateless HTTP + Host Security for Render)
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
    """Append a timestamped entry to PROJECT_CONTEXT.md without overwriting existing content.

    Args:
        author: Name or handle of the teammate logging the update.
        summary:
