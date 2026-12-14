"""OpenAI-compatible primary AI client (`BANSOS_API_KEY`) with fail-fast config and bounded retry."""

from __future__ import annotations

import json
import logging
import math
import os
import random
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from backend.config import _INITIAL_BANSOS_CONFIG, Config, _clean_secret

try:
    from openai import (
        APIConnectionError,
        APIStatusError,
        APITimeoutError,
        AuthenticationError,
        OpenAI,
        PermissionDeniedError,
        RateLimitError,
    )

    _OPENAI_SDK_AVAILABLE = True
except ImportError:  # pragma: no cover - fallback when openai is absent
    _OPENAI_SDK_AVAILABLE = False
    OpenAI = None  # type: ignore[assignment,misc]

    class AuthenticationError(Exception):  # type: ignore[no-redef]
        status_code: int | None = 401

    class APITimeoutError(Exception):  # type: ignore[no-redef]
        pass

    class APIConnectionError(Exception):  # type: ignore[no-redef]
        pass

    class APIStatusError(Exception):  # type: ignore[no-redef]
        status_code: int | None = None

    class PermissionDeniedError(APIStatusError):  # type: ignore[no-redef]
        status_code: int | None = 403

    class RateLimitError(APIStatusError):  # type: ignore[no-redef]
        status_code: int | None = 429


logger = logging.getLogger(__name__)

DEFAULT_BANSOS_BASE_URL = "https://bansos.gratis/v1"
REQUEST_TIMEOUT = 10
MAX_RETRIES = 1
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
BASE_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 5.0
MAX_MESSAGE_LENGTH = 4000


class BansosConfigurationError(ValueError):
    """Raised when required BANSOS configuration or SDK support is missing."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "MISSING_API_KEY",
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        if error_code is not None:
            self.error_code = error_code
        elif reason == "MISSING_API_KEY":
            self.error_code = "AI_MISSING_API_KEY"
        else:
            self.error_code = "AI_CONFIGURATION_ERROR"


class BansosClientError(RuntimeError):
    """Base runtime error for BANSOS execution failures after retries or invalid payloads."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "AI_SERVICE_UNAVAILABLE",
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.http_status = http_status


class BansosInputError(BansosClientError):
    """Raised when input message is empty, non-string, or exceeds 4000 characters."""

    def __init__(
        self,
        message: str = "Input message must be a non-empty string of at most 4000 characters.",
    ) -> None:
        super().__init__(message, error_code="AI_INVALID_INPUT", http_status=400)


class BansosEmptyResponseError(BansosClientError):
    """Raised when the API returns no choices or empty/whitespace-only content."""

    def __init__(self, message: str = "BANSOS API returned empty content.") -> None:
        super().__init__(message, error_code="AI_EMPTY_RESPONSE", http_status=502)


@dataclass(frozen=True)
class BansosConfig:
    api_key: str
    base_url: str
    model: str
    timeout: float
    max_retries: int


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _log(
    event: str,
    model: str,
    duration_ms: int,
    *,
    started_at: str | None = None,
    ended_at: str | None = None,
    timeout_s: float = 0.0,
    retry_count: int = 0,
    max_retries: int = 0,
    status: int | None = None,
    error_class: str = "-",
    final_status: str = "-",
    attempt: int = 1,
    reason: str = "-",
) -> None:
    # Never log request text, response text, credentials, or raw SDK exception strings.
    now_iso = ended_at or _timestamp()
    start_iso = started_at or now_iso
    logger.info(
        "[BANSOS AI] provider=bansos started_at=%s ended_at=%s duration_ms=%d timeout_s=%.2f "
        "retry_count=%d max_retries=%d http_status=%s error_class=%s final_status=%s "
        "event=%s model=%s attempt=%d reason=%s",
        start_iso,
        now_iso,
        duration_ms,
        timeout_s,
        retry_count,
        max_retries,
        status if status is not None else "-",
        error_class or "-",
        final_status or "-",
        event,
        model or "-",
        attempt,
        reason,
    )


def _read_effective_env_value(key: str) -> object:
    current_cfg_val = getattr(Config, key, None)
    initial_cfg_val = _INITIAL_BANSOS_CONFIG.get(key)
    if current_cfg_val != initial_cfg_val:
        return current_cfg_val
    return os.environ.get(key, "")


def _parse_timeout(raw: object) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return max(1.0, val) if math.isfinite(val) else float(REQUEST_TIMEOUT)
    text = _clean_secret(raw)
    if not text:
        return float(REQUEST_TIMEOUT)
    try:
        val = float(text)
    except ValueError:
        return float(REQUEST_TIMEOUT)
    if not math.isfinite(val):
        return float(REQUEST_TIMEOUT)
    return max(1.0, val)


def _parse_max_retries(raw: object) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return max(0, raw)
    if isinstance(raw, float):
        return max(0, int(raw)) if math.isfinite(raw) else MAX_RETRIES
    text = _clean_secret(raw)
    if not text:
        return MAX_RETRIES
    try:
        return max(0, int(text))
    except ValueError:
        try:
            val = float(text)
        except ValueError:
            return MAX_RETRIES
        if not math.isfinite(val):
            return MAX_RETRIES
        return max(0, int(val))


def load_bansos_config(
    *,
    env: Mapping[str, object] | None = None,
    dotenv_path: Path | None = None,
) -> BansosConfig:
    """Load and fail-fast validate BANSOS configuration from dotenv_path, env, or environment."""
    if dotenv_path is not None:
        source: Mapping[str, object] = dotenv_values(dotenv_path)
        raw_api_key = source.get("BANSOS_API_KEY", "")
        raw_base_url = source.get("BANSOS_BASE_URL", "")
        raw_model = source.get("BANSOS_MODEL", "")
        raw_timeout = source.get("BANSOS_TIMEOUT", "")
        raw_max_retries = source.get("BANSOS_MAX_RETRIES", "")
    elif env is not None:
        raw_api_key = env.get("BANSOS_API_KEY", "")
        raw_base_url = env.get("BANSOS_BASE_URL", "")
        raw_model = env.get("BANSOS_MODEL", "")
        raw_timeout = env.get("BANSOS_TIMEOUT", "")
        raw_max_retries = env.get("BANSOS_MAX_RETRIES", "")
    else:
        raw_api_key = _read_effective_env_value("BANSOS_API_KEY")
        raw_base_url = _read_effective_env_value("BANSOS_BASE_URL")
        raw_model = _read_effective_env_value("BANSOS_MODEL")
        raw_timeout = _read_effective_env_value("BANSOS_TIMEOUT")
        raw_max_retries = _read_effective_env_value("BANSOS_MAX_RETRIES")

    api_key = _clean_secret(raw_api_key)
    base_url = (_clean_secret(raw_base_url) or DEFAULT_BANSOS_BASE_URL).rstrip("/")
    model = _clean_secret(raw_model)

    if not api_key:
        raise BansosConfigurationError(
            "BANSOS_API_KEY is required in .env or environment.",
            reason="MISSING_API_KEY",
        )
    if not model:
        raise BansosConfigurationError(
            "BANSOS_MODEL is required in .env or environment.",
            reason="MISSING_MODEL",
        )

    return BansosConfig(
        api_key=api_key,
        base_url=base_url,
        model=model,
        timeout=_parse_timeout(raw_timeout),
        max_retries=_parse_max_retries(raw_max_retries),
    )


def _sdk_diagnostics() -> tuple[bool, str]:
    try:
        sdk_version = package_version("openai")
        sdk_ready = _OPENAI_SDK_AVAILABLE and OpenAI is not None
    except PackageNotFoundError:
        sdk_version = ""
        sdk_ready = False
    return sdk_ready, sdk_version


def validate_bansos_configuration(*, strict: bool = False) -> dict[str, Any]:
    """Check BANSOS configuration and OpenAI SDK readiness without exposing secrets."""
    sdk_ready, sdk_version = _sdk_diagnostics()
    if strict:
        if not sdk_ready:
            raise BansosConfigurationError(
                "OpenAI SDK is required for BANSOS AI client.",
                reason="SDK_UNAVAILABLE",
            )
        cfg = load_bansos_config()
        return {
            "configured": True,
            "api_key_status": "FOUND",
            "base_url": cfg.base_url,
            "model": cfg.model,
            "sdk_status": "READY",
            "sdk_version": sdk_version,
            "errors": (),
        }

    api_key = _clean_secret(_read_effective_env_value("BANSOS_API_KEY"))
    base_url = (_clean_secret(_read_effective_env_value("BANSOS_BASE_URL")) or DEFAULT_BANSOS_BASE_URL).rstrip("/")
    model = _clean_secret(_read_effective_env_value("BANSOS_MODEL"))

    errors: list[str] = []
    if not api_key:
        errors.append("MISSING_API_KEY")
    if not model:
        errors.append("MISSING_MODEL")
    if not sdk_ready:
        errors.append("SDK_UNAVAILABLE")

    return {
        "configured": not errors,
        "api_key_status": "FOUND" if api_key else "MISSING",
        "base_url": base_url,
        "model": model,
        "sdk_status": "READY" if sdk_ready else "ERROR",
        "sdk_version": sdk_version,
        "errors": tuple(errors),
    }


def get_bansos_runtime_status() -> dict[str, Any]:
    """Return safe non-secret diagnostics for /api/health, /api/chatbot/config, and bootstrap."""
    validation = validate_bansos_configuration(strict=False)
    return {
        "configured": bool(validation["configured"]),
        "provider": "bansos",
        "api_key_status": validation["api_key_status"],
        "base_url": validation["base_url"],
        "model": validation["model"],
        "sdk_status": validation["sdk_status"],
        "sdk_version": validation["sdk_version"],
        "timeout": _parse_timeout(_read_effective_env_value("BANSOS_TIMEOUT")),
        "max_retries": _parse_max_retries(_read_effective_env_value("BANSOS_MAX_RETRIES")),
        "errors": validation["errors"],
    }


def build_bansos_client(cfg: BansosConfig | None = None) -> Any:
    """Build an OpenAI-compatible client configured with max_retries=0 for explicit retry control."""
    resolved = cfg or load_bansos_config()
    if OpenAI is None:
        raise BansosConfigurationError(
            "OpenAI SDK is required for BANSOS AI client.",
            reason="SDK_UNAVAILABLE",
        )
    return OpenAI(
        api_key=resolved.api_key,
        base_url=resolved.base_url,
        timeout=resolved.timeout,
        max_retries=0,
    )


def _compute_backoff(attempt: int, retry_after: float | None = None) -> float:
    """Compute bounded exponential backoff with jitter."""
    base = min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** max(0, attempt)))
    jitter = random.uniform(0.0, base * 0.5)
    if retry_after is not None and retry_after > 0:
        return min(MAX_BACKOFF_SECONDS, max(base, float(retry_after))) + jitter
    return base + jitter


def _extract_status_code(exc: BaseException) -> int | None:
    """Extract HTTP status code from OpenAI SDK or HTTP exception objects."""
    raw = getattr(exc, "status_code", None)
    if raw is None:
        response = getattr(exc, "response", None)
        raw = getattr(response, "status_code", None)
    if raw is not None:
        try:
            code = int(raw)
            if 100 <= code <= 599:
                return code
        except (TypeError, ValueError):
            pass
    if isinstance(exc, RateLimitError):
        return 429
    return None


def _classify_bansos_error(exc: BaseException) -> tuple[str, int | None, bool]:
    """Classify BANSOS error into (error_class, http_status, retryable)."""
    if isinstance(exc, (BansosEmptyResponseError, json.JSONDecodeError)):
        return ("empty_or_invalid_response", getattr(exc, "http_status", None) or 502, False)

    status_code = _extract_status_code(exc)
    if isinstance(exc, AuthenticationError) or status_code == 401:
        return ("auth_error", 401, False)
    if isinstance(exc, PermissionDeniedError) or status_code == 403:
        return ("permission_denied", 403, False)
    if status_code == 400:
        return ("invalid_request", 400, False)
    if status_code == 404:
        return ("model_unavailable", 404, False)
    if status_code == 422:
        return ("unprocessable_entity", 422, False)
    if isinstance(exc, RateLimitError) or status_code == 429:
        return ("rate_limit", 429, True)
    if status_code in (500, 502, 503, 504):
        return ("server_error", status_code, True)
    if isinstance(exc, APITimeoutError):
        return ("timeout", status_code, True)
    if isinstance(exc, APIConnectionError):
        return ("connection_error", status_code, True)
    if isinstance(exc, APIStatusError) or status_code is not None:
        return (f"http_{status_code}" if status_code is not None else type(exc).__name__, status_code, False)
    return (type(exc).__name__, status_code, False)


def _extract_retry_after(exc: BaseException) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _build_messages(
    message: str,
    *,
    conversation_history: list[dict[str, Any]] | None = None,
    system_instruction: str | None = None,
) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    sys_text = str(system_instruction or "").strip()
    if sys_text:
        messages.append({"role": "system", "content": sys_text})

    for turn in conversation_history or []:
        if not isinstance(turn, dict):
            continue
        raw_role = str(turn.get("role") or turn.get("sender") or "").strip().lower()
        content = str(turn.get("content") or turn.get("text") or turn.get("message") or "").strip()
        if not content:
            continue
        if raw_role in ("model", "ai", "assistant"):
            mapped_role = "assistant"
        elif raw_role in ("user", "human"):
            mapped_role = "user"
        else:
            continue
        messages.append({"role": mapped_role, "content": content})

    messages.append({"role": "user", "content": message.strip()})
    return messages


def _attach_retry_count(exc: BaseException, retry_count: int) -> BaseException:
    try:
        setattr(exc, "retry_count", max(0, int(retry_count)))
    except Exception:
        pass
    return exc


def generate_bansos_response(
    message: str,
    *,
    conversation_history: list[dict[str, Any]] | None = None,
    system_instruction: str | None = None,
    max_tokens: int = 1400,
    temperature: float = 0.35,
    timeout: float | None = None,
    max_retries: int | None = None,
    total_budget: float | None = None,
) -> dict[str, Any]:
    """Call BANSOS OpenAI-compatible chat completions with fail-fast config and bounded retries."""
    cfg = load_bansos_config()

    if not isinstance(message, str) or not message.strip() or len(message) > MAX_MESSAGE_LENGTH:
        raise _attach_retry_count(BansosInputError(), 0)

    messages = _build_messages(
        message,
        conversation_history=conversation_history,
        system_instruction=system_instruction,
    )
    effective_timeout = max(1.0, float(timeout)) if timeout is not None else cfg.timeout
    effective_max_retries = max(0, int(max_retries)) if max_retries is not None else cfg.max_retries

    started = time.monotonic()
    started_at = _timestamp()
    deadline = (started + max(1.0, float(total_budget))) if total_budget is not None else None
    client_cfg = cfg
    if deadline is not None:
        initial_timeout = min(effective_timeout, max(1.0, deadline - started))
        client_cfg = replace(cfg, timeout=initial_timeout)

    client = build_bansos_client(client_cfg)
    response: Any = None
    final_attempt = 0
    last_exc: BaseException | None = None
    last_error_class = "-"
    last_http_status: int | None = None

    for attempt in range(effective_max_retries + 1):
        final_attempt = attempt
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if attempt > 0 and remaining <= 1.2:
                _log(
                    "failed",
                    cfg.model,
                    round((time.monotonic() - started) * 1000),
                    started_at=started_at,
                    timeout_s=effective_timeout,
                    retry_count=attempt,
                    max_retries=effective_max_retries,
                    status=last_http_status,
                    error_class=last_error_class or "timeout",
                    final_status="budget_exhausted",
                    attempt=attempt + 1,
                    reason="budget_exhausted",
                )
                if last_exc is not None:
                    raise _attach_retry_count(last_exc, attempt)
                raise _attach_retry_count(
                    BansosClientError(
                        "BANSOS timeout budget exhausted.",
                        error_code="AI_SERVICE_UNAVAILABLE",
                        http_status=504,
                    ),
                    attempt,
                )
            attempt_timeout = min(effective_timeout, max(1.0, remaining))
        else:
            attempt_timeout = effective_timeout

        try:
            response = client.chat.completions.create(
                model=cfg.model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=attempt_timeout,
            )
            break
        except Exception as exc:
            last_exc = exc
            error_class, status_code, retryable = _classify_bansos_error(exc)
            last_error_class = error_class
            last_http_status = status_code

            if error_class == "auth_error":
                _log(
                    "auth_failed",
                    cfg.model,
                    round((time.monotonic() - started) * 1000),
                    started_at=started_at,
                    timeout_s=attempt_timeout,
                    retry_count=attempt,
                    max_retries=effective_max_retries,
                    status=status_code or 401,
                    error_class=error_class,
                    final_status="failed",
                    attempt=attempt + 1,
                    reason="authentication_error",
                )
                _attach_retry_count(exc, attempt)
                raise

            if retryable and attempt < effective_max_retries:
                delay = _compute_backoff(
                    attempt,
                    retry_after=_extract_retry_after(exc) if status_code is not None else None,
                )
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 1.2:
                        _log(
                            "failed",
                            cfg.model,
                            round((time.monotonic() - started) * 1000),
                            started_at=started_at,
                            timeout_s=attempt_timeout,
                            retry_count=attempt,
                            max_retries=effective_max_retries,
                            status=status_code,
                            error_class=error_class,
                            final_status="budget_exhausted",
                            attempt=attempt + 1,
                            reason="budget_exhausted",
                        )
                        _attach_retry_count(exc, attempt)
                        raise
                    delay = min(delay, max(0.0, remaining - 1.0))
                    if delay <= 0.0:
                        _log(
                            "failed",
                            cfg.model,
                            round((time.monotonic() - started) * 1000),
                            started_at=started_at,
                            timeout_s=attempt_timeout,
                            retry_count=attempt,
                            max_retries=effective_max_retries,
                            status=status_code,
                            error_class=error_class,
                            final_status="budget_exhausted",
                            attempt=attempt + 1,
                            reason="budget_exhausted",
                        )
                        _attach_retry_count(exc, attempt)
                        raise
                _log(
                    "retry",
                    cfg.model,
                    round((time.monotonic() - started) * 1000),
                    started_at=started_at,
                    timeout_s=attempt_timeout,
                    retry_count=attempt + 1,
                    max_retries=effective_max_retries,
                    status=status_code,
                    error_class=error_class,
                    final_status="retrying",
                    attempt=attempt + 1,
                    reason=f"http_{status_code}" if status_code is not None else error_class,
                )
                time.sleep(delay)
                continue

            if not retryable and status_code is not None:
                event_name = "non_retryable_error"
            elif isinstance(exc, (APITimeoutError, APIConnectionError, RateLimitError, APIStatusError)) or status_code is not None:
                event_name = "failed"
            else:
                event_name = "unexpected_error"

            _log(
                event_name,
                cfg.model,
                round((time.monotonic() - started) * 1000),
                started_at=started_at,
                timeout_s=attempt_timeout,
                retry_count=attempt,
                max_retries=effective_max_retries,
                status=status_code,
                error_class=error_class,
                final_status="failed",
                attempt=attempt + 1,
                reason=f"http_{status_code}" if (retryable and status_code is not None) else error_class,
            )
            _attach_retry_count(exc, attempt)
            raise

    try:
        choices = getattr(response, "choices", None) or []
        if not choices:
            raise BansosEmptyResponseError("BANSOS API returned empty content.")
        first_choice = choices[0]
        message_obj = getattr(first_choice, "message", None)
        raw_content = getattr(message_obj, "content", None) if message_obj is not None else None
        content = str(raw_content or "").strip()
    except BansosEmptyResponseError as exc:
        _log(
            "failed",
            cfg.model,
            round((time.monotonic() - started) * 1000),
            started_at=started_at,
            timeout_s=effective_timeout,
            retry_count=final_attempt,
            max_retries=effective_max_retries,
            status=502,
            error_class="empty_or_invalid_response",
            final_status="failed",
            attempt=final_attempt + 1,
            reason="empty_or_invalid_response",
        )
        _attach_retry_count(exc, final_attempt)
        raise
    except (TypeError, IndexError, KeyError, AttributeError, ValueError) as exc:
        _log(
            "failed",
            cfg.model,
            round((time.monotonic() - started) * 1000),
            started_at=started_at,
            timeout_s=effective_timeout,
            retry_count=final_attempt,
            max_retries=effective_max_retries,
            status=502,
            error_class="empty_or_invalid_response",
            final_status="failed",
            attempt=final_attempt + 1,
            reason="empty_or_invalid_response",
        )
        raise _attach_retry_count(BansosEmptyResponseError("BANSOS API returned invalid payload."), final_attempt) from exc

    if not content:
        _log(
            "failed",
            cfg.model,
            round((time.monotonic() - started) * 1000),
            started_at=started_at,
            timeout_s=effective_timeout,
            retry_count=final_attempt,
            max_retries=effective_max_retries,
            status=502,
            error_class="empty_or_invalid_response",
            final_status="failed",
            attempt=final_attempt + 1,
            reason="empty_or_invalid_response",
        )
        raise _attach_retry_count(BansosEmptyResponseError("BANSOS API returned empty content."), final_attempt)

    _log(
        "complete",
        cfg.model,
        round((time.monotonic() - started) * 1000),
        started_at=started_at,
        timeout_s=effective_timeout,
        retry_count=final_attempt,
        max_retries=effective_max_retries,
        status=200,
        error_class="-",
        final_status="success",
        attempt=final_attempt + 1,
        reason="ok",
    )
    return {
        "success": True,
        "response": content,
        "model_used": cfg.model,
        "provider": "bansos",
        "fallback_used": False,
        "retry_count": final_attempt,
        "_raw_response": response,
    }
