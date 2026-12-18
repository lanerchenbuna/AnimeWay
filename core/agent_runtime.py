"""Bounded native tool loop with durable checkpoints and reviewable writes."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import json
import os
import re
import sqlite3
from typing import Callable, Any
import uuid

from pydantic import ValidationError

from core import ai_service, qwen
from core.agent_context import MODEL_TOOLS, definitions, initial_messages, model_projection
from core.agent_contracts import ActiveEditInput, CandidateInput, EmptyInput, ToolFailure, ToolMetadata, ToolResult
from core.agent_store import AgentStore, FINAL_STATES
from core.agent_tools import ToolContext, ToolRegistry
from core.search import SearchService
from core.service_errors import ErrorCode, ServiceError, service_error
from core.trip import TOKYO, resolve_date
from core.trip_store import TripStore

SAVE_COMMANDS = {"保存", "保存行程", "保存这份行程", "保存到我的行程", "保存草案", "保存这份草案"}
ACCEPT_COMMANDS = {"确认", "确认修改", "确认应用", "应用这些修改", "采用方案", "确认方案", "采用这个方案"}
REJECT_COMMANDS = {"取消提案", "取消这些修改", "取消方案"}


@dataclass(frozen=True)
class TaskBudget:
    max_model_calls: int = 3
    max_tool_calls: int = 8
    max_input_bytes: int = 72_000

    @classmethod
    def configured(cls) -> TaskBudget:
        def value(name: str, default: int, maximum: int) -> int:
            try:
                return min(maximum, max(1, int(os.getenv(name, str(default)))))
            except ValueError:
                return default
        return cls(value("ANIMEWAY_AGENT_MODEL_STEPS", 3, 8),
                   value("ANIMEWAY_AGENT_TOOL_STEPS", 8, 32),
                   value("ANIMEWAY_AGENT_INPUT_BYTES", 72_000, 192_000))

    def as_dict(self) -> dict[str, int]:
        return {"max_model_calls": self.max_model_calls, "max_tool_calls": self.max_tool_calls,
                "max_input_bytes": self.max_input_bytes}


def parse_completion(value: Any) -> dict:
    """Validate injected providers as well as the native Qwen transport."""
    if not isinstance(value, dict) or not isinstance(value.get("message"), dict):
        raise ValueError("invalid assistant response")
    message = value["message"]
    content, calls = message.get("content") or "", message.get("tool_calls") or []
    if message.get("role") != "assistant" or not isinstance(content, str) or not isinstance(calls, list) or len(calls) > 8:
        raise ValueError("invalid assistant response")
    seen = set()
    for call in calls:
        call_id, function = call["id"], call["function"]
        if (not isinstance(call_id, str) or not 1 <= len(call_id) <= 200 or call_id in seen
                or call.get("type") != "function" or not isinstance(function["name"], str)
                or not isinstance(function["arguments"], str) or len(function["arguments"].encode()) > 12_000
                or not isinstance(json.loads(function["arguments"]), dict)):
            raise ValueError("invalid tool call")
        seen.add(call_id)
    if not content.strip() and not calls:
        raise ValueError("empty completion")
    usage = value.get("usage") or {}
    if not isinstance(usage, dict):
        raise ValueError("invalid usage")
    return {"message": {"role": "assistant", "content": content, **({"tool_calls": deepcopy(calls)} if calls else {})},
            "usage": {k: v for k, v in usage.items() if k in {"prompt_tokens", "completion_tokens", "total_tokens"}
                      and type(v) is int and v >= 0}}


class AgentRuntime:
    def __init__(self, store: TripStore, catalog: dict, *, search: SearchService | None = None,
                 persistence: AgentStore | None = None, client: Callable[..., Any] | None = None) -> None:
        self.store = store
        self.catalog = catalog
        self.search = search
        self.persistence = persistence or AgentStore(store)
        self.client = client or qwen.complete
        self.registry = ToolRegistry()

    def _context(self, token: str, actions: frozenset[str] = frozenset()) -> ToolContext:
        return ToolContext(catalog=self.catalog, store=self.store, token=token,
                           search=self.search, authorized_actions=actions)

    def _response(self, token: str, task: dict) -> dict:
        session = self.persistence.session(token, task["session_id"])
        response = deepcopy(task.get("response") or {"mode": "agent", "response": "任务等待继续"})
        response.update(session_id=session["id"], task_id=task["id"], task_status=task["status"],
                        active_trip=session["active_trip"],
                        progress={"model_calls": task["model_calls"], "tool_calls": task["tool_calls"],
                                  "input_bytes": task["input_bytes"], "usage": task["usage"], "budget": task["budget"]})
        if task["status"] == "superseded":
            response.update(response="该任务已被新指令替代，请继续当前对话",
                            error=ServiceError(ErrorCode.TASK_SUPERSEDED, "任务已被替代").payload())
        return response

    def _target_arguments(self, token: str, task: dict) -> dict:
        target = task["target"]
        if not target:
            raise ServiceError(ErrorCode.NOT_FOUND, "请先采用一个方案，或选择要继续的行程")
        record = (self.store.get_personal_draft(token, target["id"]) if target["draft"]
                  else self.store.get_personal_trip(token, target["id"]))
        if not record:
            raise ServiceError(ErrorCode.NOT_FOUND, "当前行程已删除，请选择其他行程")
        return {"trip_id": target["id"], "draft": target["draft"], "revision": record["revision"]}

    def _tool(self, token: str, task: dict, conn: sqlite3.Connection, owner: str, call: dict) -> dict:
        name = call["function"]["name"]
        arguments = json.loads(call["function"]["arguments"])
        try:
            if name not in MODEL_TOOLS:
                raise ServiceError(ErrorCode.ACTION_NOT_AUTHORIZED, "模型只能查询和提出方案，不能执行写入")
            new_pattern = r"新建|新行程|另外规划|另一个行程|(?:规划|安排).{0,4}(?:下一次|下次)|(?:下一次|下次).{0,4}(?:规划|安排)"
            new_trip = re.search(new_pattern, task["query"]) and not re.search(
                r"(?:不要|别|不想|不希望|不用|无需|不需要).{0,4}(?:" + new_pattern + ")", task["query"])
            if name == "plan_trip" and task["target"] and not new_trip:
                raise ServiceError(ErrorCode.ACTION_NOT_AUTHORIZED,
                                   "当前对话已绑定行程，请使用局部修改；整体条件可在编辑器调整，或明确要求新建行程")
            if name in {"get_trip", "evaluate_trip", "get_trip_candidates", "propose_trip_edits", "get_journey", "get_weather", "get_official_info", "get_trip_history", "propose_travelogue", "get_trip_media", "get_rediscovery"}:
                from core.agent_contracts import DayInput, PlaceInput, TravelogueSelection
                model = (ActiveEditInput if name == "propose_trip_edits" else CandidateInput if name == "get_trip_candidates"
                         else DayInput if name == "get_weather" else PlaceInput if name == "get_official_info"
                         else TravelogueSelection if name == "propose_travelogue" else EmptyInput)
                checked = model.model_validate(arguments).model_dump(exclude_none=True)
                target = self._target_arguments(token, task)
                arguments = {**checked, "trip_id": target["trip_id"], "draft": target["draft"]}
                if name in {"propose_trip_edits", "propose_travelogue"}:
                    arguments["revision"] = target["revision"]
            if name == "plan_trip" and isinstance(arguments.get("start_date"), str):
                now = datetime.fromisoformat(task["today_japan"] + "T12:00:00").replace(tzinfo=TOKYO)
                arguments["start_date"] = resolve_date(arguments["start_date"], now=now)
            result = self.registry.execute(name, arguments, self._context(token)).model_dump(mode="json")
            if result["ok"] and name in {"plan_trip", "propose_trip_edits", "propose_travelogue"}:
                kind = "create" if name == "plan_trip" else "travelogue" if name == "propose_travelogue" else "edit"
                if task.get("rediscovery_basis") and name == "plan_trip":
                    result["data"]["rediscovery_basis"] = task["rediscovery_basis"]
                proposal = self.persistence.add_proposal(conn, owner, task, kind=kind,
                              arguments=arguments, preview=result["data"], catalog=self.catalog)
                result["data"]["proposal_id"] = proposal["id"]
            # A list does not need to retain entire private histories in a receipt.
            if result["ok"] and name == "list_trips":
                result["data"] = model_projection(result["data"])
            return result
        except ValidationError:
            error = ServiceError(ErrorCode.INVALID_INPUT, "当前行程由服务端绑定，模型参数不能覆盖身份、行程或版本")
        except (ValueError, OSError, sqlite3.Error) as exc:
            error = service_error(exc)
        return ToolResult(ok=False, error=ToolFailure(**error.payload()),
                          meta=ToolMetadata(scope="tokyo_trip", catalog_version=str(self.catalog.get("version", "")))).model_dump(mode="json")

    def _complete(self, token: str, task: dict, worker: str, response: dict, status: str = "completed") -> dict:
        done = self.persistence.finish(token, task["id"], worker, response, status=status)
        return self._response(token, done)

    def run(self, token: str, query: str, *, session_id: str, request_id: str,
            api_key: str, local_answer: Callable[[], dict] | None = None) -> dict:
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ServiceError(ErrorCode.INVALID_INPUT, "请用 1—2000 字描述请求")
        existing = self.persistence.find_request(token, session_id, request_id, query)
        if existing:
            if existing["status"] != "running":
                return self._response(token, existing)
            return self._drive(token, existing, api_key, explicit_resume=False)
        command = query.strip().rstrip("。！!")
        pending = [p for p in self.persistence.proposals(token, session_id) if p["state"] == "pending"]
        if command in SAVE_COMMANDS and pending:
            raise ServiceError(ErrorCode.ACTION_NOT_AUTHORIZED, "还有未采用的提案，请先采用或取消，再保存当前行程")
        if command in ACCEPT_COMMANDS | REJECT_COMMANDS and len(pending) > 1:
            raise ServiceError(ErrorCode.INVALID_INPUT, "当前有多个提案，请在对应的方案卡片上确认或取消")
        if command in ACCEPT_COMMANDS | REJECT_COMMANDS and len(pending) == 1:
            # Approval + its conversation request commit together. A replay cannot
            # reinterpret "confirm" after the proposal has already disappeared.
            with self.store.atomic():
                result = self.approve(token, pending[0]["id"], reject=command in REJECT_COMMANDS,
                                      append_message=False)
                task = self.persistence.begin_task(token, session_id, request_id, query,
                                                    budget=TaskBudget.configured().as_dict())
                worker = uuid.uuid4().hex
                task = self.persistence.claim(token, task["id"], worker)
                response = {"mode": "agent", "response": "提案已取消" if command in REJECT_COMMANDS
                            else "已采用方案并暂存草案" if pending[0]["kind"] == "create"
                            else "已保存私人游记草稿" if pending[0]["kind"] == "travelogue" else "已应用修改"}
                if not result.get("ok", True):
                    response.update(response=result["error"]["message"], error=result["error"])
                return self._complete(token, task, worker, response)
        task = self.persistence.begin_task(token, session_id, request_id, query,
                                            budget=TaskBudget.configured().as_dict())
        if command in ACCEPT_COMMANDS | REJECT_COMMANDS and not pending:
            worker = uuid.uuid4().hex
            task = self.persistence.claim(token, task["id"], worker)
            return self._complete(token, task, worker,
                                  {"mode": "agent", "response": "没有待处理提案；原提案已处理或失效，请查看当前行程。"})
        if command in SAVE_COMMANDS:
            worker = uuid.uuid4().hex
            task = self.persistence.claim(token, task["id"], worker)
            try:
                args = self._target_arguments(token, task)
                if not args["draft"]:
                    return self._complete(token, task, worker, {"mode": "agent", "response": "这份行程已保存，可继续修改"})
                task.update(phase="action", action={"name": "save_trip", "arguments": args})
                self.persistence.checkpoint(token, task, worker)
            except ServiceError as exc:
                return self._complete(token, task, worker, {"mode": "agent", "response": str(exc), "error": exc.payload()}, "blocked")
            return self._drive(token, task, api_key, worker=worker)
        if command in {"整理这次巡礼的游记", "生成这次游记", "整理游记", "回顾这次巡礼", "查看巡礼回顾"}:
            worker = uuid.uuid4().hex
            task = self.persistence.claim(token, task["id"], worker)
            name = "get_trip_history" if command in {"回顾这次巡礼", "查看巡礼回顾"} else "propose_travelogue"
            call = {"id": "local_after_trip", "type": "function", "function": {"name": name, "arguments": "{}"}}
            task.update(local_only=True, phase="tools", pending_calls=[call], cursor=0,
                        messages=[{"role": "assistant", "content": "", "tool_calls": [call]}])
            self.persistence.checkpoint(token, task, worker)
            return self._drive(token, task, api_key, worker=worker)
        if not api_key and local_answer is not None:
            worker = uuid.uuid4().hex
            task = self.persistence.claim(token, task["id"], worker)
            return self._complete(token, task, worker, local_answer())
        return self._drive(token, task, api_key)

    def resume(self, token: str, task_id: str, *, api_key: str) -> dict:
        return self._drive(token, self.persistence.task(token, task_id), api_key, explicit_resume=True)

    def propose_next_trip(self, token: str, *, session_id: str, request_id: str, date: str,
                          location_ids: list[str]) -> dict:
        """Trusted form controller: preview explicit rediscovery choices without AI."""
        from core.after_trip import AfterTripService
        query = "规划下一次巡礼：" + json.dumps([date, location_ids], ensure_ascii=False)
        existing = self.persistence.find_request(token, session_id, request_id, query)
        if existing:
            return self._response(token, existing)
        target = self.persistence.session(token, session_id)["active_trip"]
        if not target or target["draft"]:
            raise ServiceError(ErrorCode.INVALID_INPUT, "请先选择已保存的原行程")
        service = AfterTripService(self.store, self.catalog)
        rediscovery = service.rediscovery(token, target["id"])
        choices = {r["location_id"]: r for r in rediscovery["candidates"]}
        if not isinstance(location_ids, list) or not 1 <= len(location_ids) <= 3 or any(not isinstance(i, str) or i not in choices for i in location_ids) or len(set(location_ids)) != len(location_ids):
            raise ServiceError(ErrorCode.INVALID_INPUT, "请选择 1—3 个当前未访精选候选")
        works = list(dict.fromkeys(a for i in location_ids for a in choices[i]["anime_ids"]))
        if len(works) > 3:
            raise ServiceError(ErrorCode.INVALID_INPUT, "请选择最多关联三部作品的地点")
        exclusions = sorted(set(rediscovery["visited_ids"]) & {p["id"] for p in self.catalog["locations"]})
        if len(exclusions) > 100:
            raise ServiceError(ErrorCode.INVALID_INPUT, "已访排除范围超过当前规划契约，请缩小精选范围")
        arguments = {"start_date": date, "day_count": 1, "anime_ids": works, "must_ids": location_ids,
                     "excluded_ids": exclusions, "title": "下一次东京巡礼"}
        task = self.persistence.begin_task(token, session_id, request_id, query, budget=TaskBudget.configured().as_dict())
        worker = uuid.uuid4().hex
        task = self.persistence.claim(token, task["id"], worker)
        call = {"id": "local_next_trip", "type": "function", "function": {"name": "plan_trip", "arguments": json.dumps(arguments)}}
        task.update(local_only=True, phase="tools", pending_calls=[call], cursor=0,
                    rediscovery_basis={"trip_id": target["id"], "hash": rediscovery["basis_hash"]},
                    messages=[{"role": "assistant", "content": "", "tool_calls": [call]}])
        self.persistence.checkpoint(token, task, worker)
        return self._drive(token, task, "", worker=worker)

    def _drive(self, token: str, task: dict, api_key: str, *, worker: str | None = None,
               explicit_resume: bool = False) -> dict:
        worker = worker or uuid.uuid4().hex
        task = self.persistence.claim(token, task["id"], worker)
        if task["status"] in FINAL_STATES:
            return self._response(token, task)
        try:
            if task["phase"] == "model_inflight":
                if not explicit_resume:
                    raise ServiceError(ErrorCode.PROVIDER_UNAVAILABLE, "上一轮模型响应未保存，请明确恢复任务后重新请求", retryable=True)
                task["phase"] = "model"
                self.persistence.checkpoint(token, task, worker)
            if task["phase"] == "action":
                action = task["action"]
                result = self.persistence.write_action(token, task["id"], worker, action["name"], action["arguments"],
                    lambda: self.registry.execute(action["name"], action["arguments"],
                        self._context(token, frozenset({action["name"]}))).model_dump(mode="json"))
                response = {"mode": "agent", "response": "已保存到我的行程" if result["ok"] else result["error"]["message"]}
                if not result["ok"]:
                    response["error"] = result["error"]
                return self._complete(token, task, worker, response, "completed" if result["ok"] else "blocked")
            if not task["messages"]:
                session = self.persistence.session(token, task["session_id"])
                task["messages"] = initial_messages(session, task, self.catalog, self.store, token)
                self.persistence.checkpoint(token, task, worker)
            while True:
                if task["phase"] == "tools":
                    while task["cursor"] < len(task["pending_calls"]):
                        call = task["pending_calls"][task["cursor"]]
                        task = self.persistence.execute_step(token, task["id"], worker, call,
                            lambda t, conn, owner, current_call=call: self._tool(token, t, conn, owner, current_call), model_projection)
                    if task["proposal_ids"]:
                        pending = [p for p in self.persistence.proposals(token, task["session_id"])
                                   if p["id"] in task["proposal_ids"] and p["state"] == "pending"]
                        if not pending:
                            raise ServiceError(ErrorCode.PROPOSAL_STALE, "原提案已失效，请重新描述修改目标")
                        return self._complete(token, task, worker,
                            {"mode": "agent", "response": "提案已准备，请核对下方内容后采用。",
                             "proposal_ids": [p["id"] for p in pending]}, "awaiting_review")
                    if task.get("local_only"):
                        result = json.loads(task["messages"][-1]["content"])
                        response = {"mode": "agent", "response": result["data"].get("summary", "已读取当前确认记录") if result["ok"] else result["error"]["message"]}
                        if not result["ok"]:
                            response["error"] = result["error"]
                        return self._complete(token, task, worker, response, "completed" if result["ok"] else "blocked")
                    task.update(phase="model", pending_calls=[], cursor=0)
                    self.persistence.checkpoint(token, task, worker)
                tools = definitions(self.registry)
                size = len(json.dumps([task["messages"], {"tools": tools}], ensure_ascii=False).encode())
                budget = task["budget"]
                if task["model_calls"] >= budget["max_model_calls"] or task["input_bytes"] + size > budget["max_input_bytes"]:
                    raise ServiceError(ErrorCode.BUDGET_EXCEEDED, "本任务模型次数或累计输入预算已达上限，请缩小目标后新建请求")
                if size > ai_service.MAX_CONTEXT_BYTES:
                    raise ServiceError(ErrorCode.BUDGET_EXCEEDED, "本次工具上下文过长，请缩小查询范围或新建会话")
                task.update(phase="model_inflight", model_calls=task["model_calls"] + 1,
                            input_bytes=task["input_bytes"] + size)
                self.persistence.checkpoint(token, task, worker)
                completion = ai_service.request(self.store, token, api_key, deepcopy(task["messages"]),
                    temperature=0, parse=parse_completion, client=self.client, client_options={"tools": tools})
                message = completion["message"]
                for key, value in completion["usage"].items():
                    task["usage"][key] = task["usage"].get(key, 0) + value
                task["messages"].append(message)
                calls = message.get("tool_calls", [])
                task.update(phase="tools" if calls else "model", pending_calls=calls, cursor=0)
                self.persistence.checkpoint(token, task, worker)
                if not calls:
                    return self._complete(token, task, worker, {"mode": "agent", "response": message["content"]})
        except (ValueError, OSError, sqlite3.Error) as exc:
            error = service_error(exc)
            if error.code == ErrorCode.TASK_SUPERSEDED:
                return {"mode": "agent", "response": str(error), "error": error.payload(), "task_id": task["id"]}
            if task["phase"] == "model_inflight":
                # Caught provider failure is known; abrupt process loss remains
                # inflight and needs an explicit resume after lease expiration.
                task["phase"] = "model"
                try:
                    self.persistence.checkpoint(token, task, worker)
                except (ValueError, OSError, sqlite3.Error):
                    pass
            try:
                return self._complete(
                    token,
                    task,
                    worker,
                    {"mode": "agent", "response": str(error), "error": error.payload()},
                    "blocked",
                )
            except (ValueError, OSError, sqlite3.Error):
                return {
                    "mode": "agent",
                    "response": str(error),
                    "error": error.payload(),
                    "task_id": task["id"],
                }

    def approve(self, token: str, proposal_id: str, *, choice: int = 0, reject: bool = False,
                append_message: bool = True) -> dict:
        if type(choice) is not int or choice < 0 or type(reject) is not bool:
            raise ServiceError(ErrorCode.INVALID_INPUT, "提案选择或确认动作无效")
        def action(proposal: dict, option: int) -> dict:
            if proposal["preview"].get("rediscovery_basis"):
                from core.after_trip import AfterTripService
                service = AfterTripService(self.store, self.catalog)
                basis = proposal["preview"]["rediscovery_basis"]
                if service.rediscovery(token, basis["trip_id"])["basis_hash"] != basis["hash"]:
                    error = ServiceError(ErrorCode.PROPOSAL_STALE, "确认到访或兴趣已变化，请重新选择下一次巡礼")
                    return ToolResult(ok=False, error=ToolFailure(**error.payload()), meta=ToolMetadata(scope="tokyo_trip")).model_dump(mode="json")
            if proposal["preview"].get("journey_basis") is not None:
                from core.journey import JourneyService
                record = self.store.get_personal_trip(token, proposal["arguments"]["trip_id"])
                if record and proposal["preview"]["journey_basis"] != JourneyService(self.store, self.catalog).proposal_basis(token, record):
                    error = ServiceError(ErrorCode.PROPOSAL_STALE, "现场起点或来源已变化／过期，请重新生成剩余行程修改")
                    return ToolResult(ok=False, error=ToolFailure(**error.payload()), meta=ToolMetadata(scope="tokyo_trip")).model_dump(mode="json")
            if proposal["kind"] == "create":
                options = proposal["preview"]["alternatives"]
                if type(option) is not int or not 0 <= option < len(options):
                    raise ServiceError(ErrorCode.INVALID_INPUT, "请选择当前提案中的有效方案")
                name, arguments = "create_trip_draft", {"plan": options[option]["plan"], "source": "routebook"}
            elif proposal["kind"] == "travelogue":
                if option != 0:
                    raise ServiceError(ErrorCode.INVALID_INPUT, "游记只有一个确认选项")
                name, arguments = "save_travelogue", {"preview": proposal["preview"]}
            else:
                if option != 0:
                    raise ServiceError(ErrorCode.INVALID_INPUT, "修改提案只有一个确认选项")
                name, arguments = "apply_trip_edits", proposal["arguments"]
            return self.registry.execute(name, arguments, self._context(token, frozenset({name}))).model_dump(mode="json")
        return self.persistence.resolve_proposal(token, proposal_id, catalog=self.catalog, choice=choice,
                    action=action, reject=reject, append_message=append_message)
