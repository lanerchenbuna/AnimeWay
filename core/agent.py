import json
import os
from typing import List, Dict, Any
from core.guide import GuideService
from core.intent import heuristic_intent
from core.planner import AgentPlanner
from core.prompts import SYSTEM_PERSONA
from core.ai_service import request as ai_request
from core.dialogue import run_dialogue
from core.agent_tools import ToolRegistry
from core.retrieval import HybridRetriever
from core.search import SearchService

class AnimeRagAgent:
    def __init__(self, kb_data: List[Dict] | None = None, retriever=None):
        if retriever is not None:
            self.retriever = retriever
            self.knowledge_base = (
                kb_data
                if kb_data is not None
                else getattr(retriever, "knowledge_base", [])
            )
        elif kb_data is not None:
            self.knowledge_base = kb_data
            self.retriever = HybridRetriever(self.knowledge_base)
        else:
            snapshot_root = os.getenv("ANIMEWAY_SNAPSHOT_DIR")
            explicit_index = os.getenv("ANIMEWAY_INDEX_DB")
            if not snapshot_root and not explicit_index and os.path.exists("knowledge_base/releases/current.json"):
                snapshot_root = "knowledge_base/releases"
            if snapshot_root:
                from core.public_snapshot import resolve_snapshot
                self.public_snapshot = resolve_snapshot(snapshot_root)
                runtime_index = self.public_snapshot["db_path"]
            else:
                runtime_index = explicit_index or "knowledge_base/animeway.sqlite3"
            if os.path.exists(runtime_index):
                from core.sqlite_retrieval import SQLiteRetriever

                self.retriever = SQLiteRetriever(runtime_index)
                self.knowledge_base = self.retriever.knowledge_base
                print(
                    f"✅ [Runtime] Loaded SQLite index: {self.retriever.anime_count} anime, "
                    f"{self.retriever.spot_count} spots."
                )
            else:
                self.knowledge_base = self._load_kb()
                self.retriever = HybridRetriever(self.knowledge_base)

        list_knowledge = self.knowledge_base if isinstance(self.knowledge_base, list) else None
        self.search_service = SearchService(list_knowledge, self.retriever)
        self.tools = ToolRegistry()
        
    def _load_kb(self) -> List[Dict]:
        """
        Loads the pre-built knowledge index.
        Falls back to the builder so local development still works before the
        first explicit `python -m data_factory.build_kb` run.
        """
        index_path = "knowledge_base/index.json"

        if os.path.exists(index_path):
            with open(index_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if isinstance(payload, dict):
                items = payload.get("items", [])
                stats = payload.get("stats", {})
                print(
                    f"✅ [Runtime] Loaded index: {len(items)} anime, "
                    f"{stats.get('spot_count', 'unknown')} spots."
                )
                return items
            if isinstance(payload, list):
                print(f"✅ [Runtime] Loaded legacy index: {len(payload)} anime.")
                return payload

        from data_factory.build_kb import build_knowledge_base

        payload = build_knowledge_base(write=False)
        items = payload.get("items", [])
        stats = payload.get("stats", {})
        print(
            f"⚡ [Runtime] Built transient index: {len(items)} anime, "
            f"{stats.get('spot_count', 0)} spots."
        )
        return items

    @staticmethod
    def sanitize_api_key(api_key: str | None) -> str:
        if not api_key:
            return ""
        api_key = str(api_key).strip()
        try:
            api_key.encode("ascii")
            return api_key
        except UnicodeEncodeError:
            import re

            return re.sub(r"[^\x00-\x7F]+", "", api_key)

    def _call_llm(self, prompt: str, history: List = None, api_key: str = "", *, store=None, token=None) -> str:
        """Helper to call DashScope safely"""
        safe_key = self.sanitize_api_key(api_key)
        if not safe_key:
            return ""
        messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM_PERSONA}]
        if history:
            safe_history = [
                {"role": str(msg.get("role", "user")), "content": str(msg.get("content", ""))}
                for msg in history[-6:]
                if msg.get("role") in {"user", "assistant"} and msg.get("content")
            ]
            messages.extend(safe_history)
        messages.append({"role": "user", "content": prompt})
        return ai_request(store, token, safe_key, messages, parse=lambda content: content)

    def run(self, user_query: str, api_key: str = "", history: List[Dict] = None,
            *, store=None, token=None, catalog=None, session_id=None, request_id=None) -> Dict[str, Any]:
        """
        Unified Agent entrypoint for UI, CLI, and tests.
        """
        safe_key = self.sanitize_api_key(api_key)
        def answer():
            # Explicit discovery stays local even when a key is configured.
            # Semantic multi-step tool selection is a later runtime capability.
            intent_data = heuristic_intent(user_query)
            def call(prompt, history=None, api_key=""):
                return self._call_llm(prompt, history, api_key, store=store, token=token)
            planner = AgentPlanner(self.search_service, GuideService(call))
            return planner.run(user_query, intent_data, history=history, api_key=safe_key)
        def local_answer():
            return run_dialogue(user_query, api_key="", answer=answer,
                                store=store, token=token, catalog=catalog)
        if session_id is not None:
            from core.agent_runtime import AgentRuntime
            from core.service_errors import ErrorCode, ServiceError, service_error
            import sqlite3
            try:
                if store is None or not token or catalog is None or not request_id:
                    raise ServiceError(ErrorCode.INVALID_INPUT, "连续对话需要身份、会话与请求编号")
                return AgentRuntime(store, catalog, search=self.search_service).run(
                    token, user_query, session_id=session_id, request_id=request_id,
                    api_key=safe_key, local_answer=local_answer)
            except (ValueError, OSError, sqlite3.Error) as exc:
                error = service_error(exc)
                return {"mode": "agent", "response": str(error), "error": error.payload()}
        return run_dialogue(user_query, api_key=safe_key, answer=answer,
                            store=store, token=token, catalog=catalog)

    def generate_response(self, user_query: str, api_key: str, history: List[Dict] = None,
                          **context) -> Dict[str, Any]:
        """
        Backward-compatible wrapper. Prefer `run()`.
        """
        return self.run(user_query, api_key=api_key, history=history, **context)

if __name__ == "__main__":
    # Test
    agent = AnimeRagAgent()
    # You would need to set env var for API key to run this test
    print("Agent Initialized.")
