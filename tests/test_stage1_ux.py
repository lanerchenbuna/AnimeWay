"""Stage 1.4 tests: streamlined first-screen UX and progressive disclosure of legacy tools."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from core.pilot import load_pilot
from core.travelogue_store import TravelogueStore


class Stage1FirstScreenUXTests(unittest.TestCase):
    def test_first_screen_hides_one_liner_by_default_and_reveals_on_demand(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"ANIMEWAY_DATA_DIR": tmp}, clear=False
        ):
            app = AppTest.from_file("app.py", default_timeout=30).run()
            self.assertEqual(len(app.exception), 0)
            plan_radio = app.radio(key="aw_plan_view")
            # Default primary planning radio only exposes the two modern Trip planners
            self.assertEqual(list(plan_radio.options), ["Agent 连续规划", "表单规划"])
            self.assertEqual(plan_radio.value, "Agent 连续规划")

            # Opening via secondary disclosure reveals the one-liner view and allows returning
            app.button(key="aw_open_one_liner").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(app.radio(key="aw_plan_view").value, "一句话路书")
            self.assertIn("一句话路书", list(app.radio(key="aw_plan_view").options))

            app.button(key="aw_close_one_liner").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(list(app.radio(key="aw_plan_view").options), ["Agent 连续规划", "表单规划"])
            self.assertEqual(app.radio(key="aw_plan_view").value, "Agent 连续规划")

    def test_my_trips_omits_legacy_split_header_for_new_user_and_prompts_when_legacy_data_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"ANIMEWAY_DATA_DIR": tmp}, clear=False
        ):
            app = AppTest.from_file("app.py", default_timeout=30).run()
            store = TravelogueStore(Path(tmp) / "private.sqlite3")
            token = store.new_identity()
            app.session_state["aw_identity_token"] = token
            app.session_state["aw_identity_ready"] = True
            app.session_state["aw_pending_tab"] = "trips"
            app.run()
            self.assertEqual(len(app.exception), 0)

            # New user with 0 legacy handbooks does NOT see the legacy notice or back-from-legacy button
            button_keys = {b.key for b in app.button if b.key}
            self.assertNotIn("aw_top_my_trips", button_keys)
            self.assertNotIn("aw_top_legacy_notice", button_keys)
            # Cross-device sync code button & secondary legacy button inside collapsed expander are wired
            self.assertIn("awp_mig_gen_code", button_keys)
            self.assertIn("aw_top_legacy", button_keys)

            # Secondary legacy entry still opens legacy view and returns cleanly
            app.button(key="aw_top_legacy").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(app.session_state["aw_my_view"], "legacy")
            self.assertTrue(any(b.key == "aw_secondary_trips" for b in app.button))
            app.button(key="aw_top_my_trips").click().run()
            self.assertEqual(len(app.exception), 0)
            self.assertEqual(app.session_state["aw_my_view"], "personal")

            # Seed one legacy handbook row directly in `trips` for this identity -> contextual notice appears!
            loc = load_pilot()["locations"][0]
            legacy_trip = {
                "id": "legacy-hb-1",
                "title": "旧版下北泽手册",
                "template_id": "route-shimokitazawa-first",
                "template_version": "1.0",
                "created_at": "2026-09-01T00:00:00+00:00",
                "updated_at": "2026-09-01T00:00:00+00:00",
                "revision": 1,
                "stops": [
                    {
                        "id": loc["id"],
                        "name": loc["name"],
                        "city": "东京都",
                        "lat": loc["lat"],
                        "lon": loc["lon"],
                        "source_url": loc.get("source_url", ""),
                        "legacy": False,
                        "required": True,
                        "reason": "经典点位",
                        "stay_min": 20,
                        "stay_max": 40,
                    }
                ],
                "source_reviewed_at": "",
                "unknowns": [],
                "connection_status": "unknown",
                "reference_notes": [],
            }
            with sqlite3.connect(store.path) as conn:
                owner = conn.execute("SELECT owner FROM identities").fetchone()[0]
                conn.execute(
                    "INSERT INTO trips(owner, trip_id, body) VALUES(?, ?, ?)",
                    (owner, legacy_trip["id"], json.dumps(legacy_trip, ensure_ascii=False)),
                )
            app.session_state["aw_pending_tab"] = "trips"
            app.run()
            self.assertEqual(len(app.exception), 0)
            self.assertTrue(any(b.key == "aw_top_legacy_notice" for b in app.button))


if __name__ == "__main__":
    unittest.main()
