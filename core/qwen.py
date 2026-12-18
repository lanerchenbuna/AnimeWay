"""Small, shared DashScope OpenAI-compatible Qwen client."""
from __future__ import annotations

import os
import json
from urllib.parse import urlsplit

import requests

from core.service_errors import ErrorCode


DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
MODEL = os.getenv("ANIMEWAY_QWEN_MODEL", "qwen-turbo").strip() or "qwen-turbo"


class QwenAPIError(RuntimeError):
    def __init__(self, message: str, *, code: ErrorCode = ErrorCode.PROVIDER_UNAVAILABLE,
                 retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def endpoint() -> str:
    base = os.getenv("DASHSCOPE_COMPATIBLE_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.hostname:
        raise QwenAPIError("DashScope Base URL 必须是 HTTPS 地址", code=ErrorCode.SERVICE_DISABLED)
    if base.endswith("/chat/completions"):
        return base
    if not base.endswith("/compatible-mode/v1"):
        base += "/compatible-mode/v1"
    return base + "/chat/completions"


def complete(api_key: str, messages: list[dict], *, temperature: float = 0.2,
             max_tokens: int = 1200, response_format: dict | None = None,
             timeout: tuple[int, int] = (5, 25), tools: list[dict] | None = None) -> dict:
    """Return a validated assistant message, including native tool calls."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise QwenAPIError("尚未配置 DashScope API Key", code=ErrorCode.SERVICE_DISABLED)
    body = {"model": MODEL, "messages": messages, "temperature": temperature,
            "max_tokens": max_tokens, "stream": False}
    if response_format:
        body["response_format"] = response_format
    if tools:
        body.update(tools=tools, tool_choice="auto", parallel_tool_calls=False)
    try:
        response = requests.post(endpoint(), headers={"Authorization": f"Bearer {api_key.strip()}",
                                    "Content-Type": "application/json"},
                                 json=body, timeout=timeout, allow_redirects=False)
    except requests.Timeout as exc:
        raise QwenAPIError("DashScope 请求超时，请稍后重试", code=ErrorCode.PROVIDER_TIMEOUT,
                           retryable=True) from exc
    except requests.RequestException as exc:
        raise QwenAPIError("DashScope 连接失败；检查网络和 Base URL", retryable=True) from exc
    if len(response.content) > 256_000:
        raise QwenAPIError("DashScope 响应超出允许大小", code=ErrorCode.PROVIDER_RESPONSE_INVALID)
    if not response.ok:
        code = ErrorCode.PROVIDER_RATE_LIMITED if response.status_code == 429 else ErrorCode.PROVIDER_UNAVAILABLE
        raise QwenAPIError(f"DashScope 请求失败：HTTP {response.status_code}", code=code,
                           retryable=response.status_code == 429 or response.status_code >= 500)
    try:
        payload = response.json()
        choice = payload["choices"][0]
        message = choice["message"]
        content = message.get("content") or ""
        calls = message.get("tool_calls") or []
        if choice.get("finish_reason") == "length" or not isinstance(content, str) or not isinstance(calls, list) or len(calls) > 8:
            raise ValueError("invalid completion")
        clean_calls, seen = [], set()
        for call in calls:
            call_id, function = call["id"], call["function"]
            name, arguments = function["name"], function["arguments"]
            if (not isinstance(call_id, str) or not 1 <= len(call_id) <= 200 or call_id in seen
                    or call.get("type") != "function" or not isinstance(name, str)
                    or not 1 <= len(name) <= 100 or not isinstance(arguments, str)
                    or len(arguments.encode()) > 12_000 or not isinstance(json.loads(arguments), dict)):
                raise ValueError("invalid tool call")
            seen.add(call_id)
            clean_calls.append({"id": call_id, "type": "function",
                                "function": {"name": name, "arguments": arguments}})
        if not content.strip() and not clean_calls:
            raise ValueError("empty completion")
        assistant: dict = {"role": "assistant", "content": content.strip()}
        if clean_calls:
            assistant["tool_calls"] = clean_calls
        usage = payload.get("usage") or {}
        usage = {k: v for k, v in usage.items() if k in {"prompt_tokens", "completion_tokens", "total_tokens"}
                 and type(v) is int and v >= 0}
        return {"message": assistant, "usage": usage}
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise QwenAPIError("DashScope 返回格式无效", code=ErrorCode.PROVIDER_RESPONSE_INVALID) from exc


def chat(api_key: str, messages: list[dict], *, temperature: float = 0.2,
         max_tokens: int = 1200, response_format: dict | None = None,
         timeout: tuple[int, int] = (5, 25)) -> str:
    result = complete(api_key, messages, temperature=temperature, max_tokens=max_tokens,
                      response_format=response_format, timeout=timeout)
    if result["message"].get("tool_calls") or not result["message"]["content"]:
        raise QwenAPIError("Qwen 没有返回文本", code=ErrorCode.PROVIDER_RESPONSE_INVALID)
    return result["message"]["content"]
