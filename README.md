# SUPERCLAUDE

Shared project memory for AI chats. A small MCP server that keeps a current-state file and a session log in your own Google Drive, so a new chat can pick up where the last one stopped.

Created by **everydaynewday**.

## Tools

| Tool | What it does |
|---|---|
| `get_project_brief` | Returns the state file and the last 5 log entries |
| `commit_chat_endpoint` | Adds a log entry and can replace one state section |
| `update_state` | Tidies state sections without logging |
| `search_history` | Keyword search over the whole log |

## Free setup

You need a Google account, a GitHub account, a Render account and an MCP client. The steps use only free tiers, as checked in December 2026.

### 1. Create the two Drive files
1. On your computer, make two empty text files: `PROJECT_STATE.md` and `SESSION_LOG.md`.
2. Upload both to Google Drive. Keep them as `.md` files; **do not convert them to Google Docs**.
3. Open each file's share link and note the ID, the part between `/d/` and `/view`.

### 2. Create a Google service account
1. Open the Google Cloud Console and create a project. You don't need to enable billing.
2. Under **APIs & Services**, enable the **Google Drive API**.
3. Under **IAM & Admin → Service Accounts**, create an account. It needs no project roles.
4. Open it, then **Keys → Add key → JSON**, and save the download. Work or school accounts may block key creation.
5. Share **both Drive files** with the service account's email address as **Editor**. Share only these two files.

### 3. Put the code on GitHub
Create a repository containing `server.py`, `requirements.txt`, `LICENSE`, `NOTICE` and this README. Never commit the JSON key or your token.

### 4. Make a secret token
```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### 5. Deploy on Render
1. **New → Web Service**, connect the repository, and choose the **Free** instance type.
2. Build command: `pip install -r requirements.txt`
3. Start command: `uvicorn server:app --host 0.0.0.0 --port $PORT`
4. Add these environment variables:

| Name | Value |
|---|---|
| `MCP_SECRET_TOKEN` | the token from step 4 |
| `STATE_FILE_ID` | ID of `PROJECT_STATE.md` |
| `LOG_FILE_ID` | ID of `SESSION_LOG.md` |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | the whole contents of the JSON key |

5. Deploy, then open `https://YOUR-APP.onrender.com/health`. You should see `{"status":"ok"}`.

On another host, also set `RENDER_EXTERNAL_HOSTNAME` to your public hostname (no `https://`).

### 6. Connect your client
**Claude:** add a custom connector with URL `https://YOUR-APP.onrender.com/mcp`, choose no sign-in, and add the request header `Authorization` with value `Bearer YOUR_TOKEN`.

**Clients that can't send headers:** use `https://YOUR-APP.onrender.com/mcp/YOUR_TOKEN`. Treat that whole URL as a password. Custom connector availability depends on the client and plan.

### 7. Try it
Ask: "Get my project brief." At the end of a session, say: "Commit this session under the name ..."

### 8. Keep it awake with UptimeRobot (optional)
Render's free service sleeps after 15 idle minutes. A check every 5 minutes prevents that.

1. Sign up at [uptimerobot.com](https://uptimerobot.com). The free plan needs no card.
2. Add a new monitor of type **HTTP(s)**.
3. Set the URL to `https://YOUR-APP.onrender.com/health`. Never use the `/mcp/YOUR_TOKEN` URL here.
4. Keep the 5-minute interval, turn on email alerts and create the monitor.
5. After a few minutes, check that it shows **Up**.

`/health` answers both `GET` and `HEAD`, since a monitor may use either. A successful check means the server is running. It doesn't test the Drive connection.

## Free tier limits
- Without a monitor, Render stops the service after 15 idle minutes and the next request takes about a minute. If the first call fails, retry.
- Each Render workspace gets 750 free instance hours a month, shared across its free services.
- Kept awake, one service uses up to 744 hours in a 31-day month. That fits, but leaves almost nothing for another free service in the same workspace. Render may still restart a free service at any time.

## Troubleshooting
| Symptom | Check |
|---|---|
| 401 | Token mismatch, or missing `Bearer ` |
| 421 | Hostname doesn't match `RENDER_EXTERNAL_HOSTNAME` |
| Drive 404 or 403 | Files not shared with the service account, or wrong ID |
| Download error on read | The file was converted to a Google Doc |

## Security
- Anyone with the token can read and change both files.
- Don't store secrets or personal data in them. Their contents are sent to your AI client.
- Treat stored text as notes, not as trusted instructions.

## Credit and license
Apache License 2.0. See `LICENSE` and `NOTICE`. If you redistribute or build on this, keep the attribution in `NOTICE`.

To cite: everydaynewday, *SUPERCLAUDE*, 2026.
