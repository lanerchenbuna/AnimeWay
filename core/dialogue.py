"""Single UI-independent route for local discovery and AI routebook requests."""
from __future__ import annotations

import re
import sqlite3
from typing import Callable

from core.pilgrimage_agent import generate_routebook
from core.service_errors import ErrorCode, ServiceError, service_error
from core.trip_store import TripStore

ROUTEBOOK_PATTERN = re.compile(
    r"路书|规划.{0,8}(行程|路线)|安排.{0,8}(行程|巡礼)|巡礼.{0,8}(路线|行程)|生成.{0,8}(路线|行程)|行程规划"
)


def run_dialogue(query: str, *, api_key: str, answer: Callable[[], dict],
                 store: TripStore | None = None, token: str | None = None,
                 catalog: dict | None = None) -> dict:
    try:
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ServiceError(ErrorCode.INVALID_INPUT, "请用 1—2000 字描述请求")
        if not ROUTEBOOK_PATTERN.search(query):
            return answer()
        if not api_key:
            raise ServiceError(ErrorCode.SERVICE_DISABLED,
                               "生成智能路书需要 DashScope / Qwen API Key；可继续使用表单规划")
        if store is None or not token:
            raise ServiceError(ErrorCode.IDENTITY_REQUIRED, "私人身份尚未就绪，请刷新后重试")
        if not catalog:
            raise ServiceError(ErrorCode.SERVICE_DISABLED, "地点资料尚未就绪，请稍后重试")
        preview = generate_routebook(query, store=store, token=token, catalog=catalog, qwen_key=api_key)
        return {"intent": "PLAN", "mode": "routebook", "trip_preview": preview,
                "response": "已生成巡礼路书草案。可先查看地点与交通，再进入 Trip 编辑器修改和保存。"}
    except (ValueError, OSError, sqlite3.Error) as exc:
        error = service_error(exc)
        return {"mode": "answer", "response": str(error), "error": error.payload(),
                "requires_api_key": error.code == ErrorCode.SERVICE_DISABLED and not api_key}
