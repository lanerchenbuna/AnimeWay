from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import streamlit as st
from streamlit.testing.v1 import AppTest

from components import i18n
from components.map_i18n import mtext
from components.pilgrimage_i18n import ptext
from components.ui import render_app_header, render_empty_trips
from core import ai_service, guide, intent, prompts
from core.agent import AnimeRagAgent
from core.service_errors import ErrorCode, ServiceError
from core.travelogue_store import TravelogueStore


class P1AIAndI18nTests(unittest.TestCase):
    def test_byok_quota_is_isolated_from_shared_server_pool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TravelogueStore(Path(tmp) / "private.sqlite3")
            user_a = store.new_identity()
            user_b = store.new_identity()
            client = Mock(return_value='{"ok": true}')

            with patch.dict(
                os.environ,
                {
                    "ANIMEWAY_TRIP_AI_DAILY_CALLS": "1",
                    "ANIMEWAY_TRIP_AI_BROWSER_CALLS": "1",
                },
            ):
                # User A exhausts the entire shared server instance pool (1/1).
                res_a = ai_service.request(
                    store,
                    user_a,
                    "sk-server",
                    [{"role": "user", "content": "plan"}],
                    parse=lambda x: x,
                    client=client,
                )
                self.assertEqual(res_a, '{"ok": true}')

                # User B is blocked on the shared server key...
                with self.assertRaises(ServiceError) as blocked:
                    ai_service.request(
                        store,
                        user_b,
                        "sk-server",
                        [{"role": "user", "content": "plan"}],
                        parse=lambda x: x,
                        client=client,
                    )
                self.assertEqual(blocked.exception.code, ErrorCode.QUOTA_EXCEEDED)

                # ...but User B succeeds with their own BYOK key via use_byok_key(True)!
                with ai_service.use_byok_key(True):
                    res_b = ai_service.request(
                        store,
                        user_b,
                        "sk-user-own",
                        [{"role": "user", "content": "plan"}],
                        parse=lambda x: x,
                        client=client,
                    )
                self.assertEqual(res_b, '{"ok": true}')
                usage_b = store.ai_usage(user_b)
                self.assertEqual(usage_b["calls"], 0)
                self.assertEqual(usage_b["byok_calls"], 1)

            # Even when server-funded AI is completely disabled (DAILY_CALLS=0), BYOK still works.
            with patch.dict(os.environ, {"ANIMEWAY_TRIP_AI_DAILY_CALLS": "0"}):
                with ai_service.use_byok_key(True):
                    res_zero = ai_service.request(
                        store,
                        user_b,
                        "sk-user-own",
                        [{"role": "user", "content": "plan 2"}],
                        parse=lambda x: x,
                        client=client,
                    )
                self.assertEqual(res_zero, '{"ok": true}')
                self.assertEqual(store.ai_usage(user_b)["byok_calls"], 2)

    def test_legacy_ai_dead_symbols_retired_and_system_role_enforced(self) -> None:
        self.assertFalse(hasattr(intent, "IntentService"))
        self.assertFalse(hasattr(prompts, "INTENT_PROMPT_TEMPLATE"))
        self.assertFalse(hasattr(guide.GuideService, "FALLBACK_RECOMMENDATIONS"))
        self.assertFalse(hasattr(AnimeRagAgent, "analyze_intent"))
        self.assertIn("不得凭模型记忆编造巡礼地点", prompts.RAG_RESPONSE_TEMPLATE)

        with tempfile.TemporaryDirectory() as tmp:
            store = TravelogueStore(Path(tmp) / "private.sqlite3")
            token = store.new_identity()
            agent = AnimeRagAgent(kb_data=[])
            with patch("core.agent.ai_request", return_value="回答文本") as mocked_req:
                reply = agent.run("你好", api_key="sk-test", store=store, token=token)
            self.assertEqual(reply["response"], "回答文本")
            sent_messages = mocked_req.call_args.args[3]
            self.assertEqual(sent_messages[0]["role"], "system")
            self.assertEqual(sent_messages[0]["content"], prompts.SYSTEM_PERSONA)
            self.assertEqual(sent_messages[-1]["role"], "user")

    def test_i18n_catalog_parity_and_multilingual_rendering(self) -> None:
        zh_keys = set(i18n._MESSAGES["zh_CN"])
        for lang in ("en_US", "ja_JP"):
            self.assertEqual(zh_keys, set(i18n._MESSAGES[lang]), f"Missing keys in {lang}")
            for key, val in i18n._MESSAGES[lang].items():
                self.assertTrue(isinstance(val, str) and val.strip(), f"Empty {lang} value for {key}")

        st.session_state["locale"] = "en_US"
        try:
            self.assertEqual(mtext("title"), "Explore the map")
            self.assertEqual(ptext("wishlist"), "Wishlist")
            self.assertIn("Skip to main content", render_app_header("en_US"))
            self.assertIn("Your next journey starts here", render_empty_trips())
        finally:
            st.session_state["locale"] = "zh_CN"

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"ANIMEWAY_DATA_DIR": directory}
        ):
            at = AppTest.from_file("app.py", default_timeout=30).run()
            for target_locale, expected_tab in (("en_US", "Plan a trip"), ("ja_JP", "旅程を計画")):
                at.selectbox(key="locale").set_value(target_locale).run()
                self.assertEqual(len(at.exception), 0)
                self.assertEqual(at.session_state["aw_active_tab"], expected_tab)
                self.assertEqual(at.radio(key="aw_plan_view").value, "Agent 连续规划")


if __name__ == "__main__":
    unittest.main()
