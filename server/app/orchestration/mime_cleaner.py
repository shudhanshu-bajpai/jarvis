"""MIME normalization and noise stripping for Gmail messages.

Strips HTML boilerplate, scripts/styles, tracking pixels, common email
signatures, and repeated quoted reply chains before text reaches an LLM.
"""

from __future__ import annotations

import base64
import binascii
import html
import re
from dataclasses import dataclass
from typing import Any


_SCRIPT_STYLE_RE = re.compile(r"<(script|style|head|title)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|br|tr|li|h[1-6]|blockquote|hr)[^>]*>", re.IGNORECASE)
_ANY_TAG_RE = re.compile(r"<[^>]+>")
_TRACKING_URL_RE = re.compile(r"https?://\S{120,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_TRAILING_WS_RE = re.compile(r"[ \t]+\n")

# Quoted reply boundaries commonly added by Gmail, Outlook, and Apple Mail.
_QUOTE_HEADER_PATTERNS = (
    re.compile(r"^On\s+.+?wrote:\s*$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}\s*$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^-{2,}\s*Forwarded message\s*-{2,}\s*$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^From:\s+.+\nSent:\s+.+\nTo:\s+.+", re.IGNORECASE | re.MULTILINE),
)

_SIGNATURE_PATTERNS = (
    re.compile(r"\n--\s*\n.*", re.DOTALL),
    re.compile(r"\nSent from my (?:iPhone|iPad|Android|Galaxy|Pixel|Mobile).*", re.IGNORECASE | re.DOTALL),
    re.compile(r"\nGet Outlook for (?:iOS|Android).*", re.IGNORECASE | re.DOTALL),
)


@dataclass(frozen=True)
class CleanedMessage:
    message_id: str
    thread_id: str
    sender: str
    recipients: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    date_header: str
    rfc_message_id: str
    labels: tuple[str, ...]
    is_sent: bool
    cleaned_text: str
    has_attachments: bool
    attachment_names: tuple[str, ...]


def decode_base64url(data: str) -> str:
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError):
        return ""
    return raw.decode("utf-8", errors="replace")


def html_to_clean_text(raw_html: str) -> str:
    text = _SCRIPT_STYLE_RE.sub(" ", raw_html)
    text = _COMMENT_RE.sub(" ", text)
    text = _BLOCK_TAG_RE.sub("\n", text)
    text = _ANY_TAG_RE.sub("", text)
    text = html.unescape(text)
    return text


def strip_quoted_replies_and_signatures(text: str) -> str:
    # Remove standard quote header trails first.
    for pattern in _QUOTE_HEADER_PATTERNS:
        match = pattern.search(text)
        if match and match.start() > 0:
            text = text[: match.start()]

    # Drop individual '>' quoted lines while preserving non-quoted content.
    lines = [line for line in text.splitlines() if not line.lstrip().startswith(">")]
    text = "\n".join(lines)

    # Strip boilerplate signatures only when meaningful text precedes them.
    for pattern in _SIGNATURE_PATTERNS:
        match = pattern.search(text)
        if match and match.start() >= 20:
            text = text[: match.start()]

    text = _TRACKING_URL_RE.sub("[long-link-omitted]", text)
    text = _TRAILING_WS_RE.sub("\n", text)
    text = _MULTI_NEWLINE_RE.sub("\n\n", text)
    return text.strip()


def _extract_parts(payload: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        filename = (part.get("filename") or "").strip()
        if filename:
            attachments.append(filename)

        mime_type = (part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        data = body.get("data")
        if data:
            decoded = decode_base64url(data)
            if mime_type == "text/plain":
                plain_parts.append(decoded)
            elif mime_type == "text/html":
                html_parts.append(decoded)

        for child in part.get("parts") or ():
            if isinstance(child, dict):
                walk(child)

    walk(payload)
    return plain_parts, html_parts, attachments


def _split_address_list(header_value: str | None) -> tuple[str, ...]:
    if not header_value:
        return ()
    parts = [item.strip() for item in header_value.split(",") if item.strip()]
    return tuple(parts)


def clean_gmail_message(message: dict[str, Any]) -> CleanedMessage:
    """Normalize a raw Gmail API message payload into compact, safe plain text."""
    payload = message.get("payload") or {}
    headers = {
        str(header.get("name", "")).lower(): str(header.get("value", ""))
        for header in payload.get("headers") or ()
        if isinstance(header, dict)
    }
    labels = tuple(str(label) for label in (message.get("labelIds") or ()))

    plain_parts, html_parts, attachments = _extract_parts(payload)
    if plain_parts:
        raw_text = "\n\n".join(plain_parts)
    elif html_parts:
        raw_text = "\n\n".join(html_to_clean_text(part) for part in html_parts)
    else:
        raw_text = html.unescape(str(message.get("snippet") or ""))

    cleaned_text = strip_quoted_replies_and_signatures(raw_text)
    if not cleaned_text:
        cleaned_text = html.unescape(str(message.get("snippet") or "")).strip()

    return CleanedMessage(
        message_id=str(message.get("id") or ""),
        thread_id=str(message.get("threadId") or ""),
        sender=headers.get("from", "").strip(),
        recipients=_split_address_list(headers.get("to")),
        cc=_split_address_list(headers.get("cc")),
        subject=headers.get("subject", "").strip(),
        date_header=headers.get("date", "").strip(),
        rfc_message_id=headers.get("message-id", "").strip(),
        labels=labels,
        is_sent="SENT" in labels,
        cleaned_text=cleaned_text,
        has_attachments=bool(attachments),
        attachment_names=tuple(attachments),
    )
