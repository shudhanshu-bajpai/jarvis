"""Gemini LLM Gateway with model tiering, structured Pydantic outputs, retries, and telemetry."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any, Literal, Protocol, Type, TypeVar

import requests
from pydantic import BaseModel

from .contracts import UsageMetrics


ModelTier = Literal["fast", "strong"]
TModel = TypeVar("TModel", bound=BaseModel)

# Approximate USD per 1M tokens for internal budget/cost telemetry.
_PRICING_PER_MILLION: dict[str, tuple[float, float, float]] = {
    # model_prefix: (input_usd, cached_input_usd, output_usd)
    "gemini-2.5-flash": (0.15, 0.0375, 0.60),
    "gemini-2.5-pro": (1.25, 0.3125, 10.00),
    "gemini-2.0-flash": (0.10, 0.025, 0.40),
}


@dataclass(frozen=True)
class LLMCallResult:
    parsed: BaseModel
    usage: UsageMetrics
    raw_text: str


class LLMGateway(Protocol):
    """Interface implemented by GeminiLLMGateway and deterministic test fakes."""

    def generate_structured(
        self,
        *,
        tier: ModelTier,
        system_prompt: str,
        user_prompt: str,
        response_model: Type[TModel],
        temperature: float = 0.2,
    ) -> LLMCallResult: ...


def estimate_cost_usd(model: str, input_tokens: int, cached_tokens: int, output_tokens: int) -> float:
    non_cached_input = max(0, input_tokens - cached_tokens)
    in_rate, cache_rate, out_rate = (0.15, 0.0375, 0.60)
    for prefix, rates in _PRICING_PER_MILLION.items():
        if model.startswith(prefix):
            in_rate, cache_rate, out_rate = rates
            break
    return round(
        (non_cached_input * in_rate + cached_tokens * cache_rate + output_tokens * out_rate) / 1_000_000,
        6,
    )


class GeminiLLMGateway:
    """HTTP adapter for the Gemini generateContent API using existing `requests` dependency."""

    BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        fast_model: str | None = None,
        strong_model: str | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
    ) -> None:
        self.api_key = api_key or os.getenv("GEMINI_API_KEY", "")
        self.fast_model = fast_model or os.getenv("JARVIS_GEMINI_FAST_MODEL", "gemini-2.5-flash")
        self.strong_model = strong_model or os.getenv("JARVIS_GEMINI_STRONG_MODEL", "gemini-2.5-pro")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries

    def resolve_model(self, tier: ModelTier) -> str:
        return self.fast_model if tier == "fast" else self.strong_model

    def generate_structured(
        self,
        *,
        tier: ModelTier,
        system_prompt: str,
        user_prompt: str,
        response_model: Type[TModel],
        temperature: float = 0.2,
    ) -> LLMCallResult:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured.")

        model = self.resolve_model(tier)
        url = f"{self.BASE_URL}/{model}:generateContent"
        schema_hint = json.dumps(response_model.model_json_schema())
        payload: dict[str, Any] = {
            "system_instruction": {"parts": [{"text": f"{system_prompt}\n\nJSON Schema:\n{schema_hint}"}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
            },
        }

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            started = time.monotonic()
            try:
                response = requests.post(
                    url,
                    params={"key": self.api_key},
                    json=payload,
                    timeout=self.timeout_seconds,
                )
                if response.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(0.5 * (2**attempt))
                    continue
                response.raise_for_status()
                body = response.json()
                raw_text = self._extract_text(body)
                parsed = response_model.model_validate_json(raw_text)
                usage_meta = body.get("usageMetadata") or {}
                in_toks = int(usage_meta.get("promptTokenCount") or 0)
                cached_toks = int(usage_meta.get("cachedContentTokenCount") or 0)
                out_toks = int(usage_meta.get("candidatesTokenCount") or 0)
                latency_ms = int((time.monotonic() - started) * 1000)
                usage = UsageMetrics(
                    input_tokens=in_toks,
                    cached_tokens=cached_toks,
                    output_tokens=out_toks,
                    cost_usd=estimate_cost_usd(model, in_toks, cached_toks, out_toks),
                    latency_ms=latency_ms,
                    model=model,
                )
                return LLMCallResult(parsed=parsed, usage=usage, raw_text=raw_text)
            except Exception as error:
                last_error = error
                if attempt < self.max_retries:
                    time.sleep(0.5 * (2**attempt))
                    continue
                raise
        raise RuntimeError(f"Gemini call failed: {last_error}")

    @staticmethod
    def _extract_text(body: dict[str, Any]) -> str:
        candidates = body.get("candidates") or []
        if not candidates:
            raise ValueError("Gemini returned no candidates.")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(str(part.get("text") or "") for part in parts).strip()
        if text.startswith("```"):
            text = text.strip("`").removeprefix("json").strip()
        return text
