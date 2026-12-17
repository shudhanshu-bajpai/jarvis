"""Deterministic canonical JSON hashing for approval payload binding."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def compute_canonical_payload_hash(payload: dict[str, Any]) -> str:
    """Compute a stable SHA-256 hex digest over a canonicalized action/draft payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_reply_payload(
    *,
    mailbox: str,
    thread_id: str,
    to_addrs: list[str],
    cc_addrs: list[str],
    bcc_addrs: list[str],
    subject: str,
    body: str,
    in_reply_to: str | None,
    references_header: str | None,
    attachment_refs: list[dict[str, Any]],
    source_latest_message_id: str,
) -> dict[str, Any]:
    return {
        "action_type": "gmail.send_reply",
        "mailbox": mailbox.lower(),
        "thread_id": thread_id,
        "to": [addr.strip() for addr in to_addrs],
        "cc": [addr.strip() for addr in cc_addrs],
        "bcc": [addr.strip() for addr in bcc_addrs],
        "subject": subject,
        "body": body,
        "in_reply_to": in_reply_to or "",
        "references": references_header or "",
        "attachments": attachment_refs,
        "source_latest_message_id": source_latest_message_id,
    }
