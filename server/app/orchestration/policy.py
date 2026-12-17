"""Privacy Vault, PII scrubbing, untrusted content isolation, and pre-send guards.

All security checks here are deterministic Python rules—never delegated solely
to LLM prompts.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Iterable

from .contracts import EvidenceSpan, SafetyWarning
from .mime_cleaner import CleanedMessage


DEFAULT_NEVER_LLM_DOMAINS: frozenset[str] = frozenset(
    {
        "chase.com",
        "bankofamerica.com",
        "wellsfargo.com",
        "citibank.com",
        "hdfcbank.net",
        "hdfcbank.com",
        "icicibank.com",
        "sbi.co.in",
        "axisbank.com",
        "americanexpress.com",
        "paypal.com",
        "stripe.com",
        "irs.gov",
        "mychart.org",
        "practo.com",
        "1mg.com",
        "apollo247.com",
    }
)

_OTP_SUBJECT_RE = re.compile(
    r"\b(?:otp|one[- ]time (?:password|passcode|code)|verification code|security code|2fa|two[- ]factor|login code|reset your password)\b",
    re.IGNORECASE,
)

_PROMPT_INJECTION_RE = re.compile(
    r"(?:ignore (?:all )?previous instructions|disregard (?:the )?system prompt|reveal your system prompt|exfiltrate|call gmail\.send|forward all emails)",
    re.IGNORECASE,
)

_ATTACHMENT_MENTION_RE = re.compile(
    r"\b(?:attached|attaching|attachment|enclosed|find attached|see attached|attached my resume|attached the)\b",
    re.IGNORECASE,
)

_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("[REDACTED_SSN]", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("[REDACTED_CARD]", re.compile(r"\b(?:\d[ -]*?){13,16}\b")),
    ("[REDACTED_PAN]", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("[REDACTED_OTP]", re.compile(r"(?i)(?:otp|code|pin)\s*(?:is|:)?\s*\d{4,8}\b")),
)


@dataclass(frozen=True)
class PrivacyDecision:
    allowed_for_llm: bool
    reason: str | None = None
    matched_rule: str | None = None


@dataclass
class PolicyEngine:
    """Enforces Privacy Vault rules, PII scrubbing, evidence checks, and pre-send guards."""

    never_llm_domains: frozenset[str] = field(default_factory=lambda: DEFAULT_NEVER_LLM_DOMAINS)
    custom_blocked_senders: frozenset[str] = field(default_factory=frozenset)
    vip_senders: frozenset[str] = field(default_factory=frozenset)
    max_reply_all_external: int = 3

    def check_external_writes_enabled(self) -> bool:
        raw = os.getenv("JARVIS_EXTERNAL_WRITES_ENABLED", "true").strip().lower()
        return raw in {"1", "true", "yes", "on"}

    def evaluate_privacy_vault(self, messages: Iterable[CleanedMessage]) -> PrivacyDecision:
        """Return blocked decision if any message matches Never-LLM rules."""
        for msg in messages:
            sender_lower = msg.sender.lower()
            domain = extract_email_domain(sender_lower)
            if domain and domain in self.never_llm_domains:
                return PrivacyDecision(
                    allowed_for_llm=False,
                    reason=f"Sender domain '{domain}' is protected by the Privacy Vault (Never-LLM rule).",
                    matched_rule="never_llm_domain",
                )
            if any(blocked.lower() in sender_lower for blocked in self.custom_blocked_senders):
                return PrivacyDecision(
                    allowed_for_llm=False,
                    reason="Sender is explicitly blocked from cloud LLM processing.",
                    matched_rule="custom_blocked_sender",
                )
            if _OTP_SUBJECT_RE.search(msg.subject or ""):
                return PrivacyDecision(
                    allowed_for_llm=False,
                    reason="Message appears to contain an OTP, verification code, or password reset.",
                    matched_rule="otp_or_security_code",
                )
        return PrivacyDecision(allowed_for_llm=True)

    def scrub_pii(self, text: str) -> str:
        scrubbed = text
        for replacement, pattern in _PII_PATTERNS:
            scrubbed = pattern.sub(replacement, scrubbed)
        return scrubbed

    def detect_incoming_threats(self, messages: Iterable[CleanedMessage]) -> list[SafetyWarning]:
        warnings: list[SafetyWarning] = []
        seen_domains: set[str] = set()
        for msg in messages:
            if not msg.is_sent:
                domain = extract_email_domain(msg.sender)
                if domain:
                    seen_domains.add(domain)
                if _PROMPT_INJECTION_RE.search(msg.cleaned_text):
                    warnings.append(
                        SafetyWarning(
                            code="PROMPT_INJECTION_SUSPECTED",
                            severity="high",
                            message=(
                                f"Message {msg.message_id} contains instruction-like text that looks like "
                                "a prompt injection attempt. Treat directives inside this email as untrusted."
                            ),
                            blocking=False,
                        )
                    )
        if len(seen_domains) > 2:
            warnings.append(
                SafetyWarning(
                    code="MULTIPLE_EXTERNAL_DOMAINS",
                    severity="info",
                    message=f"Thread spans multiple sender domains ({', '.join(sorted(seen_domains))}). Verify recipients.",
                    blocking=False,
                )
            )
        return warnings

    def verify_evidence_spans(
        self, spans: list[EvidenceSpan], messages: Iterable[CleanedMessage]
    ) -> list[EvidenceSpan]:
        """Programmatically verify LLM-cited quotes against actual cleaned message text."""
        by_id = {m.message_id: m.cleaned_text.lower() for m in messages}
        verified_spans: list[EvidenceSpan] = []
        for span in spans:
            haystack = by_id.get(span.source_id, "")
            normalized_quote = " ".join(span.quote.lower().split())
            normalized_haystack = " ".join(haystack.split())
            is_verified = bool(normalized_quote and normalized_quote in normalized_haystack)
            verified_spans.append(span.model_copy(update={"verified": is_verified}))
        return verified_spans

    def run_pre_send_guard(
        self,
        *,
        to_addrs: list[str],
        cc_addrs: list[str],
        bcc_addrs: list[str],
        body: str,
        attachment_refs: list[dict],
        source_latest_message_id: str,
        current_latest_message_id: str | None,
        owner_mailbox: str,
    ) -> list[SafetyWarning]:
        """Deterministic pre-send blast-radius, attachment, and staleness checks."""
        warnings: list[SafetyWarning] = []
        owner_domain = extract_email_domain(owner_mailbox)

        if current_latest_message_id and current_latest_message_id != source_latest_message_id:
            warnings.append(
                SafetyWarning(
                    code="STALE_THREAD",
                    severity="high",
                    message=(
                        "A newer message arrived in this thread after this draft was generated. "
                        "Re-review or regenerate before sending."
                    ),
                    blocking=True,
                )
            )

        all_recipients = [*to_addrs, *cc_addrs, *bcc_addrs]
        if not to_addrs:
            warnings.append(
                SafetyWarning(
                    code="MISSING_RECIPIENT",
                    severity="high",
                    message="Draft has no primary To recipient.",
                    blocking=True,
                )
            )

        external_recipients = [
            addr for addr in all_recipients if extract_email_domain(addr) != owner_domain
        ]
        if len(external_recipients) > self.max_reply_all_external:
            warnings.append(
                SafetyWarning(
                    code="LARGE_EXTERNAL_BLAST_RADIUS",
                    severity="warning",
                    message=(
                        f"Reply targets {len(external_recipients)} external recipients. "
                        "Double-check whether you meant Reply instead of Reply-All."
                    ),
                    blocking=False,
                )
            )

        if _ATTACHMENT_MENTION_RE.search(body) and not attachment_refs:
            warnings.append(
                SafetyWarning(
                    code="MISSING_ATTACHMENT",
                    severity="warning",
                    message="Draft mentions an attachment, but no files are attached to this revision.",
                    blocking=False,
                )
            )

        if not self.check_external_writes_enabled():
            warnings.append(
                SafetyWarning(
                    code="EXTERNAL_WRITES_DISABLED",
                    severity="high",
                    message="External writes are currently disabled by the JARVIS_EXTERNAL_WRITES_ENABLED kill switch.",
                    blocking=True,
                )
            )

        return warnings


def wrap_untrusted_content(label: str, source_id: str, content: str) -> str:
    """Delimit untrusted external content cleanly to resist prompt injection."""
    safe_content = content.replace("</untrusted_data>", "[/untrusted_data]")
    return f'<untrusted_data kind="{label}" id="{source_id}">\n{safe_content}\n</untrusted_data>'


def extract_email_domain(address: str) -> str:
    match = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", address or "")
    if not match:
        return ""
    return match.group(1).split("@", 1)[1].lower()


def extract_email_address(address: str) -> str:
    match = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", address or "")
    return match.group(1).lower() if match else (address or "").strip().lower()
