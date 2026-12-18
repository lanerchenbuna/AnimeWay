"""Deterministic local heuristic intent router for zero-key discovery."""
from __future__ import annotations

import re
from typing import Any

VALID_INTENTS = {"SEARCH", "RECOMMEND", "GUIDE", "CHAT"}


def heuristic_intent(query: str) -> dict[str, Any]:
    q = query.strip()
    if re.search(r"推荐|适合|想看|治愈|机甲|类型|风格", q):
        intent = "RECOMMEND"
    elif re.search(r"指南|攻略|值得去|怎么逛|行程|路线", q):
        intent = "GUIDE"
    elif re.search(r"圣地|巡礼|取景|在哪|哪里|地点|位置|京都|东京|東京|咖啡|cafe|喫茶", q, re.IGNORECASE):
        intent = "SEARCH"
    elif re.search(r"你好|您好|你是谁|闲聊|聊聊天|谢谢|再见|帮助", q):
        intent = "CHAT"
    else:
        intent = "SEARCH"
    return {
        "intent": intent,
        "keywords": q,
        "anime_name": None,
        "reasoning": "Deterministic local intent classification.",
    }
