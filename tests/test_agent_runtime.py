"""Durable multi-turn planning, atomic approval and bounded crash recovery."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

import requests
from streamlit.testing.v1 import AppTest

from core.agent_context import MODEL_TOOLS
from core.agent_runtime import AgentRuntime
from core.agent_store import AgentStore
from core.qwen import QwenAPIError, complete
from core.service_errors import ErrorCode, ServiceError
from core.trip_store import TripStore
from trip_fixtures import CATALOG, plan_for


class Crash(BaseException):
    """Simulates process loss, bypassing normal provider-error handling."""


def tool(name, arguments, call_id="call_1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def completion(*calls, content=""):
    return {"message": {"role": "assistant", "content": content,
                         **({"tool_calls": list(calls)} if calls else {})},
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}}


PLAN = {"anime_ids": ["work"], "start_date": "2026-10-15", "day_count": 1, "mode": "transit"}


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "private.sqlite3"
        self.store = TripStore(self.path)
        self.token = self.store.new_identity()
        self.now = datetime(2026, 10, 14, 0, tzinfo=timezone.utc)
        self.persistence = AgentStore(self.store, clock=lambda: self.now)
        self.session = self.persistence.new_session(self.token)
        self.client = Mock()
        self.runtime = AgentRuntime(self.store, CATALOG, persistence=self.persistence, client=self.client)
        self.sequence = 0
        policy = {"ANIMEWAY_TRIP_AI_DAILY_CALLS": "100", "ANIMEWAY_TRIP_AI_BROWSER_CALLS": "50",
                  "ANIMEWAY_TRIP_AI_DAILY_MICROCNY": "0", "ANIMEWAY_TRIP_AI_CALL_MICROCNY": "0",
                  "ANIMEWAY_AGENT_MODEL_STEPS": "3", "ANIMEWAY_AGENT_TOOL_STEPS": "8",
                  "ANIMEWAY_AGENT_INPUT_BYTES": "72000"}
        self.policy = patch.dict("os.environ", policy)
        self.policy.start()
        self.addCleanup(self.policy.stop)

    def run_request(self, query="规划东京一日巡礼", *, request_id=None, key="test-key"):
        self.sequence += 1
        return self.runtime.run(self.token, query, session_id=self.session["id"],
                                request_id=request_id or f"request_{self.sequence}", api_key=key)

    def plan_proposal(self):
        self.client.side_effect = None
        self.client.return_value = completion(tool("plan_trip", PLAN))
        result = self.run_request()
        self.assertEqual(result["task_status"], "awaiting_review")
        return result["proposal_ids"][0], result

    def bind_draft(self):
        draft = self.store.create_personal_draft(self.token, plan_for("transit"))
        self.persistence.bind_trip(self.token, self.session["id"], draft["id"], draft=True)
        return draft

    def test_multiple_tools_receive_results_and_create_only_reviewable_proposal(self):
        self.client.side_effect = [completion(tool("get_place", {"location_id": "b"}, "lookup")),
                                   completion(tool("plan_trip", PLAN, "plan"))]
        result = self.run_request()
        self.assertEqual(result["progress"]["model_calls"], 2)
        self.assertEqual(result["progress"]["tool_calls"], 2)
        self.assertEqual(result["progress"]["usage"]["total_tokens"], 240)
        feedback = self.client.call_args_list[1].args[1]
        self.assertEqual(feedback[-1]["role"], "tool")
        self.assertEqual(feedback[-1]["tool_call_id"], "lookup")
        self.assertIn("B", feedback[-1]["content"])
        self.assertEqual(self.store.list_personal_drafts(self.token), [])
        self.assertEqual(self.store.ai_usage(self.token)["calls"], 2)

    def test_adopt_edit_save_and_reopen_keep_one_trip_and_unknown_transport(self):
        proposal, _ = self.plan_proposal()
        adopted = self.runtime.approve(self.token, proposal)
        trip_id = adopted["data"]["id"]
        chosen = adopted["data"]["plan"]["days"][0]["stops"][-1]["location_id"]
        self.client.side_effect = [completion(tool("get_trip", {}, "current")),
            completion(tool("propose_trip_edits", {"operations": [
                {"kind": "stay", "date": "2026-10-15", "location_id": chosen, "value": 15}]}, "edit"))]
        changed = self.run_request("把最后一站缩短到 15 分钟")
        self.assertEqual(changed["active_trip"]["id"], trip_id)
        self.assertEqual(self.store.get_personal_draft(self.token, trip_id)["revision"], 1)
        self.runtime.approve(self.token, changed["proposal_ids"][0])
        self.assertEqual(self.store.get_personal_draft(self.token, trip_id)["revision"], 2)
        saved = self.run_request("保存这份行程", key="")
        self.assertEqual(saved["progress"]["model_calls"], 0)
        self.assertFalse(saved["active_trip"]["draft"])
        self.assertEqual(len(self.store.list_personal_trips(self.token)), 1)
        self.assertIsNone(self.store.get_personal_draft(self.token, trip_id))
        record = self.store.get_personal_trip(self.token, trip_id)
        self.assertEqual(record["plan"]["days"][0]["stops"][-1]["stay_min"], 15)
        restarted = AgentStore(TripStore(self.path))
        self.assertEqual(restarted.session(self.token, self.session["id"])["active_trip"]["id"], trip_id)
        self.assertEqual(restarted.session(self.token, self.session["id"])["messages"][-1]["content"], "已保存到我的行程")

    def test_duplicate_request_and_approval_do_not_call_model_or_create_twice(self):
        self.client.return_value = completion(tool("plan_trip", PLAN))
        first = self.run_request(request_id="same_request")
        second = self.run_request(request_id="same_request")
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(self.client.call_count, 1)
        proposal = first["proposal_ids"][0]
        created = self.runtime.approve(self.token, proposal)
        replayed = self.runtime.approve(self.token, proposal)
        self.assertEqual(created, replayed)
        self.assertEqual(len(self.store.list_personal_drafts(self.token)), 1)
        with self.assertRaises(ServiceError) as caught:
            self.run_request("不同请求", request_id="same_request")
        self.assertEqual(caught.exception.code, ErrorCode.IDEMPOTENCY_CONFLICT)

    def test_chat_confirmation_and_its_retry_are_atomic(self):
        proposal, _ = self.plan_proposal()
        result = self.run_request("确认方案", request_id="confirm_request", key="")
        replay = self.run_request("确认方案", request_id="confirm_request", key="")
        self.assertEqual(result["task_id"], replay["task_id"])
        self.assertEqual(len(self.store.list_personal_drafts(self.token)), 1)
        self.assertEqual(self.persistence.proposals(self.token, self.session["id"])[0]["id"], proposal)
        self.assertEqual(self.persistence.proposals(self.token, self.session["id"])[0]["state"], "applied")

    def test_reject_and_repeated_confirmation_never_mutate_trip(self):
        proposal, _ = self.plan_proposal()
        result = self.run_request("取消提案", key="")
        self.assertEqual(result["task_status"], "completed")
        self.assertEqual(self.persistence.proposals(self.token, self.session["id"])[0]["state"], "rejected")
        self.assertEqual(self.store.list_personal_drafts(self.token), [])
        self.assertEqual(self.run_request("确认", key="")["progress"]["model_calls"], 0)
        self.assertEqual(self.client.call_count, 1)
        self.assertEqual(self.persistence.proposals(self.token, self.session["id"])[0]["id"], proposal)

    def test_ambiguous_confirmation_preserves_multiple_proposals(self):
        self.client.return_value = completion(tool("plan_trip", PLAN, "a"), tool("plan_trip", PLAN, "b"))
        result = self.run_request()
        self.assertEqual(len(result["proposal_ids"]), 2)
        with self.assertRaises(ServiceError):
            self.run_request("确认方案", key="")
        self.assertEqual(len([p for p in self.persistence.proposals(self.token, self.session["id"])
                              if p["state"] == "pending"]), 2)
        self.runtime.approve(self.token, result["proposal_ids"][0])
        self.assertEqual(self.runtime.approve(self.token, result["proposal_ids"][1])["error"]["code"], "proposal_stale")
        self.assertEqual(len(self.store.list_personal_drafts(self.token)), 1)

    def test_stale_edit_does_not_overwrite_manual_change(self):
        draft = self.bind_draft()
        self.client.return_value = completion(tool("propose_trip_edits", {"operations": [
            {"kind": "stay", "date": "2026-10-01", "location_id": "b", "value": 15}]}))
        result = self.run_request("缩短第二站")
        self.store.edit_personal_draft(self.token, draft["id"], 1,
            {"kind": "stay", "date": "2026-10-01", "location_id": "b", "value": 30}, CATALOG)
        rejected = self.runtime.approve(self.token, result["proposal_ids"][0])
        self.assertEqual(rejected["error"]["code"], "version_conflict")
        self.assertEqual(self.store.get_personal_draft(self.token, draft["id"])["plan"]["days"][0]["stops"][0]["stay_min"], 30)
        self.assertEqual(self.persistence.proposals(self.token, self.session["id"])[0]["state"], "invalidated")
        session = self.persistence.session(self.token, self.session["id"])
        self.assertIn("行程已变化", session["messages"][-1]["content"])
        self.assertEqual(self.persistence.task(self.token, result["task_id"])["status"], "blocked")

    def test_catalog_change_and_expiry_invalidate_proposal(self):
        for change in ("catalog", "expiry"):
            proposal, _ = self.plan_proposal()
            if change == "catalog":
                changed = deepcopy(CATALOG)
                changed["locations"][0]["access"]["status"] = "closed"
                runtime = AgentRuntime(self.store, changed, persistence=self.persistence, client=self.client)
            else:
                self.now += timedelta(hours=25)
                runtime = self.runtime
            result = runtime.approve(self.token, proposal)
            self.assertEqual(result["error"]["code"], "proposal_stale")
        self.assertEqual(self.store.list_personal_drafts(self.token), [])

    def test_unrelated_discovery_hydration_does_not_invalidate_planning_facts(self):
        proposal, _ = self.plan_proposal()
        catalog = deepcopy(CATALOG)
        catalog["resolved_locations"] = {"outside": {"id": "outside", "name": "Other"}}
        catalog["scenes"].append({"id": "outside-scene", "location_id": "outside"})
        runtime = AgentRuntime(self.store, catalog, persistence=self.persistence)
        self.assertTrue(runtime.approve(self.token, proposal)["ok"])

    def test_save_does_not_silently_discard_pending_edit(self):
        draft = self.bind_draft()
        self.client.return_value = completion(tool("propose_trip_edits", {"operations": [
            {"kind": "stay", "date": "2026-10-01", "location_id": "b", "value": 15}]}))
        result = self.run_request("调整停留")
        with self.assertRaises(ServiceError) as caught:
            self.run_request("保存这份行程", key="")
        self.assertEqual(caught.exception.code, ErrorCode.ACTION_NOT_AUTHORIZED)
        self.assertEqual(self.store.get_personal_draft(self.token, draft["id"])["revision"], 1)
        self.assertEqual(self.persistence.proposals(self.token, self.session["id"])[0]["state"], "pending")
        self.runtime.approve(self.token, result["proposal_ids"][0])
        self.assertEqual(self.run_request("保存这份行程", key="")["task_status"], "completed")

    def test_new_request_and_trip_switch_invalidate_old_proposals(self):
        proposal, old = self.plan_proposal()
        self.client.return_value = completion(content="请补充新的日期")
        self.run_request("改成下周再去")
        result = self.runtime.approve(self.token, proposal)
        self.assertEqual(result["error"]["code"], "proposal_stale")
        self.assertEqual(self.persistence.task(self.token, old["task_id"])["status"], "superseded")
        proposal, _ = self.plan_proposal()
        draft = self.store.create_personal_draft(self.token, plan_for())
        self.persistence.bind_trip(self.token, self.session["id"], draft["id"], draft=True)
        self.assertEqual(self.runtime.approve(self.token, proposal)["error"]["code"], "proposal_stale")

    def test_cross_identity_cannot_read_resume_bind_or_approve(self):
        proposal, result = self.plan_proposal()
        other = self.store.new_identity()
        for action in (lambda: self.persistence.session(other, self.session["id"]),
                       lambda: self.runtime.resume(other, result["task_id"], api_key="test-key"),
                       lambda: self.runtime.approve(other, proposal)):
            with self.assertRaises(ServiceError) as caught:
                action()
            self.assertEqual(caught.exception.code, ErrorCode.NOT_FOUND)
        draft = self.bind_draft()
        other_session = self.persistence.new_session(other)
        with self.assertRaises(ServiceError):
            self.persistence.bind_trip(other, other_session["id"], draft["id"], draft=True)

    def test_model_cannot_write_or_redirect_the_active_trip(self):
        draft = self.bind_draft()
        self.client.side_effect = [completion(tool("save_trip", {"trip_id": draft["id"], "draft": True, "revision": 1})),
                                   completion(content="请使用保存按钮")]
        self.run_request("介绍当前行程")
        feedback = self.client.call_args_list[1].args[1][-1]["content"]
        self.assertIn("action_not_authorized", feedback)
        self.assertEqual(self.store.list_personal_trips(self.token), [])
        self.client.side_effect = [completion(tool("get_trip", {"trip_id": "other"})), completion(content="无法改选")]
        self.run_request("继续这里")
        self.assertIn("invalid_input", self.client.call_args_list[-1].args[1][-1]["content"])
        self.assertEqual(self.persistence.session(self.token, self.session["id"])["active_trip"]["id"], draft["id"])
        self.assertEqual({t["function"]["name"] for t in self.client.call_args.kwargs["tools"]}, set(MODEL_TOOLS))

    def test_model_cannot_replace_current_trip_with_an_unrequested_new_plan(self):
        draft = self.bind_draft()
        for query in ("把日期改成后天", "不要新建行程，只修改停留"):
            self.client.side_effect = [completion(tool("plan_trip", PLAN)), completion(content="请在编辑器调整条件")]
            result = self.run_request(query)
            self.assertNotIn("proposal_ids", result)
        self.assertEqual(self.persistence.session(self.token, self.session["id"])["active_trip"]["id"], draft["id"])
        self.assertEqual(len(self.store.list_personal_drafts(self.token)), 1)
        self.client.side_effect = None
        self.client.return_value = completion(tool("plan_trip", PLAN))
        self.assertEqual(self.run_request("另外规划一个新行程")["task_status"], "awaiting_review")

    def test_context_omits_lodging_history_credentials_and_photos(self):
        plan = plan_for()
        plan["days"][0]["start"] = {"name": "PRIVATE_HOTEL", "location_id": "", "lat": 35.6777, "lon": 139.7555, "confirmed": True}
        draft = self.store.create_personal_draft(self.token, plan)
        self.persistence.bind_trip(self.token, self.session["id"], draft["id"], draft=True)
        self.client.side_effect = [completion(tool("get_trip", {})), completion(content="当前行程有两站")]
        self.run_request("看看当前行程")
        outbound = json.dumps(self.client.call_args_list[-1].args[1], ensure_ascii=False)
        self.assertNotIn("PRIVATE_HOTEL", outbound)
        self.assertNotIn("35.6777", outbound)
        self.assertNotIn(self.token, outbound)
        with self.store._connection() as conn:
            bodies = " ".join(row[0] for row in conn.execute("SELECT body FROM agent_tasks"))
        self.assertNotIn("test-key", bodies)
        self.assertNotIn(self.token, bodies)

    def test_model_and_tool_budgets_survive_retry_and_configuration_change(self):
        with patch.dict("os.environ", {"ANIMEWAY_AGENT_MODEL_STEPS": "2"}):
            self.client.return_value = completion(tool("get_place", {"location_id": "a"}))
            result = self.run_request()
        self.assertEqual(result["error"]["code"], "budget_exceeded")
        self.assertEqual(self.client.call_count, 2)
        self.runtime.resume(self.token, result["task_id"], api_key="test-key")
        self.assertEqual(self.client.call_count, 2)
        with patch.dict("os.environ", {"ANIMEWAY_AGENT_TOOL_STEPS": "1"}):
            self.client.return_value = completion(tool("get_place", {"location_id": "a"}, "a"),
                                                  tool("get_place", {"location_id": "b"}, "b"))
            result = self.run_request("再次查询")
        self.assertEqual(result["error"]["code"], "budget_exceeded")
        self.assertEqual(result["progress"]["tool_calls"], 1)
        self.assertEqual(self.runtime.resume(self.token, result["task_id"], api_key="test-key")["progress"]["tool_calls"], 1)

    def test_provider_failure_is_explicitly_resumed_and_never_implicitly_retried(self):
        self.client.side_effect = QwenAPIError("timeout", code=ErrorCode.PROVIDER_TIMEOUT, retryable=True)
        failed = self.run_request(request_id="failed_request")
        self.assertEqual(failed["task_status"], "blocked")
        self.run_request(request_id="failed_request")
        self.assertEqual(self.client.call_count, 1)
        self.client.side_effect = None
        self.client.return_value = completion(content="恢复后的回答")
        restored = self.runtime.resume(self.token, failed["task_id"], api_key="test-key")
        self.assertEqual(restored["task_status"], "completed")
        self.assertEqual(self.store.ai_usage(self.token)["calls"], 2)

    def test_committed_tool_checkpoint_recovers_without_repeating_tool(self):
        original = self.persistence.execute_step
        def crash_after_step(*args, **kwargs):
            original(*args, **kwargs)
            raise Crash()
        self.client.return_value = completion(tool("get_place", {"location_id": "b"}))
        with patch.object(self.persistence, "execute_step", side_effect=crash_after_step):
            with self.assertRaises(Crash):
                self.run_request()
        task_id = self.persistence.session(self.token, self.session["id"])["active_task"]
        with self.assertRaises(ServiceError) as caught:
            self.runtime.resume(self.token, task_id, api_key="test-key")
        self.assertEqual(caught.exception.code, ErrorCode.TASK_BUSY)
        self.now += timedelta(seconds=61)
        restarted_store = TripStore(self.path)
        state = AgentStore(restarted_store, clock=lambda: self.now)
        client = Mock(return_value=completion(content="继续完成"))
        runtime = AgentRuntime(restarted_store, CATALOG, persistence=state, client=client)
        resumed = runtime.resume(self.token, task_id, api_key="test-key")
        self.assertEqual(resumed["task_status"], "completed")
        self.assertEqual(resumed["progress"]["tool_calls"], 1)
        with restarted_store._connection() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM agent_tool_receipts").fetchone()[0], 1)

    def test_proposal_checkpoint_recovers_without_replanning(self):
        original = self.persistence.execute_step
        def crash_after_step(*args, **kwargs):
            original(*args, **kwargs)
            raise Crash()
        self.client.return_value = completion(tool("plan_trip", PLAN))
        with patch.object(self.persistence, "execute_step", side_effect=crash_after_step):
            with self.assertRaises(Crash):
                self.run_request()
        task_id = self.persistence.session(self.token, self.session["id"])["active_task"]
        self.now += timedelta(seconds=61)
        self.client.side_effect = AssertionError("must not replan")
        result = self.runtime.resume(self.token, task_id, api_key="test-key")
        self.assertEqual(result["task_status"], "awaiting_review")
        self.assertEqual(len(self.persistence.proposals(self.token, self.session["id"])), 1)

    def test_model_inflight_crash_needs_explicit_retry_and_keeps_budget(self):
        self.client.side_effect = Crash()
        with self.assertRaises(Crash):
            self.run_request(request_id="inflight")
        task_id = self.persistence.session(self.token, self.session["id"])["active_task"]
        self.now += timedelta(seconds=61)
        blocked = self.run_request(request_id="inflight")
        self.assertEqual(blocked["task_status"], "blocked")
        self.assertEqual(self.client.call_count, 1)
        self.client.side_effect = None
        self.client.return_value = completion(content="明确恢复")
        result = self.runtime.resume(self.token, task_id, api_key="test-key")
        self.assertEqual(result["progress"]["model_calls"], 2)

    def test_write_and_receipt_roll_back_together_before_commit(self):
        proposal, _ = self.plan_proposal()
        original = self.persistence._body
        def crash_on_receipt(value):
            if value.get("ok") and isinstance(value.get("data"), dict) and value["data"].get("source") == "routebook":
                raise Crash()
            return original(value)
        with patch.object(self.persistence, "_body", side_effect=crash_on_receipt):
            with self.assertRaises(Crash):
                self.runtime.approve(self.token, proposal)
        self.assertEqual(self.store.list_personal_drafts(self.token), [])
        self.assertTrue(self.runtime.approve(self.token, proposal)["ok"])
        self.assertEqual(len(self.store.list_personal_drafts(self.token)), 1)

    def test_approval_replay_after_commit_returns_same_receipt(self):
        proposal, _ = self.plan_proposal()
        original = self.persistence.resolve_proposal
        def crash_after_commit(*args, **kwargs):
            original(*args, **kwargs)
            raise Crash()
        with patch.object(self.persistence, "resolve_proposal", side_effect=crash_after_commit):
            with self.assertRaises(Crash):
                self.runtime.approve(self.token, proposal)
        restarted = AgentRuntime(TripStore(self.path), CATALOG)
        result = restarted.approve(self.token, proposal)
        self.assertEqual(result["data"]["id"], self.store.list_personal_drafts(self.token)[0]["id"])
        self.assertEqual(len(self.store.list_personal_drafts(self.token)), 1)

    def test_save_recovers_after_draft_was_already_consumed(self):
        draft = self.bind_draft()
        original = self.persistence.write_action
        def crash_after_save(*args, **kwargs):
            original(*args, **kwargs)
            raise Crash()
        with patch.object(self.persistence, "write_action", side_effect=crash_after_save):
            with self.assertRaises(Crash):
                self.run_request("保存这份行程", key="")
        task_id = self.persistence.session(self.token, self.session["id"])["active_task"]
        self.assertIsNone(self.store.get_personal_draft(self.token, draft["id"]))
        self.now += timedelta(seconds=61)
        resumed = self.runtime.resume(self.token, task_id, api_key="")
        self.assertEqual(resumed["task_status"], "completed")
        self.assertEqual(len(self.store.list_personal_trips(self.token)), 1)
        self.assertEqual(resumed["active_trip"], {"id": draft["id"], "draft": False})

    def test_caught_store_failure_rolls_back_inner_savepoint(self):
        draft = self.bind_draft()
        with patch.object(self.store, "_check_portable_size", side_effect=ValueError("backup capacity")):
            result = self.run_request("保存这份行程", key="")
        self.assertEqual(result["task_status"], "blocked")
        self.assertEqual(self.store.list_personal_trips(self.token), [])
        self.assertEqual(self.store.get_personal_draft(self.token, draft["id"]), draft)
        self.assertEqual(self.run_request("保存这份行程", key="")["task_status"], "completed")

    def test_concurrent_requests_do_not_share_execution_or_database_connection(self):
        entered, release = Event(), Event()
        def waiting_client(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(3))
            return completion(content="完成")
        self.client.side_effect = waiting_client
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.run_request, request_id="concurrent")
            self.assertTrue(entered.wait(3))
            try:
                with self.assertRaises(ServiceError) as caught:
                    self.run_request("另一条指令")
                self.assertEqual(caught.exception.code, ErrorCode.TASK_BUSY)
            finally:
                release.set()
            self.assertEqual(future.result(timeout=3)["task_status"], "completed")
        self.assertEqual(self.client.call_count, 1)

    def test_relative_date_keeps_original_task_day_after_restart(self):
        self.client.return_value = completion(tool("plan_trip", {**PLAN, "start_date": "明天"}))
        with patch.object(self.persistence, "execute_step", side_effect=Crash()):
            with self.assertRaises(Crash):
                self.run_request()
        task_id = self.persistence.session(self.token, self.session["id"])["active_task"]
        self.now += timedelta(days=2)
        result = self.runtime.resume(self.token, task_id, api_key="test-key")
        self.assertEqual(result["task_status"], "awaiting_review")
        proposal = self.persistence.proposals(self.token, self.session["id"])[0]
        self.assertEqual(proposal["preview"]["alternatives"][0]["plan"]["requirements"]["start_date"], "2026-10-15")


class NativeProtocolTests(unittest.TestCase):
    def test_qwen_native_tool_calls_and_usage_are_preserved(self):
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"choices": [{"message": completion(tool("get_place", {"location_id": "a"}))["message"],
                                                     "finish_reason": "tool_calls"}],
                                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}).encode()
        with patch("requests.post", return_value=response) as post:
            result = complete("key", [{"role": "user", "content": "test"}], tools=[{"type": "function"}])
        self.assertEqual(result["message"]["tool_calls"][0]["function"]["name"], "get_place")
        self.assertEqual(result["usage"]["total_tokens"], 15)
        self.assertIn("tools", post.call_args.kwargs["json"])
        self.assertFalse(post.call_args.kwargs["json"]["parallel_tool_calls"])

    def test_malformed_or_truncated_tool_response_is_rejected(self):
        for message, finish in [(completion(tool("get_place", {}), tool("get_place", {}))["message"], "tool_calls"),
                                (completion(tool("get_place", {}))["message"], "length")]:
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps({"choices": [{"message": message, "finish_reason": finish}]}).encode()
            with patch("requests.post", return_value=response):
                with self.assertRaises(QwenAPIError) as caught:
                    complete("key", [{"role": "user", "content": "test"}])
            self.assertEqual(caught.exception.code, ErrorCode.PROVIDER_RESPONSE_INVALID)


class WorkspaceTests(unittest.TestCase):
    def test_workspace_adopts_saves_and_restores_server_conversation(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"ANIMEWAY_TRIP_AI_BROWSER_CALLS": "20"}):
            path = str(Path(directory) / "private.sqlite3")
            store = TripStore(path)
            token = store.new_identity()
            payload = completion(tool("plan_trip", PLAN))
            code = (
                "from unittest.mock import patch\n"
                "from core.agent import AnimeRagAgent\nfrom core.trip_store import TripStore\n"
                "from components.agent_workspace import render_agent_workspace\n"
                f"store=TripStore({path!r})\ntoken={token!r}\ncatalog={CATALOG!r}\n"
                "agent=AnimeRagAgent(kb_data=[])\n"
                f"with patch('core.qwen.complete', return_value={payload!r}):\n"
                "    render_agent_workspace(agent,store,token,catalog,'test-key')\n"
            )
            app = AppTest.from_string(code, default_timeout=20).run()
            self.assertEqual(len(app.exception), 0)
            app.chat_input(key="awa_chat_input").set_value("规划明天的东京巡礼").run()
            self.assertEqual(len(app.exception), 0)
            proposal = AgentStore(store).proposals(token, app.session_state["awa_session"])[0]
            app.button(key=f"awa_approve_{proposal['id']}").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(len(store.list_personal_drafts(token)), 1)
            session_id = app.session_state["awa_session"]
            app.button(key=f"awa_save_{session_id}").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(len(store.list_personal_trips(token)), 1)
            fresh = AppTest.from_string(code, default_timeout=20).run()
            self.assertEqual(len(fresh.exception), 0)
            self.assertEqual(fresh.session_state["awa_session"], session_id)
            self.assertTrue(any(m.value == "已保存到我的行程" for m in fresh.markdown))
            fresh.button(key="awa_new_session").click().run()
            self.assertEqual(len(fresh.exception), 0)
            self.assertNotEqual(fresh.session_state["awa_session"], session_id)
