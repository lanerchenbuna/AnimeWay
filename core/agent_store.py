"""Owner-scoped durable conversations, checkpoints and atomic tool receipts."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
from typing import Callable, Any
import uuid

from core.private_store import _identifier, _json
from core.agent_contracts import ToolFailure, ToolMetadata, ToolResult
from core.service_errors import ErrorCode, ServiceError
from core.trip_store import TripStore
from core.trip import TOKYO

LEASE_SECONDS = 60
MAX_BODY_BYTES = 192_000
FINAL_STATES = {"completed", "awaiting_review", "superseded"}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def catalog_fingerprint(catalog: dict) -> str:
    """Bind planning facts, excluding unrelated hydrated discovery/UI records."""
    ids = {p["id"] for p in catalog.get("locations", [])}
    value = {key: catalog.get(key) for key in ("version", "schema_version", "anime", "locations",
                                              "routes", "destinations", "sources")}
    value["scenes"] = [s for s in catalog.get("scenes", []) if s["location_id"] in ids]
    return fingerprint(value)


_AGENT_TABLES = frozenset({"agent_sessions", "agent_tasks", "agent_proposals", "agent_tool_receipts"})


class AgentStore:
    def __init__(self, store: TripStore, *, clock: Callable[[], datetime] = utc_now) -> None:
        self.store = store
        self.clock = clock
        if not getattr(store, "_agent_schema_ready", False):
            with store.atomic() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS agent_schema(version INTEGER NOT NULL)")
                row = conn.execute("SELECT version FROM agent_schema").fetchone()
                if row and row[0] != 1:
                    raise ServiceError(ErrorCode.STORAGE_UNAVAILABLE, "Agent 数据版本不兼容，原数据保留")
                if not row:
                    statements = (
                        "CREATE TABLE agent_sessions(owner TEXT NOT NULL REFERENCES identities(owner),id TEXT NOT NULL,body TEXT NOT NULL,PRIMARY KEY(owner,id))",
                        "CREATE TABLE agent_tasks(owner TEXT NOT NULL, id TEXT NOT NULL,session_id TEXT NOT NULL,request_id TEXT NOT NULL,body TEXT NOT NULL,PRIMARY KEY(owner,id),UNIQUE(owner,session_id,request_id),FOREIGN KEY(owner,session_id) REFERENCES agent_sessions(owner,id) ON DELETE CASCADE)",
                        "CREATE TABLE agent_tool_receipts(owner TEXT NOT NULL,task_id TEXT NOT NULL,call_id TEXT NOT NULL,signature TEXT NOT NULL,result TEXT NOT NULL,PRIMARY KEY(owner,task_id,call_id),FOREIGN KEY(owner,task_id) REFERENCES agent_tasks(owner,id) ON DELETE CASCADE)",
                        "CREATE TABLE agent_proposals(owner TEXT NOT NULL,id TEXT NOT NULL,session_id TEXT NOT NULL,task_id TEXT NOT NULL,body TEXT NOT NULL,PRIMARY KEY(owner,id),FOREIGN KEY(owner,task_id) REFERENCES agent_tasks(owner,id) ON DELETE CASCADE)",
                        "INSERT INTO agent_schema VALUES(1)",
                    )
                    for statement in statements:
                        conn.execute(statement)
            store._agent_schema_ready = True  # type: ignore[attr-defined]

    def _now(self) -> str:
        value = self.clock()
        if value.tzinfo is None:
            raise ValueError("Agent 时钟需要时区")
        return value.astimezone(timezone.utc).isoformat()

    def _deadline(self, seconds: int) -> str:
        return (datetime.fromisoformat(self._now()) + timedelta(seconds=seconds)).isoformat()

    @staticmethod
    def _body(value: dict) -> str:
        encoded = _json(value)
        if len(encoded.encode()) > MAX_BODY_BYTES:
            raise ServiceError(ErrorCode.BUDGET_EXCEEDED, "任务结果过大，请缩小查询范围")
        return encoded

    @staticmethod
    def _read(conn: sqlite3.Connection, table: str, owner: str, object_id: str) -> dict:
        if table not in _AGENT_TABLES:
            raise ValueError(f"Unsupported agent table: {table}")
        row = conn.execute(f"SELECT body FROM {table} WHERE owner=? AND id=?",
                           (owner, _identifier(object_id))).fetchone()
        if not row:
            raise ServiceError(ErrorCode.NOT_FOUND, "找不到此身份的会话、任务或提案")
        return json.loads(row[0])

    def _write(self, conn: sqlite3.Connection, table: str, owner: str, value: dict) -> None:
        if table not in _AGENT_TABLES:
            raise ValueError(f"Unsupported agent table: {table}")
        conn.execute(f"UPDATE {table} SET body=? WHERE owner=? AND id=?",
                     (self._body(value), owner, value["id"]))

    def new_session(self, token: str) -> dict:
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            if conn.execute("SELECT count(*) FROM agent_sessions WHERE owner=?", (owner,)).fetchone()[0] >= 20:
                raise ServiceError(ErrorCode.BUDGET_EXCEEDED, "会话数量已达上限，请继续已有会话")
            value: dict = {"id": uuid.uuid4().hex, "title": "新的巡礼对话", "messages": [],
                     "active_trip": None, "active_task": None, "updated_at": self._now()}
            conn.execute("INSERT INTO agent_sessions VALUES(?,?,?)", (owner, value["id"], self._body(value)))
            return value

    def sessions(self, token: str) -> list[dict]:
        with self.store._connection() as conn:
            owner = self.store._owner(conn, token)
            rows = [json.loads(r[0]) for r in conn.execute("SELECT body FROM agent_sessions WHERE owner=?", (owner,))]
            return sorted(rows, key=lambda r: r["updated_at"], reverse=True)

    def session(self, token: str, session_id: str) -> dict:
        with self.store._connection() as conn:
            return self._read(conn, "agent_sessions", self.store._owner(conn, token), session_id)

    def task(self, token: str, task_id: str) -> dict:
        with self.store._connection() as conn:
            return self._read(conn, "agent_tasks", self.store._owner(conn, token), task_id)

    def find_request(self, token: str, session_id: str, request_id: str, query: str) -> dict | None:
        with self.store._connection() as conn:
            owner = self.store._owner(conn, token)
            self._read(conn, "agent_sessions", owner, session_id)
            row = conn.execute("SELECT body FROM agent_tasks WHERE owner=? AND session_id=? AND request_id=?",
                               (owner, session_id, _identifier(request_id))).fetchone()
            if not row:
                return None
            value = json.loads(row[0])
            if value["query"] != query:
                raise ServiceError(ErrorCode.IDEMPOTENCY_CONFLICT, "同一请求编号不能用于不同指令")
            return value

    def _invalidate(self, conn: sqlite3.Connection, owner: str, session_id: str) -> None:
        for row in conn.execute("SELECT body FROM agent_proposals WHERE owner=? AND session_id=?", (owner, session_id)).fetchall():
            proposal = json.loads(row[0])
            if proposal["state"] == "pending":
                proposal["state"] = "invalidated"
                self._write(conn, "agent_proposals", owner, proposal)

    def _idle(self, conn: sqlite3.Connection, owner: str, session: dict) -> None:
        if session["active_task"]:
            old = self._read(conn, "agent_tasks", owner, session["active_task"])
            if old.get("lease_until", "") > self._now():
                raise ServiceError(ErrorCode.TASK_BUSY, "该会话正在处理，请稍后继续", retryable=True)

    def bind_trip(self, token: str, session_id: str, trip_id: str, *, draft: bool) -> dict:
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            session = self._read(conn, "agent_sessions", owner, session_id)
            self._idle(conn, owner, session)
            record = (self.store.get_personal_draft(token, trip_id) if draft
                      else self.store.get_personal_trip(token, trip_id))
            if not record:
                raise ServiceError(ErrorCode.NOT_FOUND, "找不到此身份的行程或草案")
            self._invalidate(conn, owner, session_id)
            if session["active_task"]:
                old = self._read(conn, "agent_tasks", owner, session["active_task"])
                if old["status"] != "completed":
                    old.update(status="superseded", lease_until="", lease_id="")
                    self._write(conn, "agent_tasks", owner, old)
            session.update(active_trip={"id": trip_id, "draft": draft}, updated_at=self._now())
            self._write(conn, "agent_sessions", owner, session)
            return session

    def begin_task(self, token: str, session_id: str, request_id: str, query: str, *, budget: dict) -> dict:
        _identifier(request_id)
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ServiceError(ErrorCode.INVALID_INPUT, "请用 1—2000 字描述请求")
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            session = self._read(conn, "agent_sessions", owner, session_id)
            prior = conn.execute("SELECT body FROM agent_tasks WHERE owner=? AND session_id=? AND request_id=?",
                                 (owner, session_id, request_id)).fetchone()
            if prior:
                value = json.loads(prior[0])
                if value["query"] != query:
                    raise ServiceError(ErrorCode.IDEMPOTENCY_CONFLICT, "同一请求编号不能用于不同指令")
                return value
            self._idle(conn, owner, session)
            if conn.execute("SELECT count(*) FROM agent_tasks WHERE owner=? AND session_id=?", (owner, session_id)).fetchone()[0] >= 300:
                raise ServiceError(ErrorCode.BUDGET_EXCEEDED, "本会话请求数量已达上限，请新建会话")
            if session["active_task"]:
                old = self._read(conn, "agent_tasks", owner, session["active_task"])
                if old["status"] != "completed":
                    old.update(status="superseded", lease_until="", lease_id="")
                    self._write(conn, "agent_tasks", owner, old)
            self._invalidate(conn, owner, session_id)
            value = {"id": uuid.uuid4().hex, "session_id": session_id, "request_id": request_id,
                     "query": query, "status": "running", "phase": "model", "messages": [],
                     "pending_calls": [], "cursor": 0, "model_calls": 0, "tool_calls": 0,
                     "input_bytes": 0, "usage": {}, "budget": budget, "response": None,
                     "target": deepcopy(session["active_trip"]), "lease_id": "", "lease_until": "",
                     "proposal_ids": [], "created_at": self._now(),
                     "today_japan": self.clock().astimezone(TOKYO).date().isoformat()}
            conn.execute("INSERT INTO agent_tasks VALUES(?,?,?,?,?)",
                         (owner, value["id"], session_id, request_id, self._body(value)))
            session["messages"] = (session["messages"] + [{"id": request_id, "role": "user", "content": query}])[-100:]
            session.update(title=query[:40], active_task=value["id"], updated_at=self._now())
            self._write(conn, "agent_sessions", owner, session)
            return value

    def claim(self, token: str, task_id: str, worker: str) -> dict:
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            task = self._read(conn, "agent_tasks", owner, task_id)
            if task["status"] in FINAL_STATES:
                return task
            if task.get("lease_until", "") > self._now() and task.get("lease_id") != worker:
                raise ServiceError(ErrorCode.TASK_BUSY, "任务仍在执行；中断后最多等待一分钟再恢复", retryable=True)
            session = self._read(conn, "agent_sessions", owner, task["session_id"])
            if session["active_task"] != task_id:
                raise ServiceError(ErrorCode.TASK_SUPERSEDED, "任务已被新指令替代，请继续当前对话")
            task.update(status="running", lease_id=worker,
                        lease_until=self._deadline(LEASE_SECONDS))
            self._write(conn, "agent_tasks", owner, task)
            return task

    def _leased(self, conn: sqlite3.Connection, owner: str, task_id: str, worker: str) -> dict:
        task = self._read(conn, "agent_tasks", owner, task_id)
        session = self._read(conn, "agent_sessions", owner, task["session_id"])
        if task["lease_id"] != worker or task["status"] != "running" or session["active_task"] != task_id:
            raise ServiceError(ErrorCode.TASK_SUPERSEDED, "任务执行权已变化，请重新读取")
        return task

    def checkpoint(self, token: str, task: dict, worker: str) -> dict:
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            self._leased(conn, owner, task["id"], worker)
            task["lease_until"] = self._deadline(LEASE_SECONDS)
            self._write(conn, "agent_tasks", owner, task)
            return task

    def finish(self, token: str, task_id: str, worker: str, response: dict, *, status: str = "completed") -> dict:
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            task = self._leased(conn, owner, task_id, worker)
            task.update(status=status, response=response, lease_id="", lease_until="")
            self._write(conn, "agent_tasks", owner, task)
            session = self._read(conn, "agent_sessions", owner, task["session_id"])
            session["messages"] = (session["messages"] + [{"id": task_id, "role": "assistant",
                                    "content": response.get("response", ""), "result": response}])[-100:]
            session["updated_at"] = self._now()
            self._write(conn, "agent_sessions", owner, session)
            return task

    def receipt(self, conn: sqlite3.Connection, owner: str, task_id: str, call_id: str,
                name: str, arguments: dict, action: Callable[[], dict]) -> dict:
        signature = fingerprint([name, arguments])
        row = conn.execute("SELECT signature,result FROM agent_tool_receipts WHERE owner=? AND task_id=? AND call_id=?",
                           (owner, task_id, call_id)).fetchone()
        if row:
            if row[0] != signature:
                raise ServiceError(ErrorCode.IDEMPOTENCY_CONFLICT, "同一工具调用编号不能用于不同参数")
            return json.loads(row[1])
        result = action()
        conn.execute("INSERT INTO agent_tool_receipts VALUES(?,?,?,?,?)",
                     (owner, task_id, call_id, signature, self._body(result)))
        return result

    def execute_step(self, token: str, task_id: str, worker: str, call: dict,
                     action: Callable[[dict, sqlite3.Connection, str], dict],
                     project: Callable[[dict], dict]) -> dict:
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            task = self._leased(conn, owner, task_id, worker)
            if task["tool_calls"] >= task["budget"]["max_tool_calls"]:
                raise ServiceError(ErrorCode.BUDGET_EXCEEDED, "本任务工具步骤已达上限，请缩小目标后新建请求")
            key = f"{task['model_calls']}:{call['id']}"
            function = call["function"]
            arguments = json.loads(function["arguments"])
            result = self.receipt(conn, owner, task_id, key, function["name"], arguments,
                                  lambda: action(task, conn, owner))
            task["tool_calls"] += 1
            task["cursor"] += 1
            task["messages"].append({"role": "tool", "tool_call_id": call["id"],
                                     "content": _json(project(result))})
            self._write(conn, "agent_tasks", owner, task)
            return task

    def add_proposal(self, conn: sqlite3.Connection, owner: str, task: dict, *, kind: str,
                     arguments: dict, preview: dict, catalog: dict) -> dict:
        proposal = {"id": uuid.uuid4().hex, "session_id": task["session_id"], "task_id": task["id"],
                    "kind": kind, "state": "pending", "arguments": arguments, "preview": preview,
                    "catalog_hash": catalog_fingerprint(catalog), "target": deepcopy(task["target"]),
                    "expires_at": self._deadline(24 * 3600)}
        conn.execute("INSERT INTO agent_proposals VALUES(?,?,?,?,?)",
                     (owner, proposal["id"], proposal["session_id"], task["id"], self._body(proposal)))
        task["proposal_ids"].append(proposal["id"])
        return proposal

    def proposals(self, token: str, session_id: str) -> list[dict]:
        with self.store._connection() as conn:
            owner = self.store._owner(conn, token)
            self._read(conn, "agent_sessions", owner, session_id)
            return [json.loads(row[0]) for row in conn.execute(
                "SELECT body FROM agent_proposals WHERE owner=? AND session_id=?", (owner, session_id))]

    def _proposal_failure(self, conn: sqlite3.Connection, owner: str, session: dict,
                          proposal: dict, result: dict) -> dict:
        proposal["state"] = "invalidated"
        self._write(conn, "agent_proposals", owner, proposal)
        task = self._read(conn, "agent_tasks", owner, proposal["task_id"])
        if session["active_task"] == task["id"] and task["status"] != "superseded":
            task.update(status="blocked", lease_id="", lease_until="", response={
                "mode": "agent", "response": result["error"]["message"], "error": result["error"]})
            self._write(conn, "agent_tasks", owner, task)
        message_id = f"review_failure:{proposal['id']}"
        if not any(m["id"] == message_id for m in session["messages"]):
            session["messages"] = (session["messages"] + [{"id": message_id, "role": "assistant",
                                     "content": result["error"]["message"]}])[-100:]
        session["updated_at"] = self._now()
        self._write(conn, "agent_sessions", owner, session)
        return result

    def resolve_proposal(self, token: str, proposal_id: str, *, catalog: dict, choice: int,
                         action: Callable[[dict, int], dict], reject: bool = False,
                         append_message: bool = True) -> dict:
        result: dict
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            proposal = self._read(conn, "agent_proposals", owner, proposal_id)
            if proposal["state"] == "applied":
                if choice != proposal.get("choice") or reject:
                    raise ServiceError(ErrorCode.IDEMPOTENCY_CONFLICT, "该提案已执行，不能改选或取消")
                return proposal["result"]
            if proposal["state"] == "rejected" and reject:
                return {"mode": "agent", "response": "提案已取消，原行程保留"}
            session = self._read(conn, "agent_sessions", owner, proposal["session_id"])
            self._idle(conn, owner, session)
            if (proposal["state"] != "pending" or session["active_task"] != proposal["task_id"]
                    or (not reject and (proposal["expires_at"] < self._now()
                        or proposal["catalog_hash"] != catalog_fingerprint(catalog)
                        or proposal["target"] != session["active_trip"]))):
                error = ServiceError(ErrorCode.PROPOSAL_STALE, "提案已过期、资料或当前行程已变化，请重新生成")
                result = ToolResult(ok=False, error=ToolFailure(**error.payload()),
                                    meta=ToolMetadata(scope="tokyo_trip", catalog_version=str(catalog.get("version", "")))).model_dump(mode="json")
                return self._proposal_failure(conn, owner, session, proposal, result)
            if reject:
                result = {"mode": "agent", "response": "提案已取消，原行程保留"}
                proposal["state"] = "rejected"
            else:
                result = self.receipt(conn, owner, proposal["task_id"], f"approve:{proposal_id}",
                                      proposal["kind"], {"proposal_id": proposal_id, "choice": choice},
                                      lambda: action(proposal, choice))
                if not result.get("ok"):
                    if result.get("error", {}).get("code") in {"version_conflict", "not_found", "proposal_stale"}:
                        return self._proposal_failure(conn, owner, session, proposal, result)
                    return result
                proposal.update(state="applied", choice=choice, result=result)
                if proposal["kind"] != "travelogue":
                    session["active_trip"] = {"id": result["data"]["id"],
                                              "draft": proposal["kind"] == "create" or proposal["arguments"].get("draft", False)}
            self._write(conn, "agent_proposals", owner, proposal)
            self._invalidate(conn, owner, session["id"])
            task = self._read(conn, "agent_tasks", owner, proposal["task_id"])
            message = ("已采用方案并暂存草案" if proposal["kind"] == "create" and not reject
                       else "已保存私人游记草稿" if proposal["kind"] == "travelogue" and not reject
                       else "已应用修改" if not reject else result["response"])
            task.update(status="completed", lease_id="", lease_until="",
                        response={"mode": "agent", "response": message})
            self._write(conn, "agent_tasks", owner, task)
            if append_message:
                session["messages"] = (session["messages"] + [{"id": f"review:{proposal_id}", "role": "assistant",
                                        "content": message}])[-100:]
            session["updated_at"] = self._now()
            self._write(conn, "agent_sessions", owner, session)
            return result

    def write_action(self, token: str, task_id: str, worker: str, name: str, arguments: dict,
                     action: Callable[[], dict]) -> dict:
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            task = self._leased(conn, owner, task_id, worker)
            result = self.receipt(conn, owner, task_id, f"action:{name}", name, arguments, action)
            if result.get("ok"):
                session = self._read(conn, "agent_sessions", owner, task["session_id"])
                session["active_trip"] = {"id": result["data"]["id"], "draft": False}
                self._write(conn, "agent_sessions", owner, session)
            return result
