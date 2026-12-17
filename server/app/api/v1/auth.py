"""Web OAuth2 authentication and dashboard status endpoints for Gmail integration."""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import AuthorizedSession, Request as GoogleAuthRequest
from google_auth_oauthlib.flow import Flow
from psycopg.errors import LockNotAvailable
from requests import RequestException

from ...core.config import PROJECT_ROOT
from ...gmail_sync import (
    GMAIL_API,
    gmail_token_path,
    initialize_gmail_message_store,
    load_gmail_credentials,
    sync_gmail_messages,
)

router = APIRouter(tags=["auth"])

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
STATE_TTL_SECONDS = 600

# In-memory OAuth state -> {"code_verifier": str, "created_at": float, "redirect_uri": str}
_PENDING_STATES: dict[str, dict[str, Any]] = {}


def _dashboard_url() -> str:
    return (os.getenv("JARVIS_DASHBOARD_URL") or "http://localhost:3000").rstrip("/")


def _oauth_redirect_uri(request: Request) -> str:
    override = os.getenv("JARVIS_OAUTH_CALLBACK_URL")
    if override:
        return override
    base = str(request.base_url).rstrip("/")
    return f"{base}/auth/google/callback"


def _load_oauth_client_config() -> tuple[dict[str, Any], str]:
    """
    Prefer the Desktop ('installed') credentials.json for local dashboard OAuth because
    Google permits any http://localhost:<port>/<path> redirect URI without extra setup.
    Falls back to client_secret.json or GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET env vars.
    """
    server_dir = PROJECT_ROOT / "server"
    credentials_file = Path(os.getenv("GMAIL_CREDENTIALS_FILE") or server_dir / "credentials.json")
    if credentials_file.is_file():
        return json.loads(credentials_file.read_text(encoding="utf-8")), "credentials.json (desktop)"

    client_secret_file = server_dir / "client_secret.json"
    if client_secret_file.is_file():
        return json.loads(client_secret_file.read_text(encoding="utf-8")), "client_secret.json (web)"

    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    if client_id and client_secret:
        return (
            {
                "web": {
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            },
            "env",
        )
    raise HTTPException(
        status_code=503,
        detail="No Google OAuth client configuration found (credentials.json, client_secret.json, or env vars).",
    )


def _prune_states() -> None:
    now = time.time()
    expired = [k for k, v in _PENDING_STATES.items() if now - v["created_at"] > STATE_TTL_SECONDS]
    for k in expired:
        _PENDING_STATES.pop(k, None)


def _save_token_atomic(token_json: str) -> None:
    token_path = gmail_token_path()
    token_path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=token_path.parent, delete=False) as tmp:
        tmp_path = tmp.name
        try:
            tmp.write(token_json)
            tmp.close()
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, token_path)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)


@router.get("/auth/google/login")
def google_login(request: Request) -> RedirectResponse:
    """Start Google OAuth2 authorization flow from the Jarvis web dashboard."""
    _prune_states()
    client_config, _ = _load_oauth_client_config()
    redirect_uri = _oauth_redirect_uri(request)

    flow = Flow.from_client_config(
        client_config,
        scopes=GMAIL_SCOPES,
        redirect_uri=redirect_uri,
        autogenerate_code_verifier=True,
    )
    state = secrets.token_urlsafe(32)
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
        state=state,
    )
    _PENDING_STATES[state] = {
        "code_verifier": flow.code_verifier,
        "redirect_uri": redirect_uri,
        "created_at": time.time(),
    }
    return RedirectResponse(url=auth_url, status_code=302)


@router.get("/auth/google/callback")
def google_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> RedirectResponse:
    """Exchange Google OAuth2 code for tokens, persist token.json, and redirect to dashboard."""
    dashboard = _dashboard_url()
    if error:
        return RedirectResponse(url=f"{dashboard}/?{urlencode({'auth': 'error', 'reason': error})}")
    if not code or not state:
        return RedirectResponse(
            url=f"{dashboard}/?{urlencode({'auth': 'error', 'reason': 'missing_code_or_state'})}"
        )

    _prune_states()
    pending = _PENDING_STATES.pop(state, None)
    if not pending:
        return RedirectResponse(
            url=f"{dashboard}/?{urlencode({'auth': 'error', 'reason': 'expired_or_invalid_state'})}"
        )

    try:
        client_config, _ = _load_oauth_client_config()
        flow = Flow.from_client_config(
            client_config,
            scopes=GMAIL_SCOPES,
            redirect_uri=pending["redirect_uri"],
            state=state,
            code_verifier=pending.get("code_verifier"),
        )
        flow.fetch_token(code=code)
        credentials = flow.credentials
        if not credentials.refresh_token:
            return RedirectResponse(
                url=f"{dashboard}/?{urlencode({'auth': 'error', 'reason': 'no_refresh_token_returned'})}"
            )
        _save_token_atomic(credentials.to_json())
    except Exception as exc:
        return RedirectResponse(
            url=f"{dashboard}/?{urlencode({'auth': 'error', 'reason': str(exc)[:180]})}"
        )

    return RedirectResponse(url=f"{dashboard}/?auth=connected", status_code=302)


@router.post("/auth/google/disconnect")
def google_disconnect() -> dict[str, Any]:
    """Remove local token.json so the user can reconnect or switch Gmail accounts."""
    token_path = gmail_token_path()
    if token_path.is_file():
        token_path.unlink()
        return {"disconnected": True}
    return {"disconnected": False}


@router.get("/integrations/gmail/status")
def gmail_status(
    request: Request,
    verify: bool = Query(default=True, description="Test refreshing the stored OAuth token."),
) -> dict[str, Any]:
    """Return live status of Gmail OAuth, Pub/Sub watch checkpoint, events, and messages."""
    pool = request.app.state.db_pool
    with pool.connection() as conn:
        events_count, latest_event_at = conn.execute(
            "SELECT count(*), max(received_at) FROM gmail_pubsub_events"
        ).fetchone()
        messages_count, latest_message_at = conn.execute(
            "SELECT count(*), max(received_at) FROM gmail_messages"
        ).fetchone()
        sync_row = conn.execute(
            "SELECT mailbox, history_id, tracking_started_at FROM gmail_sync_state ORDER BY tracking_started_at DESC LIMIT 1"
        ).fetchone()

    token_path = gmail_token_path()
    token_exists = token_path.is_file()
    token_expiry: str | None = None
    if token_exists:
        try:
            raw = json.loads(token_path.read_text(encoding="utf-8"))
            token_expiry = raw.get("expiry")
        except Exception:
            pass

    auth_state = "not_connected"
    auth_error: str | None = None
    mailbox: str | None = sync_row[0] if sync_row else None

    creds = None
    try:
        creds = load_gmail_credentials()
    except Exception as exc:
        auth_state = "needs_reauth"
        auth_error = str(exc)

    if creds is not None:
        if verify:
            try:
                creds.refresh(GoogleAuthRequest())
                auth_state = "connected"
                if creds.expiry:
                    token_expiry = creds.expiry.isoformat()
                if not mailbox:
                    with AuthorizedSession(creds, refresh_timeout=10) as session:
                        prof = session.get(f"{GMAIL_API}/profile", timeout=10)
                        if prof.ok:
                            mailbox = prof.json().get("emailAddress")
            except RefreshError as exc:
                auth_state = "needs_reauth"
                auth_error = str(exc)
            except Exception as exc:
                auth_state = "needs_reauth"
                auth_error = str(exc)
        else:
            auth_state = "connected"

    try:
        _, client_source = _load_oauth_client_config()
    except HTTPException:
        client_source = "missing"

    return {
        "auth_state": auth_state,
        "auth_error": auth_error,
        "mailbox": mailbox,
        "token_exists": token_exists,
        "token_expiry": token_expiry,
        "oauth_client_source": client_source,
        "oauth_callback_url": _oauth_redirect_uri(request),
        "pubsub_topic": os.getenv("GMAIL_PUBSUB_TOPIC"),
        "pubsub_audience": os.getenv("GMAIL_PUBSUB_AUDIENCE"),
        "pubsub_events_count": events_count,
        "latest_event_at": latest_event_at.isoformat() if latest_event_at else None,
        "messages_count": messages_count,
        "latest_message_at": latest_message_at.isoformat() if latest_message_at else None,
        "sync_state": (
            {
                "mailbox": sync_row[0],
                "history_id": sync_row[1],
                "tracking_started_at": sync_row[2].isoformat() if sync_row[2] else None,
            }
            if sync_row
            else None
        ),
    }


@router.post("/integrations/gmail/watch")
def register_gmail_watch(request: Request) -> dict[str, Any]:
    """Initialize gmail_sync_state checkpoint and register/renew Gmail Pub/Sub watch."""
    topic = os.getenv("GMAIL_PUBSUB_TOPIC")
    if not topic:
        raise HTTPException(
            status_code=503,
            detail="Set GMAIL_PUBSUB_TOPIC in server/.env before enabling watch.",
        )
    credentials = load_gmail_credentials()
    if credentials is None:
        raise HTTPException(status_code=401, detail="Connect Gmail first before enabling watch.")

    pool = request.app.state.db_pool
    try:
        with AuthorizedSession(credentials, refresh_timeout=15) as session:
            initialize_gmail_message_store(pool)
            pre_status, pre_saved = sync_gmail_messages(pool, session, wait_for_lock=True)
            response = session.post(f"{GMAIL_API}/watch", json={"topicName": topic}, timeout=15)
            response.raise_for_status()
            watch_data = response.json()
            post_status, post_saved = sync_gmail_messages(pool, session)
    except LockNotAvailable as exc:
        raise HTTPException(status_code=409, detail="Another Gmail sync is currently running.") from exc
    except GoogleAuthError as exc:
        raise HTTPException(status_code=401, detail=f"Gmail auth failed: {exc}") from exc
    except RequestException as exc:
        detail = exc.response.text if exc.response is not None else str(exc)
        raise HTTPException(status_code=502, detail=f"Gmail watch API failed: {detail[:300]}") from exc

    return {
        "watch_enabled": True,
        "history_id": watch_data.get("historyId"),
        "expiration": watch_data.get("expiration"),
        "sync_status": post_status if post_saved else pre_status,
        "messages_saved": pre_saved + post_saved,
    }


@router.post("/integrations/gmail/sync-now")
def trigger_manual_sync(request: Request) -> dict[str, Any]:
    """Trigger a Gmail sync directly from the local dashboard."""
    credentials = load_gmail_credentials()
    if credentials is None:
        raise HTTPException(status_code=401, detail="Connect Gmail before syncing.")
    try:
        with AuthorizedSession(credentials, refresh_timeout=15) as session:
            status, saved = sync_gmail_messages(request.app.state.db_pool, session, wait_for_lock=True)
    except GoogleAuthError as exc:
        raise HTTPException(status_code=401, detail=f"Gmail auth failed: {exc}") from exc
    except RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Gmail sync failed: {exc}") from exc

    return {"status": status, "messages_saved": saved}


@router.get("/integrations/gmail/messages")
def list_gmail_messages(
    request: Request,
    limit: int = Query(default=25, ge=1, le=100),
) -> dict[str, Any]:
    """List recently synced Gmail messages from PostgreSQL."""
    with request.app.state.db_pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT mailbox, gmail_message_id, thread_id, sender, subject, received_at,
                   message->>'snippet' AS snippet
            FROM gmail_messages
            ORDER BY received_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
    return {
        "messages": [
            {
                "mailbox": r[0],
                "gmail_message_id": r[1],
                "thread_id": r[2],
                "sender": r[3] or "Unknown sender",
                "subject": r[4] or "(No subject)",
                "received_at": r[5].isoformat() if r[5] else None,
                "snippet": r[6] or "",
            }
            for r in rows
        ]
    }


@router.get("/integrations/gmail/events")
def list_pubsub_events(
    request: Request,
    limit: int = Query(default=25, ge=1, le=100),
) -> dict[str, Any]:
    """List recently received Gmail Pub/Sub webhook events."""
    with request.app.state.db_pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT message_id, email_address, history_id, published_at, received_at
            FROM gmail_pubsub_events
            ORDER BY received_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
    return {
        "events": [
            {
                "message_id": r[0],
                "email_address": r[1],
                "history_id": r[2],
                "published_at": r[3].isoformat() if r[3] else None,
                "received_at": r[4].isoformat() if r[4] else None,
            }
            for r in rows
        ]
    }
