"""Routing, shared model quota, failure semantics and explicit field time."""
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from streamlit.testing.v1 import AppTest

from core import ai_service, qwen, trip_ai
from core.agent import AnimeRagAgent
from core.qwen import QwenAPIError
from core.service_errors import ErrorCode, ServiceError
from core.trip import TOKYO, default_event_time, validate_event_time
from core.trip_store import TripStore
from trip_fixtures import CATALOG, plan_for

POLICY = {"ANIMEWAY_TRIP_AI_DAILY_CALLS": "20", "ANIMEWAY_TRIP_AI_BROWSER_CALLS": "3",
          "ANIMEWAY_TRIP_AI_DAILY_MICROCNY": "0", "ANIMEWAY_TRIP_AI_CALL_MICROCNY": "0"}


class AIFoundationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = TripStore(Path(self.temporary.name) / "private.sqlite3")
        self.token = self.store.new_identity()
        self.addCleanup(patch.stopall)
        patch.dict("os.environ", POLICY).start()

    def request(self, *, client=None, token=None, trip_id="", parse=json.loads):
        return ai_service.request(self.store, token or self.token, "test-key",
                                  [{"role": "user", "content": "test"}], trip_id=trip_id,
                                  parse=parse, client=client or Mock(return_value='{"ok":true}'))

    def test_legacy_chat_and_trip_ai_share_one_owner_quota(self):
        agent = AnimeRagAgent(kb_data=[])
        with patch("core.ai_service.chat", return_value="你好") as chat:
            result = agent.run("你好", api_key="test-key", store=self.store, token=self.token)
            self.assertEqual(result["response"], "你好")
            self.assertEqual(chat.call_count, 1)
        with patch("core.trip_ai.qwen_chat", return_value='{"ok":true}'):
            trip_ai._request(self.store, self.token, "", "test-key", "JSON", {}, "test")
        self.request()
        client = Mock(return_value='{"ok":true}')
        with self.assertRaises(ServiceError) as caught:
            self.request(client=client)
        self.assertEqual(caught.exception.code, ErrorCode.QUOTA_EXCEEDED)
        client.assert_not_called()
        self.assertEqual(self.store.ai_usage(self.token)["calls"], 3)

    def test_global_limit_and_reserved_money_are_enforced_before_request(self):
        with patch.dict("os.environ", {"ANIMEWAY_TRIP_AI_DAILY_CALLS": "1"}):
            self.request()
            client = Mock()
            with self.assertRaises(ServiceError) as caught:
                self.request(token=self.store.new_identity(), client=client)
            self.assertEqual(caught.exception.code, ErrorCode.QUOTA_EXCEEDED)
            client.assert_not_called()
        with patch.dict("os.environ", {"ANIMEWAY_TRIP_AI_DAILY_MICROCNY": "100", "ANIMEWAY_TRIP_AI_CALL_MICROCNY": "60"}):
            self.request()
            with self.assertRaises(ServiceError) as caught:
                self.request()
            self.assertEqual(caught.exception.code, ErrorCode.QUOTA_EXCEEDED)

    def test_owned_draft_can_reserve_ai_but_other_identity_cannot(self):
        draft = self.store.create_personal_draft(self.token, plan_for())
        result = self.request(trip_id=draft["id"])
        self.assertTrue(result["ok"])
        client = Mock()
        other = self.store.new_identity()
        with self.assertRaises(ServiceError) as caught:
            self.request(trip_id=draft["id"], token=other, client=client)
        self.assertEqual(caught.exception.code, ErrorCode.NOT_FOUND)
        self.assertEqual(self.store.ai_usage(other)["calls"], 0)
        client.assert_not_called()

    def test_timeout_and_invalid_json_consume_quota_without_retry(self):
        for client, code in [
            (Mock(side_effect=QwenAPIError("timeout", code=ErrorCode.PROVIDER_TIMEOUT, retryable=True)), ErrorCode.PROVIDER_TIMEOUT),
            (Mock(return_value="not json"), ErrorCode.PROVIDER_RESPONSE_INVALID),
        ]:
            with self.assertRaises(ServiceError) as caught:
                self.request(client=client)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(client.call_count, 1)
        with self.store._connection() as conn:
            self.assertEqual([row[0] for row in conn.execute("SELECT state FROM service_usage")], ["failed", "failed"])
        self.assertEqual(self.store.ai_usage(self.token)["calls"], 2)

    def test_service_disabled_invalid_identity_and_large_context_make_no_request(self):
        client = Mock()
        with patch.dict("os.environ", {"ANIMEWAY_TRIP_AI_DAILY_CALLS": "0"}):
            with self.assertRaises(ServiceError) as caught:
                self.request(client=client)
            self.assertEqual(caught.exception.code, ErrorCode.SERVICE_DISABLED)
        with self.assertRaises(ServiceError) as caught:
            self.request(token="invalid", client=client)
        self.assertEqual(caught.exception.code, ErrorCode.IDENTITY_REQUIRED)
        with self.assertRaises(ServiceError) as caught:
            ai_service.request(self.store, self.token, "test-key",
                               [{"role": "user", "content": "字" * 24_000}], parse=json.loads, client=client)
        self.assertEqual(caught.exception.code, ErrorCode.INVALID_INPUT)
        client.assert_not_called()
        self.assertEqual(self.store.ai_usage(self.token)["calls"], 0)

    def test_natural_language_and_local_search_use_same_core_entrypoint(self):
        agent = AnimeRagAgent(kb_data=[])
        with patch("requests.post", side_effect=AssertionError("local search must not call model")):
            self.assertEqual(agent.run("不存在的作品", api_key="test-key")["mode"], "empty")
        preview = {"plan": plan_for(), "evaluation": {}, "guide": "test"}
        with patch("core.dialogue.generate_routebook", return_value=preview) as routebook:
            result = agent.run("生成东京巡礼路书", api_key="test-key", store=self.store,
                               token=self.token, catalog=CATALOG)
        self.assertEqual(result["mode"], "routebook")
        self.assertEqual(result["trip_preview"], preview)
        self.assertEqual(routebook.call_args.kwargs["token"], self.token)

    def test_routebook_and_chat_errors_are_structured_and_do_not_fake_success(self):
        agent = AnimeRagAgent(kb_data=[])
        result = agent.run("生成东京巡礼路书")
        self.assertEqual(result["error"]["code"], "service_disabled")
        self.assertTrue(result["requires_api_key"])
        result = agent.run("你好", api_key="test-key")
        self.assertEqual(result["error"]["code"], "identity_required")
        with patch("core.ai_service.chat", side_effect=QwenAPIError("timeout", code=ErrorCode.PROVIDER_TIMEOUT, retryable=True)):
            result = agent.run("推荐治愈动画", api_key="test-key", store=self.store, token=self.token)
        self.assertEqual(result["error"]["code"], "provider_timeout")
        self.assertNotIn("recommendations", result)
        with patch("core.ai_service.chat", return_value="not a recommendation array"):
            result = agent.run("推荐治愈动画", api_key="test-key", store=self.store, token=self.token)
        self.assertEqual(result["error"]["code"], "provider_response_invalid")
        self.assertNotIn("recommendations", result)

    def test_ai_edit_of_unsaved_draft_reaches_provider_and_keeps_original(self):
        draft = self.store.create_personal_draft(self.token, plan_for())
        archive = {**draft, "state": "draft", "events": []}
        response = {"operations": [{"kind": "stay", "date": "2026-10-01", "location_id": "c", "value": 15}]}
        with patch("core.trip_ai.qwen_chat", return_value=json.dumps(response)):
            preview = trip_ai.request_edit(self.store, self.token, archive, "缩短最后一站", CATALOG, "test-key")
        self.assertEqual(preview["plan"]["days"][0]["stops"][1]["stay_min"], 15)
        self.assertEqual(self.store.get_personal_draft(self.token, draft["id"]), draft)


class ProviderFailureTests(unittest.TestCase):
    def test_http_timeout_and_rate_limit_have_distinct_retry_information(self):
        with patch("requests.post", side_effect=requests.Timeout):
            with self.assertRaises(QwenAPIError) as caught:
                qwen.chat("key", [{"role": "user", "content": "test"}])
        self.assertEqual(caught.exception.code, ErrorCode.PROVIDER_TIMEOUT)
        self.assertTrue(caught.exception.retryable)
        response = requests.Response()
        response.status_code = 429
        response._content = b'{"error":{"message":"private provider message"}}'
        with patch("requests.post", return_value=response):
            with self.assertRaises(QwenAPIError) as caught:
                qwen.chat("key", [{"role": "user", "content": "test"}])
        self.assertEqual(caught.exception.code, ErrorCode.PROVIDER_RATE_LIMITED)
        self.assertNotIn("private provider message", str(caught.exception))


class FieldClockTests(unittest.TestCase):
    def test_midnight_and_historical_dates_never_get_fabricated_field_time(self):
        midnight = datetime(2026, 10, 13, 0, 5, tzinfo=TOKYO)
        noon = datetime(2026, 10, 13, 12, 30, tzinfo=TOKYO)
        self.assertEqual(default_event_time("2026-10-13", now=midnight), "00:05")
        self.assertEqual(default_event_time("2026-10-13", now=noon), "12:30")
        self.assertEqual(default_event_time("2026-10-01", now=midnight), "")
        self.assertEqual(default_event_time("2026-10-14", now=noon), "")
        with self.assertRaises(ValueError):
            default_event_time("2026-10-13", now=datetime(2026, 10, 13))

    def test_event_time_must_follow_start_and_existing_events(self):
        day = plan_for()["days"][0]
        with self.assertRaisesRegex(ValueError, "计划开始时间"):
            validate_event_time(day, 5)
        with self.assertRaisesRegex(ValueError, "不能倒退"):
            validate_event_time(day, 600, latest_min=630)
        self.assertEqual(validate_event_time(day, 630, latest_min=600), 630)


class DialogueUITests(unittest.TestCase):
    def test_chat_routes_through_core_and_opens_same_unsaved_draft(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = str(Path(temporary) / "private.sqlite3")
            store = TripStore(path)
            token = store.new_identity()
            preview = {"plan": plan_for("transit"), "evaluation": {}, "guide": "test"}
            code = (
                "from unittest.mock import patch\n"
                "from core.agent import AnimeRagAgent\n"
                "from core.trip_store import TripStore\n"
                "from components.state import init_session_state\n"
                "from components.discover import render_discover\n"
                "init_session_state()\nagent=AnimeRagAgent(kb_data=[])\n"
                f"store=TripStore({path!r})\ntoken={token!r}\ncatalog={CATALOG!r}\n"
                f"with patch('core.dialogue.generate_routebook', return_value={preview!r}):\n"
                "    render_discover(agent, agent.retriever, '', 'test-key', catalog, store=store, token=token)\n"
            )
            app = AppTest.from_string(code, default_timeout=20).run()
            app.chat_input[0].set_value("生成东京巡礼路书").run()
            self.assertEqual(len(app.exception), 0)
            result = app.session_state["messages"][-1]
            self.assertEqual(result["structured_result"]["mode"], "routebook")
            app.button(key=f"aw_agent_draft_button_{result['message_id']}").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(len(store.list_personal_drafts(token)), 1)
            self.assertEqual(store.list_personal_drafts(token)[0]["plan"], preview["plan"])
            self.assertEqual(store.list_personal_trips(token), [])
