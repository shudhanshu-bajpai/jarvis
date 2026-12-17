import base64
import binascii
import json
import logging
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.id_token import verify_oauth2_token
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from ...core.config import (
    get_gmail_pubsub_audience,
    get_gmail_pubsub_service_account,
)
from ...gmail_integrations.gmail_events import store_gmail_pubsub_event
from .gmail import run_gmail_sync


router = APIRouter()
logger = logging.getLogger(__name__)


class PubSubMessage(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    message_id: StrictStr = Field(alias="messageId", min_length=1, max_length=256)
    data: StrictStr = Field(min_length=1, max_length=1_000_000)
    publish_time: datetime | None = Field(default=None, alias="publishTime")


class PubSubEnvelope(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    message: PubSubMessage
    subscription: StrictStr | None = None


def verify_pubsub_identity(
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    audience = get_gmail_pubsub_audience()
    service_account = get_gmail_pubsub_service_account()
    if not audience or not service_account:
        raise HTTPException(
            status_code=503,
            detail="Gmail Pub/Sub authentication is not configured.",
        )
    if not authorization or not authorization.startswith("Bearer "):
        logger.warning("Gmail webhook rejected a request without a Pub/Sub bearer token.")
        raise HTTPException(status_code=401, detail="Missing Pub/Sub bearer token.")

    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        logger.warning("Gmail webhook rejected an empty Pub/Sub bearer token.")
        raise HTTPException(status_code=401, detail="Missing Pub/Sub bearer token.")

    try:
        claims = verify_oauth2_token(
            token,
            GoogleAuthRequest(),
            audience=audience,
        )
    except ValueError as error:
        logger.warning("Gmail webhook rejected a Pub/Sub token that failed verification. Check the push audience.")
        raise HTTPException(status_code=401, detail="Invalid Pub/Sub bearer token.") from error
    except GoogleAuthError as error:
        raise HTTPException(
            status_code=503,
            detail="Could not verify the Pub/Sub bearer token.",
        ) from error

    if claims.get("email") != service_account or claims.get("email_verified") is not True:
        logger.warning("Gmail webhook rejected the Pub/Sub push identity. Check the configured service account.")
        raise HTTPException(status_code=401, detail="Pub/Sub identity is not authorized.")


def decode_notification(data: str) -> dict[str, Any] | None:
    try:
        normalized = data.strip().replace("-", "+").replace("_", "/")
        decoded = base64.b64decode(normalized + "=" * (-len(normalized) % 4), validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(status_code=400, detail="Invalid Pub/Sub message data.") from error

    try:
        notification = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    return notification if isinstance(notification, dict) else None


def _gmail_fields(notification: dict[str, Any] | None) -> tuple[str | None, str | None]:
    if notification is None:
        return None, None

    email_address = notification.get("emailAddress")
    email = email_address if isinstance(email_address, str) else None

    history_id = notification.get("historyId")
    if isinstance(history_id, (str, int)) and not isinstance(history_id, bool):
        history = str(history_id)
    else:
        history = None
    return email, history


@router.post(
    "/integrations/webhook/gmail-events",
    dependencies=[Depends(verify_pubsub_identity)],
)
def receive_gmail_pubsub_event(envelope: PubSubEnvelope, request: Request) -> dict[str, Any]:
    notification = decode_notification(envelope.message.data)
    email_address, history_id = _gmail_fields(notification)
    envelope_data = envelope.model_dump(mode="json", by_alias=True)
    inserted = store_gmail_pubsub_event(
        request.app.state.db_pool,
        message_id=envelope.message.message_id,
        subscription=envelope.subscription,
        email_address=email_address,
        history_id=history_id,
        published_at=envelope.message.publish_time,
        notification=notification,
        envelope=envelope_data,
    )
    if email_address and history_id:
        # Retry sync on redelivery even when the notification row was already saved.
        run_gmail_sync(request, mailbox=email_address)
    return {
        "received": True,
        "messageId": envelope.message.message_id,
        "duplicate": not inserted,
    }
