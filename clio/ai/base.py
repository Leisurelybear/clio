from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from clio._str_enum import StrEnum


class TaskName(StrEnum):
    VIDEO_ANALYZE = "video_analyze"
    VOICEOVER = "voiceover"
    VLOG_PLAN = "vlog_plan"
    REFINE_TEXT = "refine_text"


class ProviderCapability(StrEnum):
    TEXT = "text"
    VIDEO = "video"
    REASONING = "reasoning"


@dataclass(frozen=True)
class StructuredOutput:
    """Provider-neutral request for a native JSON response."""

    name: str
    schema: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not self.name or any(not (char.isalnum() or char in "_-") for char in self.name):
            raise ValueError("StructuredOutput.name must contain only letters, digits, '_' or '-'")
        if self.schema is not None:
            object.__setattr__(self, "schema", dict(self.schema))


@dataclass(frozen=True)
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def __post_init__(self) -> None:
        for field_name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = getattr(self, field_name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"TokenUsage.{field_name} must be a non-negative int")


def normalize_response_reason(value: object) -> str | None:
    """Normalize a provider reason while preserving its meaningful raw value."""
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


_TRUNCATED_FINISH_REASONS = {"length", "max_tokens", "max_output_tokens"}


def is_truncated_response(response: AIResponse) -> bool:
    """Return whether a completion stopped because it hit an output limit."""
    reason = response.finish_reason
    if reason is None:
        return False
    normalized = str(reason).rsplit(".", 1)[-1].strip().lower()
    return normalized in _TRUNCATED_FINISH_REASONS


@dataclass(frozen=True)
class AIResponse:
    """Normalized completion returned by every AI provider.

    ``finish_reason`` and ``block_reason`` always use the provider's raw,
    non-empty reason string when it is available.  A provider must return a
    blocked completion instead of raising so callers can handle every
    completion outcome through this one carrier.
    """

    text: str
    token_usage: TokenUsage | None = None
    finish_reason: str | None = None
    block_reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise TypeError("AIResponse.text must be str")
        if self.token_usage is not None and not isinstance(self.token_usage, TokenUsage):
            raise TypeError("AIResponse.token_usage must be TokenUsage or None")
        for field_name in ("finish_reason", "block_reason"):
            value = getattr(self, field_name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"AIResponse.{field_name} must be a non-empty str or None")
        if self.block_reason is not None and self.text:
            raise ValueError("A blocked AIResponse must not contain text")

    @property
    def blocked(self) -> bool:
        return self.block_reason is not None


@runtime_checkable
class TextAIProvider(Protocol):
    """纯文本 AI 能力（口播、规划等）。"""

    provider_id: str

    def generate_text(
        self,
        prompt: str,
        model: str,
        cancel_event: threading.Event | None = None,
        *,
        temperature: float | None = None,
        system: str | None = None,
        structured_output: StructuredOutput | None = None,
    ) -> AIResponse: ...

    def close(self) -> None: ...


@runtime_checkable
class VideoAIProvider(TextAIProvider, Protocol):
    """支持视频理解的 AI 能力。"""

    def analyze_video(
        self,
        video_path: str,
        prompt: str,
        model: str,
        progress_callback: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        *,
        temperature: float | None = None,
        system: str | None = None,
        structured_output: StructuredOutput | None = None,
        video_start_sec: float | None = None,
        video_end_sec: float | None = None,
        video_fps: float | None = None,
        media_resolution: str | None = None,
        reuse_upload: bool = False,
    ) -> AIResponse: ...


def provider_supports_video(cfg: object) -> bool:
    caps = getattr(cfg, "capabilities", None)
    if caps is None:
        return getattr(cfg, "type", None) == "gemini"
    return ProviderCapability.VIDEO.value in caps


def is_reasoning_model(cfg: object, model: str) -> bool:
    """Whether a model rejects OpenAI's ``temperature``/``max_tokens`` fields.

    Capability tags are configured on a provider: ``reasoning`` applies to all
    its models, ``reasoning:<model-id>` marks a single reasoning model.  This
    keeps the OpenAI-compatible transport generic — no model-name heuristics.
    """
    caps = getattr(cfg, "capabilities", None) or ()
    if ProviderCapability.REASONING.value in caps:
        return True
    return f"{ProviderCapability.REASONING.value}:{model}" in caps
