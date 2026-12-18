"""Business-tool boundaries: real ownership, revisions and Trip invariants."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.agent_tools import ToolContext, ToolRegistry
from core.retrieval import HybridRetriever
from core.search import SearchService
from core.trip_store import TripStore
from trip_fixtures import CATALOG, plan_for


class AgentToolTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = TripStore(Path(self.temporary.name) / "private.sqlite3")
        self.token = self.store.new_identity()
        self.registry = ToolRegistry()
        self.context = ToolContext(catalog=CATALOG, store=self.store, token=self.token)

    def call(self, name, args, *, authorized=False, context=None):
        selected = context or self.context
        if authorized:
            selected = replace(selected, authorized_actions=frozenset({name}))
        return self.registry.execute(name, args, selected)

    def test_draft_preview_apply_save_and_reopen_use_same_business_record(self):
        draft = self.call("create_trip_draft", {"plan": plan_for("transit")}, authorized=True)
        self.assertTrue(draft.ok)
        ref = {"trip_id": draft.data["id"], "draft": True, "revision": 1}
        edits = {**ref, "operations": [{"kind": "stay", "date": "2026-10-01",
                                       "location_id": "c", "value": 15}]}
        preview = self.call("propose_trip_edits", edits)
        self.assertTrue(preview.ok)
        self.assertEqual(self.store.get_personal_draft(self.token, ref["trip_id"])["revision"], 1)
        changed = self.call("apply_trip_edits", edits, authorized=True)
        self.assertTrue(changed.ok)
        self.assertEqual(changed.data["plan"], preview.data["plan"])
        saved = self.call("save_trip", {**ref, "revision": 2}, authorized=True)
        self.assertTrue(saved.ok)
        self.assertEqual(saved.data["id"], ref["trip_id"])
        self.assertIsNone(self.store.get_personal_draft(self.token, ref["trip_id"]))
        reopened = self.call("get_trip", {"trip_id": ref["trip_id"]})
        self.assertEqual(reopened.data["plan"], saved.data["plan"])
        self.assertNotIn(self.token, reopened.model_dump_json())

    def test_private_tools_do_not_read_another_identity(self):
        trip = self.store.create_personal_trip(self.token, plan_for())
        other = replace(self.context, token=self.store.new_identity())
        for name in ("get_trip", "evaluate_trip"):
            result = self.call(name, {"trip_id": trip["id"]}, context=other)
            self.assertFalse(result.ok)
            self.assertEqual(result.error.code, "not_found")
            self.assertIsNone(result.data)
        self.assertEqual(self.call("list_trips", {}, context=other).data, {"trips": [], "drafts": []})
        invalid = self.call("list_trips", {}, context=replace(self.context, token="invalid"))
        self.assertEqual(invalid.error.code, "identity_required")

    def test_model_arguments_cannot_authorize_writes_or_supply_identity(self):
        result = self.call("create_trip_draft", {"plan": plan_for()})
        self.assertEqual(result.error.code, "action_not_authorized")
        for injected in ({"token": self.token}, {"owner": "someone"}, {"authorized_actions": ["create_trip_draft"]}):
            result = self.call("create_trip_draft", {"plan": plan_for(), **injected}, authorized=True)
            self.assertEqual(result.error.code, "invalid_input")
        self.assertEqual(self.store.list_personal_drafts(self.token), [])

    def test_stale_preview_cannot_overwrite_newer_plan(self):
        trip = self.store.create_personal_trip(self.token, plan_for())
        edits = {"trip_id": trip["id"], "revision": 1, "operations": [
            {"kind": "stay", "date": "2026-10-01", "location_id": "b", "value": 20}]}
        self.assertTrue(self.call("propose_trip_edits", edits).ok)
        self.store.edit_personal_trip(self.token, trip["id"], 1,
                                     {"kind": "stay", "date": "2026-10-01", "location_id": "b", "value": 30}, CATALOG)
        result = self.call("apply_trip_edits", edits, authorized=True)
        self.assertEqual(result.error.code, "version_conflict")
        self.assertEqual(self.store.get_personal_trip(self.token, trip["id"])["plan"]["days"][0]["stops"][0]["stay_min"], 30)

    def test_multi_operation_failure_is_atomic(self):
        trip = self.store.create_personal_trip(self.token, plan_for())
        result = self.call("apply_trip_edits", {"trip_id": trip["id"], "revision": 1, "operations": [
            {"kind": "stay", "date": "2026-10-01", "location_id": "b", "value": 15},
            {"kind": "remove", "date": "2026-10-01", "location_id": "missing"}]}, authorized=True)
        self.assertFalse(result.ok)
        self.assertEqual(self.store.get_personal_trip(self.token, trip["id"]), trip)

    def test_tools_preserve_locked_and_executed_stops(self):
        plan = plan_for()
        plan["days"][0]["stops"][0]["locked"] = True
        trip = self.store.create_personal_trip(self.token, plan)
        ref = {"trip_id": trip["id"], "revision": 1}
        result = self.call("propose_trip_edits", {**ref, "operations": [
            {"kind": "remove", "date": "2026-10-01", "location_id": "b"}]})
        self.assertFalse(result.ok)
        illegal = self.call("apply_trip_edits", {**ref, "operations": [
            {"kind": "lock", "date": "2026-10-01", "location_id": "b", "value": False}]}, authorized=True)
        self.assertEqual(illegal.error.code, "invalid_input")
        started = self.store.begin_personal_trip(self.token, trip["id"], 1, CATALOG)
        visited = self.store.record_personal_event(self.token, trip["id"], started["revision"],
                                                 "2026-10-01", "visit", 600, CATALOG)
        changed = self.call("apply_trip_edits", {"trip_id": trip["id"], "revision": visited["revision"],
            "operations": [{"kind": "stay", "date": "2026-10-01", "location_id": "c", "value": 15}]}, authorized=True)
        self.assertTrue(changed.ok)
        self.assertEqual(changed.data["events"], visited["events"])

    def test_transport_unknown_survives_tool_serialization(self):
        trip = self.store.create_personal_trip(self.token, plan_for("transit"))
        result = self.call("evaluate_trip", {"trip_id": trip["id"]})
        data = json.loads(result.model_dump_json())
        totals = data["data"]["evaluation"]["days"][0]["totals"]
        self.assertIsNone(totals["moving_min"])
        self.assertIsNone(totals["fare_jpy"])
        self.assertIn("transport_unknown", result.meta.unknowns)

    def test_new_draft_does_not_promote_discovery_only_place(self):
        plan = plan_for()
        plan["days"][0]["stops"][0]["location_id"] = "discovery-only"
        result = self.call("create_trip_draft", {"plan": plan}, authorized=True)
        self.assertEqual(result.error.code, "invalid_input")
        self.assertEqual(self.store.list_personal_drafts(self.token), [])

    def test_public_place_retains_source_and_unknown_access(self):
        catalog = deepcopy(CATALOG)
        catalog["version"] = "test-version"
        catalog["locations"][0]["source_ids"] = ["source"]
        catalog["locations"][0]["access"]["status"] = "unknown"
        catalog["sources"] = [{"id": "source", "url": "https://example.com/place"}]
        result = self.call("get_place", {"location_id": "a"}, context=ToolContext(catalog=catalog))
        self.assertTrue(result.ok)
        self.assertEqual(result.data["place"]["access"]["status"], "unknown")
        self.assertEqual(result.meta.source_refs, catalog["sources"])
        self.assertEqual(result.meta.catalog_version, "test-version")

    def test_tool_allowlist_and_strict_schema_reject_arbitrary_execution(self):
        result = self.call("execute_sql", {"sql": "SELECT 1"})
        self.assertEqual(result.error.code, "unknown_tool")
        result = self.call("search_works", {"query": "work", "limit": True})
        self.assertEqual(result.error.code, "invalid_input")
        definitions = self.registry.definitions()
        self.assertEqual(len(definitions), 21)
        for definition in definitions:
            parameters = definition["function"]["parameters"]
            self.assertFalse(parameters["additionalProperties"])
            self.assertNotIn("token", parameters["properties"])
            self.assertNotIn("authorized_actions", parameters["properties"])

    def test_public_search_and_scene_tools_work_without_identity_or_model(self):
        knowledge = [{"anime_id": 1, "meta": {"titles": {"cn": "测试作品", "jp": "テスト"}},
                      "spots": [{"id": "source-spot", "name": "东京神社", "city": "东京",
                                 "lat": 35.66, "lon": 139.70}]}]
        search = SearchService(knowledge, HybridRetriever(knowledge))
        context = ToolContext(catalog=CATALOG, search=search)
        with patch("requests.post", side_effect=AssertionError("public reads must be local")):
            work = self.call("search_works", {"query": "测试作品"}, context=context)
            spot = self.call("search_places", {"query": "东京神社"}, context=context)
            scenes = self.call("get_scenes", {"location_id": "a"}, context=context)
        self.assertTrue(work.ok)
        self.assertTrue(spot.ok)
        self.assertEqual(work.data[0]["id"], 1)
        self.assertGreater(len(spot.data), 0)
        self.assertEqual(work.meta.scope, "discovery")
        self.assertTrue(scenes.ok)
        self.assertEqual(scenes.data["scenes"], [])

    def test_failed_evaluation_leaves_no_partial_write(self):
        trip = self.store.create_personal_trip(self.token, plan_for())
        with patch("core.agent_tools.evaluate", side_effect=ValueError("invalid catalog")):
            result = self.call("create_trip_draft", {"plan": plan_for()}, authorized=True)
            self.assertFalse(result.ok)
        with patch("core.trip_ai.evaluate", side_effect=ValueError("invalid catalog")):
            result = self.call("apply_trip_edits", {"trip_id": trip["id"], "revision": 1,
                "operations": [{"kind": "stay", "date": "2026-10-01", "location_id": "b", "value": 15}]}, authorized=True)
            self.assertFalse(result.ok)
        self.assertEqual(self.store.list_personal_drafts(self.token), [])
        self.assertEqual(self.store.get_personal_trip(self.token, trip["id"]), trip)

    def test_indexed_source_id_resolves_curated_identity_without_promoting_other_work(self):
        catalog = deepcopy(CATALOG)
        catalog["locations"][0]["upstream"] = [{"anime_id": 1, "record_id": "source-spot"}]
        knowledge = [{"anime_id": number, "meta": {"titles": {"cn": f"作品{number}"}},
                      "spots": [{"id": "source-spot", "name": "东京神社", "city": "东京", "lat": 35.66, "lon": 139.70}]}
                     for number in (1, 2)]
        context = ToolContext(catalog=catalog, search=SearchService(knowledge, HybridRetriever(knowledge)))
        result = self.call("search_places", {"query": "东京神社"}, context=context)
        by_work = {row["anime_id"]: row for row in result.data}
        self.assertEqual(by_work[1]["id"], "a")
        self.assertTrue(by_work[1]["planning_eligible"])
        self.assertEqual(by_work[2]["id"], "source-spot")
        self.assertFalse(by_work[2]["planning_eligible"])
        place = self.call("get_place", {"location_id": by_work[1]["id"]}, context=context)
        self.assertTrue(place.ok)
        invalid = self.call("plan_trip", {"anime_ids": ["work"], "start_date": "2026-10-15",
                                            "must_ids": ["source-spot"]})
        self.assertEqual(invalid.error.code, "invalid_input")
