from __future__ import annotations

import contextlib
import threading
from typing import Any

import httpx

from clio.ai.base import AIResponse, StructuredOutput, TokenUsage, is_reasoning_model, normalize_response_reason
from clio.ai.client import build_client, is_loopback_url
from clio.config import ProviderConfig, ProxyConfig
from clio.i18n import t
from clio.ratelimit import make_rate_limiter, wait_for_rate_limit
from clio.utils import mask_if_looks_like_key, retry_after_seconds, with_retry


def _usage_count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_OLLAMA_BASE_URL = "http://localhost:11434/v1"


class _InvalidJSONResponse(httpx.HTTPError):
    """A 2xx response that did not carry a usable JSON object."""


def _post_cancellable(
    client: httpx.Client,
    url: str,
    *,
    headers: dict[str, str],
    payload: dict,
    cancel_event: threading.Event,
) -> httpx.Response:
    """POST with a streaming read in a worker thread so cancel is prompt.

    A blocking ``client.post`` cannot be interrupted until ``timeout_sec``
    elapses.  Streaming puts the read in a worker; cancelling closes the client
    transport, which unblocks the pending read immediately.
    """
    outcome: dict[str, Any] = {}

    def send() -> None:
        try:
            with client.stream("POST", url, headers=headers, json=payload) as response:
                response.read()
                outcome["response"] = response
        except BaseException as exc:  # noqa: BLE001 - re-raised on the calling thread
            outcome["error"] = exc

    worker = threading.Thread(target=send, name="clio-openai-request", daemon=True)
    worker.start()
    while worker.is_alive():
        if cancel_event.wait(0.05):
            with contextlib.suppress(Exception):
                client.close()
            raise InterruptedError(t("utils.retry.cancelled", {"what": url}))
    worker.join(timeout=0.1)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["response"]


class OpenAICompatProvider:
    """OpenAI 及兼容 API（DeepSeek、通义、Moonshot、Ollama 等）。"""

    provider_id = "openai_compat"

    def __init__(self, cfg: ProviderConfig, proxy: ProxyConfig):
        # Local Ollama endpoints do not require an API key.
        from clio.credentials import credential_required

        if not cfg.api_key and credential_required(cfg.type):
            env_name = mask_if_looks_like_key(cfg.api_key_env) or t("ai.env_not_set")
            raise ValueError(t("ai.openai_missing_key", {"provider": cfg.name, "env": env_name}))
        self._api_key = cfg.api_key
        self._cfg = cfg
        default_base = _OLLAMA_BASE_URL if cfg.type == "ollama" else _DEFAULT_BASE_URL
        self._base_url = (cfg.base_url or default_base).rstrip("/")
        self._client = build_client(
            proxy,
            timeout=float(cfg.timeout_sec),
            loopback=is_loopback_url(self._base_url),
        )
        self._rl = make_rate_limiter(cfg.requests_per_minute)
        self._retry_attempts = max(1, cfg.retry_attempts + 1)
        self._max_tokens = cfg.max_tokens
        # One model rejecting response_format must not disable it for others.
        self._structured_output_disabled: set[str] = set()

    def close(self) -> None:
        self._client.close()

    @staticmethod
    def _response_format(structured_output: StructuredOutput) -> dict:
        if structured_output.schema is None:
            return {"type": "json_object"}
        return {
            "type": "json_schema",
            "json_schema": {
                "name": structured_output.name,
                "strict": True,
                "schema": structured_output.schema,
            },
        }

    @staticmethod
    def _structured_output_unsupported(response: httpx.Response) -> bool:
        if response.status_code not in {400, 422}:
            return False
        body = response.text.lower()
        return any(
            marker in body
            for marker in ("response_format", "response format", "json_schema", "json schema", "structured output")
        )

    def generate_text(
        self,
        prompt: str,
        model: str,
        cancel_event: threading.Event | None = None,
        *,
        temperature: float | None = None,
        system: str | None = None,
        structured_output: StructuredOutput | None = None,
    ) -> AIResponse:
        def _do() -> AIResponse:
            wait_for_rate_limit(self._rl, cancel_event, what=self.provider_id)
            messages: list[dict[str, str]] = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": prompt})
            payload: dict = {
                "model": model,
                "messages": messages,
            }
            if is_reasoning_model(self._cfg, model):
                # Reasoning models (e.g. GPT-5 / o-series) reject both fields.
                # Send the renamed token cap and omit temperature entirely.
                if self._max_tokens and self._max_tokens > 0:
                    payload["max_completion_tokens"] = int(self._max_tokens)
            else:
                if temperature is not None:
                    payload["temperature"] = float(temperature)
                # 0 / negative → omit max_tokens (provider default / unlimited)
                if self._max_tokens and self._max_tokens > 0:
                    payload["max_tokens"] = int(self._max_tokens)
            response_format = None
            if structured_output is not None and model not in self._structured_output_disabled:
                response_format = self._response_format(structured_output)
                payload["response_format"] = response_format
            headers = {"Content-Type": "application/json"}
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"
            url = f"{self._base_url}/chat/completions"

            def post(body: dict) -> httpx.Response:
                if cancel_event is None:
                    return self._client.post(url, headers=headers, json=body)
                return _post_cancellable(self._client, url, headers=headers, payload=body, cancel_event=cancel_event)

            response = post(payload)
            if response_format is not None and self._structured_output_unsupported(response):
                self._structured_output_disabled.add(model)
                retry_payload = {key: value for key, value in payload.items() if key != "response_format"}
                response = post(retry_payload)
            sc = response.status_code
            if sc == 429 or sc >= 500:
                raise httpx.HTTPStatusError(f"status {sc}", request=response.request, response=response)
            if 400 <= sc < 500:
                body = response.text[:200]
                raise ValueError(t("ai.api_error_response", {"url": self._base_url, "status": sc, "body": body}))
            try:
                data = response.json()
            except ValueError as exc:
                raise _InvalidJSONResponse(f"non-JSON response from {url}") from exc
            if not isinstance(data, dict):
                raise _InvalidJSONResponse(f"non-object JSON response from {url}")
            usage_raw = data.get("usage")
            usage = None
            if usage_raw:
                usage = TokenUsage(
                    prompt_tokens=_usage_count(usage_raw.get("prompt_tokens")),
                    completion_tokens=_usage_count(usage_raw.get("completion_tokens")),
                    total_tokens=_usage_count(usage_raw.get("total_tokens")),
                )
            choice0 = (data.get("choices") or [{}])[0]
            finish_reason = normalize_response_reason(choice0.get("finish_reason"))
            raw_content = (choice0.get("message") or {}).get("content")
            content = raw_content if isinstance(raw_content, str) else ""
            block_reason = None
            if finish_reason in {"content_filter", "content_filtered"}:
                block_reason = finish_reason
            return AIResponse(
                text="" if block_reason is not None else content,
                token_usage=usage,
                finish_reason=finish_reason,
                block_reason=block_reason,
            )

        return with_retry(
            _do,
            attempts=self._retry_attempts,
            base_delay=1.0,
            max_delay=60.0,
            retry_on=(httpx.HTTPError,),
            delay_for=retry_after_seconds,
            cancel_event=cancel_event,
            what=t("ai.retry_what_openai", {"url": self._base_url}),
        )
