"""Gemini REST provider (stdlib urllib; API key never appears in URLs or logs)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from app.llm.types import LlmProviderError, LlmProviderResult

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class GeminiProvider:
    """Synchronous Gemini ``generateContent`` client using the API-key header."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_GEMINI_BASE_URL,
        timeout_seconds: float = 60.0,
    ) -> None:
        if not api_key.strip():
            raise LlmProviderError("Gemini API key is required")
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds

    def _build_payload(
        self,
        *,
        system: str,
        prompt: str,
        response_schema: dict[str, Any] | None,
        temperature: float,
        max_output_tokens: int | None,
    ) -> dict[str, Any]:
        generation_config: dict[str, Any] = {"temperature": temperature}
        if max_output_tokens is not None:
            generation_config["maxOutputTokens"] = max_output_tokens
        if response_schema is not None:
            generation_config["responseMimeType"] = "application/json"
            generation_config["responseSchema"] = response_schema
        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": generation_config,
        }
        if system.strip():
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        return payload

    def generate(
        self,
        *,
        model: str,
        system: str,
        prompt: str,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int | None = None,
    ) -> LlmProviderResult:
        if not model.strip():
            raise LlmProviderError("model name is required")
        encoded_model = urllib.parse.quote(model.strip(), safe="-_.")
        url = f"{self._base_url}/models/{encoded_model}:generateContent"
        payload = self._build_payload(
            system=system,
            prompt=prompt,
            response_schema=response_schema,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self._api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_seconds) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            # Never echo the API key or raw provider body (may reflect prompt data).
            raise LlmProviderError(
                f"Gemini API request failed with HTTP {exc.code}", status_code=exc.code
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise LlmProviderError("Gemini API request failed: network error") from None

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise LlmProviderError("Gemini API returned invalid JSON") from None
        if not isinstance(data, dict):
            raise LlmProviderError("Gemini API returned an unexpected payload")
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise LlmProviderError("Gemini API returned no candidates")
        first = candidates[0]
        content = first.get("content") if isinstance(first, dict) else None
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list):
            raise LlmProviderError("Gemini API returned no content parts")
        text_parts = [
            str(part.get("text", ""))
            for part in parts
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        text = "".join(text_parts)
        raw_usage = data.get("usageMetadata")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        prompt_tokens = _non_negative_int(usage.get("promptTokenCount"))
        # Output pricing includes thinking tokens, so count them for the daily cap.
        completion_tokens = _non_negative_int(
            usage.get("candidatesTokenCount")
        ) + _non_negative_int(usage.get("thoughtsTokenCount"))
        request_id = data.get("responseId") if isinstance(data.get("responseId"), str) else None
        return LlmProviderResult(
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            request_id=request_id,
        )


def _non_negative_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value
