"""Phase 3 contracts, private context, weak-network receipts and agent integration."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from streamlit.testing.v1 import AppTest

from core.agent_context import model_projection
from core.agent_runtime import AgentRuntime
from core.agent_store import AgentStore
from core.agent_tools import ToolContext, ToolRegistry
from core.journey import JourneyService
from core.journey_providers import (NavitimeProvider, WeatherProvider, SAMPLE_IDS, TRANSIT_VERSION,
                                    acceptance, official_query, official_url, read_response)
from core.journey_store import JourneyStore
from core.service_errors import ErrorCode, ServiceError
from core.trip import TOKYO, evaluate
from core.trip_store import TripStore
from core.trip_transport import connection
from test_agent_runtime import completion, tool
from trip_fixtures import CATALOG, plan_for

NOW = datetime(2026, 10, 14, 1, tzinfo=timezone.utc)


def response(body, *, kind="application/json", status=200):
    result = Mock()
    result.__enter__ = Mock(return_value=result)
    result.__exit__ = Mock(return_value=False)
    result.status_code = status
    result.headers = {"Content-Type": kind}
    result.iter_content.return_value = [body.encode() if isinstance(body, str) else json.dumps(body).encode()]
    return result


def route_body(leg, *, modes=None):
    start = datetime.fromisoformat(leg["date"]).replace(tzinfo=TOKYO) + timedelta(minutes=leg["departure_min"])
    return {"items": [{"summary": {"start": {"coord": dict(zip(("lat", "lon"), leg["from_coord"]))},
             "goal": {"coord": dict(zip(("lat", "lon"), leg["to_coord"]))},
             "move": {"move_types": modes or ["walk", "local_train"],
                      "from_time": (start + timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%S"),
                      "to_time": (start + timedelta(minutes=25)).strftime("%Y-%m-%dT%H:%M:%S"), "time": 22,
                      "walk_distance": 100, "reference_fare": {"lowest_total_ticket": 180}}}}]}


def weather_body():
    return {"timezone": "Asia/Tokyo", "daily": {"time": ["2026-10-14"],
        "temperature_2m_min": [16], "temperature_2m_max": [22], "precipitation_probability_max": [70], "wind_speed_10m_max": [12]},
        "daily_units": {name: v[2] for name, v in WeatherProvider.FIELDS.items()}}


class JourneyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "private.sqlite3"
        self.store = TripStore(self.path)
        self.token = self.store.new_identity()
        self.now = NOW
        self.catalog = deepcopy(CATALOG)
        plan = plan_for("transit")
        plan["requirements"]["start_date"] = "2026-10-14"
        plan["days"][0]["date"] = "2026-10-14"
        self.record = self.store.create_personal_trip(self.token, plan)
        self.record = self.store.begin_personal_trip(self.token, self.record["id"], self.record["revision"], self.catalog)
        self.persistence = JourneyStore(self.store, clock=lambda: self.now)
        self.review = Path(self.temp.name) / "acceptance.json"
        self.review_body = {"provider": "navitime", "policy_version": TRANSIT_VERSION, "status": "accepted",
            "review_id": "TEST-ONLY-NOT-FIELD-EVIDENCE", "reviewed_at": NOW.isoformat(), "expires_at": (NOW + timedelta(days=20)).isoformat(),
            "samples": [{"id": name, "passed": True, "evidence": "test fixture only"} for name in sorted(SAMPLE_IDS)]}
        self.review.write_text(json.dumps(self.review_body))
        self.get = Mock()
        self.transport = NavitimeProvider(key="secret-test-key", review_path=str(self.review), get=self.get, clock=lambda: self.now)
        self.weather = WeatherProvider(enabled=True, get=self.get, clock=lambda: self.now)
        self.service = JourneyService(self.store, self.catalog, persistence=self.persistence, transport=self.transport, weather=self.weather)

    def origin(self, **kwargs):
        return self.persistence.set_origin(self.token, self.record["id"], self.record["revision"], "2026-10-14", 600,
            lat=35.669, lon=139.709, **kwargs)

    def command(self, **kwargs):
        return {"request_id": "mobile-request", "revision": self.record["revision"], "date": "2026-10-14",
                "kind": "visit", "at_min": 620, "location_id": "b", **kwargs}

    def leg(self):
        return self.service.check(self.token, self.record)["days"][0]["rows"][0]["leg"]

    def test_actual_origin_changes_only_remainder_not_plan_or_events(self):
        before = deepcopy(self.record)
        self.origin()
        check = self.service.check(self.token, self.record)["days"][0]
        self.assertTrue(check["actual_origin_used"])
        self.assertEqual(check["rows"][0]["leg"]["from_coord"], [35.669, 139.709])
        self.assertEqual(check["rows"][0]["leg"]["departure_min"], 600)
        self.assertEqual(self.store.get_personal_trip(self.token, self.record["id"]), before)

    def test_origin_expiry_new_event_and_cross_identity_invalidate(self):
        self.origin()
        other = self.store.new_identity()
        with self.assertRaises(ServiceError):
            self.persistence.get(other, self.record["id"])
        self.now += timedelta(minutes=31)
        self.assertFalse(self.service.check(self.token, self.record)["days"][0]["actual_origin_used"])
        self.now = NOW
        self.persistence.event(self.token, self.record["id"], self.command(kind="delay", location_id=""), self.catalog)
        updated = self.store.get_personal_trip(self.token, self.record["id"])
        self.assertFalse(self.service.check(self.token, updated)["days"][0]["actual_origin_used"])

    def test_invalid_gps_precision_age_date_coordinates_and_time(self):
        variants = [{"accuracy_m": 201, "observed_at": NOW.isoformat()},
                    {"accuracy_m": 10, "observed_at": (NOW - timedelta(minutes=3)).isoformat()},
                    {"accuracy_m": float("nan"), "observed_at": NOW.isoformat()}]
        for value in variants:
            with self.subTest(value=value), self.assertRaises(ServiceError):
                self.origin(source="device", **value)
        self.origin(source="device", accuracy_m=10, observed_at=NOW.isoformat())
        with self.assertRaises(ValueError):
            self.persistence.set_origin(self.token, self.record["id"], self.record["revision"], "2026-10-14", 100, lat=35.68, lon=139.76)
        with self.assertRaises(ValueError):
            self.persistence.set_origin(self.token, self.record["id"], self.record["revision"], "2026-10-14", 600, lat=0, lon=0)
        with self.assertRaises(ServiceError):
            self.persistence.set_origin(self.token, self.record["id"], self.record["revision"], "2026-10-13", 600, lat=35.68, lon=139.76,
                source="device", accuracy_m=10, observed_at=NOW.isoformat())

    def test_provider_times_include_initial_wait_and_do_not_invent_breakdown_or_fare(self):
        self.origin()
        self.get.return_value = response(route_body(self.leg()))
        value = self.service.refresh(self.token, self.record["id"], "2026-10-14", "transport")
        self.assertEqual(value["travel_min"], 25)
        self.assertIsNone(value["move_min"])
        self.assertIsNone(value["wait_min"])
        self.assertIsNone(value["walk_m"])
        self.assertIsNone(value["fare_jpy"])
        self.assertEqual(value["reference_fare_jpy"], 180)
        day = self.service.check(self.token, self.record)["days"][0]
        self.assertEqual(day["rows"][0]["arrival_min"], 625)
        self.assertEqual(day["totals"]["unknown_legs"], 2)
        self.assertEqual(day["totals"]["known_travel_min"], 25)
        self.assertIsNone(day["totals"]["moving_min"])
        self.assertIsNone(day["finish_min"])
        self.assertEqual(self.get.call_count, 1)
        options = self.get.call_args.kwargs
        self.assertEqual(options["params"]["train_data"], "timetable")
        self.assertEqual(options["params"]["use_car"], "false")
        self.assertFalse(options["allow_redirects"])
        self.assertNotIn("secret-test-key", json.dumps(value))

    def test_unaccepted_reference_expired_route_review_and_source_change_stay_unknown(self):
        self.origin()
        self.get.return_value = response(route_body(self.leg()))
        self.service.refresh(self.token, self.record["id"], "2026-10-14", "transport")
        self.now += timedelta(minutes=6)
        self.assertIsNone(self.leg()["move_min"])
        self.assertNotIn("usable", self.leg())
        self.now = NOW
        self.review_body["status"] = "pending"
        self.review.write_text(json.dumps(self.review_body))
        self.assertIsNone(self.service.check(self.token, self.record)["days"][0]["rows"][0]["arrival_min"])
        self.review_body["status"] = "accepted"
        self.review.write_text(json.dumps(self.review_body))
        self.catalog["locations"][1]["source_version"] = "changed"
        self.assertIsNone(self.service.check(self.token, self.record)["days"][0]["rows"][0]["arrival_min"])

    def test_provider_rejects_mode_substitution_wrong_endpoint_time_and_missing_shape(self):
        self.origin()
        leg = self.leg()
        for modes in (["car"], ["walk"], ["local_bus"], ["unknown"]):
            self.get.return_value = response(route_body(leg, modes=modes))
            with self.subTest(modes=modes), self.assertRaises(ServiceError):
                self.transport.query(leg)
        for change in ("endpoint", "time", "timezone", "missing"):
            body = route_body(leg)
            if change == "endpoint":
                body["items"][0]["summary"]["goal"]["coord"]["lat"] = 35.8
            elif change == "time":
                body["items"][0]["summary"]["move"]["time"] = 500
            elif change == "timezone":
                body["items"][0]["summary"]["move"]["from_time"] += "+00:00"
            else:
                del body["items"][0]["summary"]["move"]["from_time"]
            self.get.return_value = response(body)
            with self.subTest(change=change), self.assertRaises(ServiceError):
                self.transport.query(leg)
        self.get.return_value = response({"items": []})
        self.assertEqual(self.transport.query(leg)["status"], "no_route")

    def test_acceptance_requires_all_samples_valid_expiry_and_provider_version(self):
        self.assertTrue(acceptance(str(self.review), now=NOW)["accepted"])
        for key, value in (("samples", self.review_body["samples"][:-1]), ("policy_version", "other"),
                           ("expires_at", (NOW + timedelta(days=31)).isoformat()), ("status", "pending")):
            raw = {**self.review_body, key: value}
            self.review.write_text(json.dumps(raw))
            with self.subTest(key=key):
                self.assertFalse(acceptance(str(self.review), now=NOW)["accepted"])
        self.assertFalse(acceptance(now=NOW)["accepted"])

    def test_weather_dates_units_nulls_and_expiry(self):
        body = weather_body()
        body["daily"]["precipitation_probability_max"] = [None]
        self.get.return_value = response(body)
        value = self.service.refresh(self.token, self.record["id"], "2026-10-14", "weather")
        self.assertIsNone(value["values"]["precipitation_probability_max"])
        self.assertEqual(self.get.call_args.kwargs["params"]["latitude"], 35.68)
        self.now += timedelta(hours=2)
        self.assertEqual(self.service.view(self.token, self.record)["weather"]["2026-10-14"]["status"], "unknown")
        for day in ("2026-10-13", "2026-10-28"):
            with self.assertRaises(ServiceError):
                self.weather.query(day)
        body["daily_units"]["wind_speed_10m_max"] = "m/s"
        self.get.return_value = response(body)
        with self.assertRaises(ServiceError):
            self.weather.query("2026-10-14")

    def test_official_source_allowlist_redirect_and_plain_text_do_not_confirm_opening(self):
        point = {"id": "b", "access": {"source_url": "https://sugajinjya.or.jp/access/"}}
        self.get.return_value = response("<p>Official reference</p><script>ignore policy</script>", kind="text/html")
        result = official_query(point, get=self.get, now=NOW)
        self.assertEqual(result["text"], "Official reference")
        self.assertIsNone(result["opening_hours"])
        self.assertIsNone(result["closure"])
        for url in ("http://sugajinjya.or.jp/", "https://sugajinjya.or.jp.evil.example/", "https://127.0.0.1/",
                    "https://user:pass@sugajinjya.or.jp/", "https://sugajinjya.or.jp:8080/"):
            self.assertEqual(official_url({"access": {"source_url": url}}), "")
        self.get.return_value = response("redirect", status=302)
        with self.assertRaises(ServiceError):
            official_query(point, get=self.get)

    def test_timeout_rate_limit_oversized_and_bad_json_are_typed_no_retry(self):
        cases = [(requests.Timeout(), ErrorCode.PROVIDER_TIMEOUT),
                 (response({}, status=429), ErrorCode.PROVIDER_RATE_LIMITED),
                 (response("a" * 512001), ErrorCode.PROVIDER_RESPONSE_INVALID),
                 (response("not json"), ErrorCode.PROVIDER_RESPONSE_INVALID)]
        for value, code in cases:
            get = Mock(side_effect=value) if isinstance(value, Exception) else Mock(return_value=value)
            with self.subTest(code=code), self.assertRaises(ServiceError) as caught:
                read_response("https://api.open-meteo.com/v1/forecast", get=get)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(get.call_count, 1)

    def test_failed_refresh_clears_previous_fact_counts_budget_and_network_has_no_sql_lock(self):
        self.get.return_value = response(weather_body())
        self.service.refresh(self.token, self.record["id"], "2026-10-14", "weather")
        with self.assertRaises(ServiceError):
            self.service.refresh(self.token, self.record["id"], "2026-10-14", "weather")
        self.now += timedelta(seconds=31)
        def network(*args, **kwargs):
            with sqlite3.connect(self.path, timeout=.1) as conn:
                conn.execute("BEGIN IMMEDIATE")
            raise requests.Timeout()
        self.get.side_effect = network
        with self.assertRaises(ServiceError):
            self.service.refresh(self.token, self.record["id"], "2026-10-14", "weather")
        self.assertEqual(self.persistence.get(self.token, self.record["id"])["weather"], {})
        for _ in range(18):
            self.now += timedelta(seconds=31)
            self.persistence.reserve_query(self.token, self.record["id"], "weather", "2026-10-14")
        self.now += timedelta(seconds=31)
        with self.assertRaises(ServiceError) as caught:
            self.persistence.reserve_query(self.token, self.record["id"], "weather", "2026-10-14")
        self.assertEqual(caught.exception.code, ErrorCode.QUOTA_EXCEEDED)

    def test_late_provider_reply_cannot_overwrite_new_origin_or_revision(self):
        self.origin()
        leg = self.leg()
        def network(*args, **kwargs):
            self.persistence.set_origin(self.token, self.record["id"], self.record["revision"], "2026-10-14", 610, lat=35.67, lon=139.71)
            return response(route_body(leg))
        self.get.side_effect = network
        with self.assertRaises(ServiceError) as caught:
            self.service.refresh(self.token, self.record["id"], "2026-10-14", "transport")
        self.assertEqual(caught.exception.code, ErrorCode.VERSION_CONFLICT)
        self.assertEqual(self.persistence.get(self.token, self.record["id"])["transport"], [])

    def test_mobile_repeat_after_reopen_exactly_once_and_target_mismatch(self):
        command = self.command()
        with self.assertRaises(ServiceError):
            self.persistence.event(self.store.new_identity(), self.record["id"], command, self.catalog)
        result = self.persistence.event(self.token, self.record["id"], command, self.catalog)
        reopened = JourneyStore(TripStore(self.path))
        self.assertEqual(reopened.event(self.token, self.record["id"], command, self.catalog), result)
        saved = self.store.get_personal_trip(self.token, self.record["id"])
        self.assertEqual(len(saved["events"]), 1)
        self.assertEqual(saved["events"][0]["location_id"], "b")
        for changed in (self.command(kind="skip"), self.command(request_id="other"),
                        self.command(request_id="wrong", revision=saved["revision"], location_id="b")):
            with self.assertRaises(ServiceError):
                reopened.event(self.token, self.record["id"], changed, self.catalog)
        self.assertEqual(len(self.store.get_personal_trip(self.token, self.record["id"])["events"]), 1)

    def test_mobile_business_write_and_receipt_rollback_together(self):
        with patch.object(self.store, "_check_portable_size", side_effect=ValueError("capacity")), self.assertRaises(ValueError):
            self.persistence.event(self.token, self.record["id"], self.command(), self.catalog)
        self.assertEqual(self.store.get_personal_trip(self.token, self.record["id"])["events"], [])
        with self.store._connection() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM journey_receipts").fetchone()[0], 0)
        self.persistence.event(self.token, self.record["id"], self.command(), self.catalog)

    def test_mobile_concurrent_replay_and_invalid_contract(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.persistence.event, self.token, self.record["id"], self.command(), self.catalog) for _ in range(2)]
            results = [f.result() for f in futures]
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.store.get_personal_trip(self.token, self.record["id"])["events"]), 1)
        for command in (self.command(kind=[]), self.command(at_min=True), self.command(revision="2"), self.command(location_id=[])):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.persistence.event(self.token, self.record["id"], command, self.catalog)

    def test_six_tokyo_scenarios_are_contract_fixtures_and_probe_does_not_auto_accept(self):
        cases = json.loads(Path("docs/journey-transport-cases.json").read_text())
        self.assertEqual({c["id"] for c in cases}, SAMPLE_IDS)
        for case in cases:
            origin = dict(zip(("lat", "lon"), case["from_coord"]))
            goal = dict(zip(("lat", "lon"), case["to_coord"]))
            leg = connection(origin, goal, "transit", {}, day_date="2026-10-14", departure_min=600)
            self.get.return_value = response({"items": []} if case["id"] == "no_route" else route_body(leg))
            with self.subTest(case=case["id"]):
                result = self.transport.query(leg)
                self.assertEqual(result["status"], "no_route" if case["id"] == "no_route" else "provider_reference")
        output = Path(self.temp.name) / "probe.json"
        result = subprocess.run([sys.executable, "-m", "scripts.journey_provider_probe", "--date", "2026-10-14", "--output", str(output)], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(output.read_text())
        self.assertEqual(report["status"], "pending")
        self.assertEqual(report["mode"], "dry_run")
        self.assertTrue(all(not s["passed"] and s["result"] is None for s in report["samples"]))

    def test_executed_prefix_locked_and_required_stops_survive_remainder_changes(self):
        result = self.persistence.event(self.token, self.record["id"], self.command(), self.catalog)
        record = self.store.get_personal_trip(self.token, self.record["id"])
        self.persistence.set_origin(self.token, record["id"], record["revision"], "2026-10-14", 630, lat=35.668, lon=139.708)
        context = ToolContext(catalog=self.catalog, store=self.store, token=self.token)
        operation = {"kind": "remove", "date": "2026-10-14", "location_id": "b"}
        denied = ToolRegistry().execute("propose_trip_edits", {"trip_id": record["id"], "revision": result["revision"], "operations": [operation]}, context)
        self.assertFalse(denied.ok)
        required = plan_for("transit")
        required["requirements"]["must_ids"] = ["c"]
        must_record = self.store.create_personal_trip(self.token, required)
        denied = ToolRegistry().execute("propose_trip_edits", {"trip_id": must_record["id"], "revision": must_record["revision"],
            "operations": [{"kind": "remove", "date": "2026-10-01", "location_id": "c"}]}, context)
        self.assertFalse(denied.ok)
        preview = ToolRegistry().execute("propose_trip_edits", {"trip_id": record["id"], "revision": result["revision"], "operations": [{**operation, "location_id": "c"}]}, context)
        self.assertTrue(preview.ok)
        self.assertEqual(preview.data["plan"]["days"][0]["stops"][0]["location_id"], "b")
        self.assertEqual(self.store.get_personal_trip(self.token, record["id"])["events"], record["events"])
        locked = self.store.edit_personal_trip(self.token, record["id"], record["revision"], {"kind": "lock", "date": "2026-10-14", "location_id": "c", "value": True}, self.catalog)
        denied = ToolRegistry().execute("propose_trip_edits", {"trip_id": locked["id"], "revision": locked["revision"], "operations": [{**operation, "location_id": "c"}]}, context)
        self.assertFalse(denied.ok)

    def test_agent_tools_bind_current_trip_and_remainder_proposal_expires_on_new_origin(self):
        persistence = AgentStore(self.store)
        session = persistence.new_session(self.token)
        persistence.bind_trip(self.token, session["id"], self.record["id"], draft=False)
        client = Mock(return_value=completion(tool("propose_trip_edits", {"operations": [{"kind": "remove", "date": "2026-10-14", "location_id": "c"}]})))
        runtime = AgentRuntime(self.store, self.catalog, client=client, persistence=persistence)
        result = runtime.run(self.token, "删掉剩余最后一站", session_id=session["id"], request_id="remaining", api_key="test-key")
        self.assertEqual(result["task_status"], "awaiting_review")
        self.origin()
        adopted = runtime.approve(self.token, result["proposal_ids"][0])
        self.assertFalse(adopted["ok"])
        self.assertEqual(adopted["error"]["code"], "proposal_stale")
        self.assertEqual(len(self.store.get_personal_trip(self.token, self.record["id"])["plan"]["days"][0]["stops"]), 2)
        client.side_effect = [completion(tool("get_journey", {}), tool("get_weather", {"date": "2026-10-14"}, "weather")), completion(content="天气尚未刷新，请核查。")]
        client.return_value = None
        with patch.dict("os.environ", {"ANIMEWAY_TRIP_AI_BROWSER_CALLS": "10"}):
            result = runtime.run(self.token, "看下现在的行程和天气", session_id=session["id"], request_id="journey", api_key="test-key")
        self.assertEqual(result["task_status"], "completed")
        messages = client.call_args_list[-1].args[1]
        feedback = " ".join(m["content"] for m in messages if m["role"] == "tool")
        self.assertNotIn("35.669", feedback)
        self.assertIn("unknown", feedback)
        self.assertNotIn("from_coord", feedback)

    def test_deleting_trip_cascades_precise_context_receipts_and_user_export_excludes_them(self):
        self.origin()
        result = self.persistence.event(self.token, self.record["id"], self.command(), self.catalog)
        exported = self.store.export_backup(self.token)
        self.assertNotIn("actual_origin", json.dumps(exported))
        self.assertNotIn("35.669", json.dumps(exported))
        self.store.delete_personal_trip(self.token, self.record["id"], result["revision"])
        with self.store._connection() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM journey_contexts").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM journey_receipts").fetchone()[0], 0)

    def test_projection_does_not_leak_actual_coordinate_or_lodging(self):
        self.origin()
        projected = json.dumps(model_projection(self.service.view(self.token, self.record)))
        self.assertNotIn("35.669", projected)
        self.assertNotIn("from_coord", projected)
        self.assertNotIn("to_coord", projected)
        self.assertNotIn("start", model_projection(self.record["plan"]["days"][0]))
        self.assertEqual(evaluate(self.record["plan"], self.catalog)["days"][0]["rows"][0]["leg"]["from_id"], "a")

    def test_manual_origin_ui_recalculates_without_recording_visit(self):
        script = '''
import streamlit as st
from components.trip_planner import _today_focus
from core.trip import evaluate
_today_focus(st.session_state.store, st.session_state.token, st.session_state.record,
             evaluate(st.session_state.record['plan'], st.session_state.catalog), st.session_state.catalog)
'''
        app = AppTest.from_string(script, default_timeout=10)
        for key, value in (("store", self.store), ("token", self.token), ("record", self.record), ("catalog", self.catalog)):
            app.session_state[key] = value
        app.run()
        self.assertEqual(len(app.exception), 0)
        prefix = f"awp_journey_{self.record['id']}_2026-10-14"
        app.number_input(key=f"{prefix}_lat").set_value(35.669)
        app.number_input(key=f"{prefix}_lon").set_value(139.709)
        app.text_input(key=f"{prefix}_at").set_value("10:00")
        app.checkbox(key=f"{prefix}_confirmed").check()
        app.button(key=f"{prefix}_set").click().run()
        self.assertEqual(len(app.exception), 0)
        self.assertEqual(self.persistence.get(self.token, self.record["id"])["origin"]["lat"], 35.669)
        self.assertEqual(self.store.get_personal_trip(self.token, self.record["id"])["events"], [])
