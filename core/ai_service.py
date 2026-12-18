"""One quota and failure policy for all application-owned model calls.

The existing trip_ai ledger is retained so upgrades cannot reset today's quota.
Succeeded means a provider response passed the supplied response parser, not that
the user's travel task or a subsequent business validation has succeeded.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import os
import sqlite3
from typing import Any, Callable, Iterator, Protocol, TypeVar

from core.qwen import QwenAPIError, chat
from core.service_errors import ErrorCode, ServiceError, service_error

MAX_CONTEXT_BYTES = 24_000
MAX_OUTPUT_TOKENS = 1200
T = TypeVar("T")
_BYOK_ACTIVE: ContextVar[bool] = ContextVar("animeway_byok_active", default=False)


@contextmanager
def use_byok_key(enabled: bool) -> Iterator[None]:
    marker = _BYOK_ACTIVE.set(bool(enabled))
    try:
        yield
    finally:
        _BYOK_ACTIVE.reset(marker)


def is_byok_active() -> bool:
    return _BYOK_ACTIVE.get()


class AIStore(Protocol):
    def reserve_ai_call(self, token: str, trip_id: str, *, daily_limit: int,
                        owner_limit: int, budget_units: int, reserve_units: int) -> str: ...

    def finish_ai_call(self, token: str, call_id: str, success: bool) -> None: ...


@dataclass(frozen=True)
class AIPolicy:
    daily_limit: int
    owner_limit: int
    budget_units: int
    reserve_units: int

    @classmethod
    def from_environment(cls) -> AIPolicy:
        def number(name: str, default: int) -> int:
            try:
                return max(0, int(os.getenv(name, str(default))))
            except ValueError:
                return 0
        return cls(number("ANIMEWAY_TRIP_AI_DAILY_CALLS", 20),
                   number("ANIMEWAY_TRIP_AI_BROWSER_CALLS", 3),
                   number("ANIMEWAY_TRIP_AI_DAILY_MICROCNY", 0),
                   number("ANIMEWAY_TRIP_AI_CALL_MICROCNY", 0))

    def as_dict(self) -> dict[str, int]:
        return {"daily_limit": self.daily_limit, "owner_limit": self.owner_limit,
                "budget_units": self.budget_units, "reserve_units": self.reserve_units}

    def enabled(self, api_key: str, *, byok: bool | None = None) -> bool:
        use_byok = _BYOK_ACTIVE.get() if byok is None else byok
        if use_byok:
            return bool(api_key.strip())
        money_ok = (self.budget_units == self.reserve_units == 0) or (
            self.budget_units > 0 and self.reserve_units > 0)
        return bool(api_key.strip()) and self.daily_limit > 0 and self.owner_limit > 0 and money_ok


def request(store: AIStore | None, token: str | None, api_key: str,
            messages: list[dict[str, Any]], *, trip_id: str = "",
            temperature: float = 0.2, max_tokens: int = MAX_OUTPUT_TOKENS,
            response_format: dict | None = None,
            parse: Callable[[Any], T], client: Callable[..., Any] | None = None,
            client_options: dict | None = None,
            byok: bool | None = None) -> T:
    effective_byok = _BYOK_ACTIVE.get() if byok is None else byok
    policy = AIPolicy.from_environment()
    if not policy.enabled(api_key, byok=effective_byok):
        raise ServiceError(ErrorCode.SERVICE_DISABLED, "AI 未配置 Key 或调用预算；可继续本地搜索与人工编辑")
    if store is None or not token:
        raise ServiceError(ErrorCode.IDENTITY_REQUIRED, "私人身份尚未就绪，请刷新后重试；本地搜索仍可使用")
    if (not messages or type(max_tokens) is not int or not 1 <= max_tokens <= MAX_OUTPUT_TOKENS
            or len(json.dumps([messages, client_options or {}], ensure_ascii=False).encode()) > MAX_CONTEXT_BYTES):
        raise ServiceError(ErrorCode.INVALID_INPUT, "AI 输入或输出预算无效，请缩小请求范围")
    try:
        reserve_kwargs: dict[str, Any] = dict(policy.as_dict())
        if effective_byok:
            reserve_kwargs["byok"] = True
        call_id = store.reserve_ai_call(token, trip_id, **reserve_kwargs)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise service_error(exc) from exc
    success = False
    pending_error: ServiceError | None = None
    try:
        content = (client or chat)(api_key, messages, temperature=temperature,
                                  max_tokens=max_tokens, response_format=response_format,
                                  timeout=(5, 20), **(client_options or {}))
        parsed = parse(content)
        success = True
        return parsed
    except QwenAPIError as exc:
        pending_error = ServiceError(exc.code, str(exc), retryable=exc.retryable)
        raise pending_error from exc
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        pending_error = ServiceError(ErrorCode.PROVIDER_RESPONSE_INVALID,
                                     "AI 返回格式无效；原行程保留，可继续人工编辑")
        raise pending_error from exc
    finally:
        # No implicit retries or refunds, including timeout and invalid responses.
        # Guard DB cleanup when an upstream error is already in flight so the primary
        # provider/validation error is never masked.
        try:
            store.finish_ai_call(token, call_id, success)
        except (ValueError, OSError, sqlite3.Error) as exc:
            if pending_error is None:
                raise service_error(exc) from exc
