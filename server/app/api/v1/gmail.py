import logging
import os
from secrets import compare_digest
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import AuthorizedSession
from requests import RequestException

from ...gmail_sync import load_gmail_credentials, sync_gmail_messages


router = APIRouter()
bearer = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)


@router.post("/integrations/gmail/sync")
def sync_gmail(
    request: Request,
    authorization: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> dict[str, str | int]:
    token = os.getenv("GMAIL_SYNC_TOKEN")
    if not token:
        raise HTTPException(status_code=503, detail="Set GMAIL_SYNC_TOKEN to enable manual Gmail sync.")
    if authorization is None or not compare_digest(authorization.credentials.encode(), token.encode()):
        raise HTTPException(status_code=401, detail="Invalid sync token.", headers={"WWW-Authenticate": "Bearer"})

    return run_gmail_sync(request)


def run_gmail_sync(request: Request, mailbox: str | None = None) -> dict[str, str | int]:
    try:
        credentials = load_gmail_credentials()
    except (OSError, ValueError, AttributeError) as error:
        raise HTTPException(status_code=503, detail="Could not read the Gmail OAuth token file.") from error
    if credentials is None:
        raise HTTPException(status_code=503, detail="Connect a Gmail account before syncing.")

    try:
        with AuthorizedSession(credentials, refresh_timeout=15) as session:
            status, saved = sync_gmail_messages(request.app.state.db_pool, session, expected_mailbox=mailbox)
    except RefreshError as error:
        logger.warning("Gmail sync could not refresh its OAuth credentials. Reconnect Gmail.")
        raise HTTPException(status_code=502, detail="Gmail rejected the credentials. Reconnect Gmail and retry.") from error
    except (GoogleAuthError, RequestException) as error:
        logger.warning("Gmail sync could not fetch updates (%s).", type(error).__name__)
        raise HTTPException(status_code=502, detail="Could not fetch Gmail updates. Retry the sync.") from error
    if status == "busy":
        raise HTTPException(status_code=409, detail="A Gmail sync is already running.")
    if status == "needs_checkpoint":
        raise HTTPException(status_code=503, detail="Set up the Gmail watch to initialize the mailbox checkpoint.")
    return {"status": status, "messages_saved": saved}
