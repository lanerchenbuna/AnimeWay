"""After-trip evidence, private drafts, publication and continuous agent lifecycle."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta, datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from streamlit.testing.v1 import AppTest

from core.after_trip import AfterTripService
from core.agent_context import initial_messages, model_projection
from core.agent_runtime import AgentRuntime
from core.agent_store import AgentStore
from core.agent_tools import ToolContext, ToolRegistry
from core.journal import today
from core.journal_store import JournalStore
from core.service_errors import ServiceError
from core.travelogue_store import TravelogueStore
from core.trip import empty_plan, new_requirements, stop_spec
from core.trip_store import TripStore
from test_agent_runtime import completion, tool, Crash
from trip_fixtures import CATALOG, plan_for


def image_bytes(color="purple"):
    output = BytesIO()
    exif = Image.Exif()
    exif[306] = "2025:09:08 12:30:00"
    Image.new("RGB", (24, 24), color).save(output, format="JPEG", exif=exif)
    return output.getvalue()


class AfterTripTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "private.sqlite3"
        self.store = TravelogueStore(self.path)
        self.token = self.store.new_identity()
        self.catalog = deepcopy(CATALOG)
        self.catalog["destinations"] = [{"id": "tokyo", "parent_id": None}]
        self.catalog["scenes"] = [{"id": "scene-b", "title": "已有场景", "location_id": "b", "source_url": "https://example.org/source", "media": {"display_allowed": False}}]
        self.record = self.store.create_personal_trip(self.token, plan_for())
        self.record = self.store.begin_personal_trip(self.token, self.record["id"], self.record["revision"], self.catalog)
        self.record = self.store.record_personal_event(self.token, self.record["id"], self.record["revision"], "2026-10-01", "visit", 600, self.catalog)
        self.record = self.store.record_personal_event(self.token, self.record["id"], self.record["revision"], "2026-10-01", "skip", 650, self.catalog)
        self.record = self.store.record_personal_event(self.token, self.record["id"], self.record["revision"], "2026-10-01", "end_trip", 700, self.catalog)
        self.service = AfterTripService(self.store, self.catalog)
        self.persistence = AgentStore(self.store)
        self.session = self.persistence.new_session(self.token)
        self.persistence.bind_trip(self.token, self.session["id"], self.record["id"], draft=False)
        self.client = Mock()
        self.runtime = AgentRuntime(self.store, self.catalog, persistence=self.persistence, client=self.client)
        self.policy = patch.dict("os.environ", {"ANIMEWAY_TRIP_AI_BROWSER_CALLS": "30", "ANIMEWAY_TRIP_AI_DAILY_CALLS": "100"})
        self.policy.start()
        self.addCleanup(self.policy.stop)

    def run_command(self, query="整理这次巡礼的游记", request_id="after-command", key=""):
        return self.runtime.run(self.token, query, session_id=self.session["id"], request_id=request_id, api_key=key)

    def draft(self):
        preview = self.service.preview(self.token, self.record["id"], self.record["revision"])
        return self.store.create_travelogue(self.token, preview, self.catalog)

    def entry(self, **kwargs):
        self.store.import_visits(self.token, self.record["id"], self.catalog)
        entry = next(e for e in self.store.entries(self.token) if e["trip_id"] == self.record["id"])
        if kwargs:
            entry = self.store.save_entry(self.token, location_id=entry["location_id"], visited_on=entry["date"], confirmed=kwargs.pop("confirmed", True),
                entry_id=entry["id"], revision=entry["revision"], catalog=self.catalog, **kwargs)
        return entry

    def publish(self, item, *, photos=None, request_id="publication"):
        preview = self.store.preview_travelogue_share(self.token, item["id"], item["revision"], self.catalog, photo_ids=photos)
        result = self.store.publish_travelogue(self.token, item["id"], item["revision"], preview, self.catalog, request_id=request_id)
        return result, preview

    def test_only_confirmed_past_visits_enter_prose_no_planned_stay_or_skipped_site(self):
        facts = self.service.facts(self.token, self.record["id"])
        self.assertEqual(facts["counts"]["confirmed"], 1)
        self.assertEqual(facts["counts"]["skip"], 1)
        self.assertEqual(facts["counts"]["planned"], 2)
        preview = self.service.preview(self.token, self.record["id"], self.record["revision"])
        self.assertEqual([b["location_id"] for b in preview["blocks"]], ["b"])
        self.assertIsNone(preview["blocks"][0]["stay_min"])
        self.assertNotIn("分钟", preview["text"])
        self.assertNotIn("C", preview["text"])
        self.assertNotIn("天气", preview["text"])
        self.assertEqual(self.store.entries(self.token), [], "read and prose preview do not import footprints")

    def test_future_event_and_plan_only_trip_cannot_generate_a_travelogue(self):
        date = (today() + timedelta(days=10)).isoformat()
        plan = empty_plan(new_requirements(date, 1, anime_ids=["work"]))
        plan["days"][0]["stops"] = [stop_spec("b")]
        future = self.store.create_personal_trip(self.token, plan)
        future = self.store.begin_personal_trip(self.token, future["id"], future["revision"], self.catalog)
        future = self.store.record_personal_event(self.token, future["id"], future["revision"], date, "visit", 600, self.catalog)
        self.assertEqual(self.service.facts(self.token, future["id"])["evidence"], [])
        with self.assertRaises(ServiceError):
            self.service.preview(self.token, future["id"], future["revision"])
        plan_only = self.store.create_personal_trip(self.token, plan_for())
        with self.assertRaises(ServiceError):
            self.service.preview(self.token, plan_only["id"], plan_only["revision"])

    def test_journal_revocation_and_deletion_override_event_without_erasing_archived_event(self):
        entry = self.entry(confirmed=False)
        self.assertEqual(self.service.facts(self.token, self.record["id"])["evidence"], [])
        self.assertEqual(self.store.get_personal_trip(self.token, self.record["id"])["events"][0]["kind"], "visit")
        self.store.delete_entry(self.token, entry["id"], entry["revision"])
        self.assertEqual(self.store.import_visits(self.token, self.record["id"], self.catalog), 0)
        self.assertEqual(self.service.facts(self.token, self.record["id"])["evidence"], [])
        self.assertEqual(self.store.get_personal_trip(self.token, self.record["id"])["events"], self.record["events"])

    def test_manual_actual_stay_is_used_but_private_note_and_short_text_are_excluded(self):
        self.entry(stay_min=18, note="private hotel room", short_text="unreviewed creative story")
        preview = self.service.preview(self.token, self.record["id"], self.record["revision"])
        self.assertIn("18 分钟", preview["text"])
        self.assertNotIn("private hotel", json.dumps(preview))
        self.assertNotIn("creative story", json.dumps(preview))

    def test_selection_and_content_injection_cannot_create_new_facts(self):
        preview = self.service.preview(self.token, self.record["id"], self.record["revision"])
        for selection in (["made-up-fact"], [preview["evidence_ids"][0]] * 2):
            with self.assertRaises(ServiceError):
                self.service.preview(self.token, self.record["id"], self.record["revision"], selection)
        tampered = deepcopy(preview)
        tampered["text"] = "我还去了 C，晴天，花了 100 日元。"
        with self.assertRaises(ServiceError):
            self.store.create_travelogue(self.token, tampered, self.catalog)
        self.assertEqual(self.store.travelogues(self.token, self.record["id"]), [])

    def test_no_key_proposal_adoption_replay_reopen_and_binding_keep_same_trip(self):
        result = self.run_command()
        self.assertEqual(result["task_status"], "awaiting_review")
        self.assertEqual(result["progress"]["model_calls"], 0)
        proposal = result["proposal_ids"][0]
        adopted = self.runtime.approve(self.token, proposal)
        duplicate = self.runtime.approve(self.token, proposal)
        self.assertTrue(adopted["ok"])
        self.assertEqual(adopted, duplicate)
        self.assertEqual(self.persistence.session(self.token, self.session["id"])["active_trip"], {"id": self.record["id"], "draft": False})
        self.assertEqual(len(TravelogueStore(self.path).travelogues(self.token, self.record["id"])), 1)
        self.assertEqual(self.store.ai_usage(self.token)["calls"], 0)
        self.client.assert_not_called()
        self.assertEqual(self.store.shares(self.token), [])
        self.assertEqual(self.run_command()["task_id"], result["task_id"])

    def test_no_key_recap_and_empty_evidence_return_without_model_or_false_success(self):
        result = self.run_command("回顾这次巡礼")
        self.assertEqual(result["task_status"], "completed")
        self.assertIn("确认到访 1", result["response"])
        plan = self.store.create_personal_trip(self.token, plan_for())
        self.persistence.bind_trip(self.token, self.session["id"], plan["id"], draft=False)
        result = self.run_command(request_id="empty")
        self.assertEqual(result["task_status"], "blocked")
        self.assertEqual(result["error"]["code"], "invalid_input")
        self.assertEqual(self.store.ai_usage(self.token)["calls"], 0)

    def test_confirmation_chat_saves_private_artifact_once_without_rebinding_to_artifact(self):
        result = self.run_command()
        confirmed = self.run_command("确认", "confirmation")
        self.assertIn("私人游记", confirmed["response"])
        self.assertEqual(self.run_command("确认", "confirmation"), confirmed)
        self.assertEqual(len(self.store.travelogues(self.token, self.record["id"])), 1)
        self.assertNotEqual(result["task_id"], confirmed["task_id"])

    def test_pending_proposal_invalidates_when_footprint_revision_or_catalog_changes(self):
        for cause in ("journal", "catalog"):
            result = self.run_command(request_id="proposal-" + cause)
            if cause == "journal":
                self.entry(stay_min=12)
            else:
                self.catalog["locations"][1]["name"] = "Updated B"
            adopted = self.runtime.approve(self.token, result["proposal_ids"][0])
            self.assertFalse(adopted["ok"])
            self.assertEqual(adopted["error"]["code"], "proposal_stale")
        self.assertEqual(self.store.travelogues(self.token, self.record["id"]), [])

    def test_approval_and_artifact_roll_back_together_on_failed_storage(self):
        result = self.run_command()
        with patch.object(self.store, "_write_draft", side_effect=ValueError("capacity")):
            adopted = self.runtime.approve(self.token, result["proposal_ids"][0])
        self.assertFalse(adopted["ok"])
        self.assertEqual(self.store.travelogues(self.token, self.record["id"]), [])
        # A failed confirmation is retained as a receipt; generating afresh permits retry.
        result = self.run_command(request_id="fresh-after-capacity")
        self.assertTrue(self.runtime.approve(self.token, result["proposal_ids"][0])["ok"])

    def test_checkpoint_resume_after_local_tool_commit_reuses_same_proposal(self):
        current = datetime.now(timezone.utc)
        self.persistence.clock = lambda: current
        original = self.persistence.finish
        with patch.object(self.persistence, "finish", side_effect=Crash()), self.assertRaises(Crash):
            self.run_command()
        task = self.persistence.find_request(self.token, self.session["id"], "after-command", "整理这次巡礼的游记")
        current += timedelta(seconds=61)
        self.persistence.finish = original
        resumed = self.runtime.resume(self.token, task["id"], api_key="")
        self.assertEqual(resumed["task_status"], "awaiting_review")
        self.assertEqual(len(resumed["proposal_ids"]), 1)
        self.assertEqual(resumed["progress"]["tool_calls"], 1)
        self.client.assert_not_called()

    def test_tool_schema_and_model_cannot_write_publish_or_redirect_history(self):
        registry = ToolRegistry()
        context = ToolContext(catalog=self.catalog, store=self.store, token=self.token)
        preview = self.service.preview(self.token, self.record["id"], self.record["revision"])
        self.assertFalse(registry.execute("save_travelogue", {"preview": preview}, context).ok)
        self.assertFalse(registry.execute("propose_travelogue", {"trip_id": self.record["id"], "revision": self.record["revision"], "text": "fake"}, context).ok)
        for name, args in (("save_travelogue", {"preview": preview}), ("publish_travelogue", {}), ("get_trip_history", {"trip_id": "another"})):
            self.client.side_effect = [completion(tool(name, args)), completion(content="该动作未执行。")]
            result = self.run_command("根据工具检查", "model-" + name, "test-key")
            self.assertEqual(result["task_status"], "completed")
        self.assertEqual(self.store.travelogues(self.token, self.record["id"]), [])
        self.assertEqual(self.store.shares(self.token), [])

    def test_native_fact_lookup_then_selection_generates_server_text_not_model_prose(self):
        fact_id = self.service.facts(self.token, self.record["id"])["evidence"][0]["id"]
        self.client.side_effect = [completion(tool("get_trip_history", {})), completion(tool("propose_travelogue", {"evidence_ids": [fact_id]}))]
        result = self.run_command("只写我确认去过的地方", "native-prose", "test-key")
        self.assertEqual(result["task_status"], "awaiting_review")
        proposal = next(p for p in self.persistence.proposals(self.token, self.session["id"]) if p["id"] == result["proposal_ids"][0])
        self.assertEqual(proposal["preview"]["text"], "2026-10-01：我确认到访了B。")

    def test_history_and_media_projection_exclude_notes_photos_reflections_and_lodging(self):
        entry = self.entry(note="hotel room 88", short_text="private prose")
        photo = self.store.save_photo(self.token, entry["id"], image_bytes(), taken_on="2026-10-01", rights="private_only", scope="private", scene_id="scene-b", caption="private caption", catalog=self.catalog)
        result = self.service.media(self.token, self.record["id"])
        self.assertEqual(result["locations"][0]["photo_count"], 1)
        text = json.dumps(model_projection(result))
        for value in ("private caption", photo["id"], "image", "hotel room", "private prose"):
            self.assertNotIn(value, text)
        item = self.draft()
        self.store.edit_travelogue(self.token, item["id"], 1, title="private title", reflection="secret reflection")
        task = self.persistence.begin_task(self.token, self.session["id"], "context", "请回顾", budget={})
        messages = initial_messages(self.persistence.session(self.token, self.session["id"]), task, self.catalog, self.store, self.token)
        context = json.dumps(messages)
        self.assertNotIn("secret reflection", context)
        self.assertNotIn("hotel room", context)
        self.assertIn("confirmed_history", context)

    def test_explicit_public_preview_contains_only_visited_sites_and_no_private_fields(self):
        item = self.draft()
        item = self.store.edit_travelogue(self.token, item["id"], 1, title="My trip", reflection="private hotel and feelings")
        result, preview = self.publish(item)
        public = JournalStore(self.path).public_share(result["share_id"], self.catalog)
        self.assertEqual(public["kind"], "travelogue")
        self.assertEqual([s["location_id"] for d in public["days"] for s in d["stops"]], ["b"])
        self.assertIsNone(public["days"][0]["stops"][0]["stay_min"])
        text = json.dumps(public)
        for value in ("2026-10-01", self.record["id"], item["id"], "private hotel", "600", "basis_hash", "photo_checks"):
            self.assertNotIn(value, text)
        self.assertNotIn("private hotel", json.dumps(preview))

    def test_publication_replay_is_once_and_does_not_reactivate_a_revoked_share(self):
        item = self.draft()
        result, preview = self.publish(item)
        replay = self.store.publish_travelogue(self.token, item["id"], item["revision"], preview, self.catalog, request_id="publication")
        self.assertEqual(result, replay)
        self.assertEqual(len(self.store.shares(self.token)), 1)
        self.store.revoke_share(self.token, result["share_id"])
        self.assertIsNone(self.store.public_share(result["share_id"], self.catalog))
        self.assertEqual(self.store.publish_travelogue(self.token, item["id"], item["revision"], preview, self.catalog, request_id="publication"), result)
        self.assertIsNone(self.store.public_share(result["share_id"], self.catalog))
        with self.assertRaises(ServiceError):
            self.store.publish_travelogue(self.token, item["id"], item["revision"], {**preview, "title": "changed"}, self.catalog, request_id="publication")

    def test_concurrent_publication_and_base_trip_adapter_use_same_atomic_receipt(self):
        service = AfterTripService(TripStore(self.path), self.catalog)
        item = service.store.create_travelogue(self.token, service.preview(self.token, self.record["id"], self.record["revision"]), self.catalog)
        preview = service.store.preview_travelogue_share(self.token, item["id"], 1, self.catalog)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(service.store.publish_travelogue, self.token, item["id"], 1, preview, self.catalog, request_id="concurrent") for _ in range(2)]
            results = [f.result() for f in futures]
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.store.shares(self.token)), 1)

    def test_runtime_can_atomically_adopt_using_original_journal_or_trip_store(self):
        for store_type in (JournalStore, TripStore):
            store = store_type(self.path)
            persistence = AgentStore(store)
            session = persistence.new_session(self.token)
            persistence.bind_trip(self.token, session["id"], self.record["id"], draft=False)
            runtime = AgentRuntime(store, self.catalog, persistence=persistence)
            result = runtime.run(self.token, "整理游记", session_id=session["id"], request_id="wrapper", api_key="")
            self.assertEqual(result["task_status"], "awaiting_review")
            self.assertTrue(runtime.approve(self.token, result["proposal_ids"][0])["ok"])

    def test_same_conversation_plan_save_visit_recap_prose_and_new_plan_without_fabricated_visits(self):
        session = self.persistence.new_session(self.token)
        self.client.return_value = completion(tool("plan_trip", {"anime_ids": ["work"], "start_date": "2026-10-01", "day_count": 1}))
        result = self.runtime.run(self.token, "规划 10 月 1 日巡礼", session_id=session["id"], request_id="full-plan", api_key="test-key")
        adopted = self.runtime.approve(self.token, result["proposal_ids"][0])
        trip_id = adopted["data"]["id"]
        saved = self.runtime.run(self.token, "保存这份行程", session_id=session["id"], request_id="full-save", api_key="")
        self.assertEqual(saved["active_trip"]["id"], trip_id)
        trip = self.store.get_personal_trip(self.token, trip_id)
        trip = self.store.begin_personal_trip(self.token, trip_id, trip["revision"], self.catalog)
        trip = self.store.record_personal_event(self.token, trip_id, trip["revision"], "2026-10-01", "visit", 600, self.catalog)
        trip = self.store.record_personal_event(self.token, trip_id, trip["revision"], "2026-10-01", "end_trip", 650, self.catalog)
        result = self.runtime.run(self.token, "整理游记", session_id=session["id"], request_id="full-prose", api_key="")
        prose = self.runtime.approve(self.token, result["proposal_ids"][0])
        self.assertEqual(len(prose["data"]["blocks"]), 1)
        self.assertEqual(prose["data"]["blocks"][0]["location_id"], trip["events"][0]["location_id"])
        self.assertEqual(self.persistence.session(self.token, session["id"])["active_trip"]["id"], trip_id)
        self.assertEqual(self.store.get_personal_trip(self.token, trip_id), trip)
        candidate = AfterTripService(self.store, self.catalog).rediscovery(self.token, trip_id)["candidates"][0]["location_id"]
        next_result = self.runtime.propose_next_trip(self.token, session_id=session["id"], request_id="full-next", date="2026-10-20", location_ids=[candidate])
        next_adopted = self.runtime.approve(self.token, next_result["proposal_ids"][0])
        next_id = next_adopted["data"]["id"]
        self.runtime.run(self.token, "保存这份行程", session_id=session["id"], request_id="full-next-save", api_key="")
        self.assertEqual(self.store.get_personal_trip(self.token, next_id)["events"], [])
        self.assertEqual(self.store.get_personal_trip(self.token, trip_id), trip)

    def test_publication_rejects_photo_rights_change_replacement_or_extra_private_field(self):
        entry = self.entry()
        photo = self.store.save_photo(self.token, entry["id"], image_bytes(), taken_on="2026-10-01", rights="own", scope="share_allowed", scene_id="scene-b", catalog=self.catalog)
        item = self.draft()
        preview = self.store.preview_travelogue_share(self.token, item["id"], 1, self.catalog, photo_ids=[photo["id"]])
        with self.assertRaises(ServiceError):
            self.store.publish_travelogue(self.token, item["id"], 1, {**preview, "reflection": "private"}, self.catalog, request_id="extra")
        self.store.photo_scope(self.token, photo["id"], "private_only", "private")
        with self.assertRaises(ServiceError):
            self.store.publish_travelogue(self.token, item["id"], 1, preview, self.catalog, request_id="permissions")
        self.assertEqual(self.store.shares(self.token), [])

    def test_replaced_photo_invalidates_preview_and_explicit_allowed_photo_is_revocable(self):
        entry = self.entry()
        photo = self.store.save_photo(self.token, entry["id"], image_bytes(), taken_on="2026-10-01", rights="own", scope="share_allowed", scene_id="scene-b", catalog=self.catalog)
        item = self.draft()
        preview = self.store.preview_travelogue_share(self.token, item["id"], 1, self.catalog, photo_ids=[photo["id"]])
        self.store.save_photo(self.token, entry["id"], image_bytes("green"), taken_on="2026-10-01", rights="own", scope="share_allowed", scene_id="scene-b", replace_id=photo["id"], catalog=self.catalog)
        with self.assertRaises(ServiceError):
            self.store.publish_travelogue(self.token, item["id"], 1, preview, self.catalog, request_id="replaced")
        result, _ = self.publish(item, photos=[photo["id"]])
        public = self.store.public_share(result["share_id"], self.catalog)
        self.assertEqual(len(public["photos"]), 1)
        self.assertEqual(public["photos"][0], self.store.photos(self.token)[0]["image"])
        self.assertNotIn("photo_ids", public)
        self.assertNotIn("entry_id", public)
        self.store.photo_scope(self.token, photo["id"], "private_only", "private")
        self.assertIsNone(self.store.public_share(result["share_id"], self.catalog))

    def test_source_revocation_edit_deletion_or_catalog_withdrawal_blocks_public_read(self):
        entry = self.entry()
        item = self.draft()
        result, _ = self.publish(item)
        changed = deepcopy(self.catalog)
        changed["locations"][1]["withdrawn"] = True
        self.assertIsNone(self.store.public_share(result["share_id"], changed))
        self.store.save_entry(self.token, location_id=entry["location_id"], visited_on=entry["date"], confirmed=False,
            entry_id=entry["id"], revision=entry["revision"], catalog=self.catalog)
        self.assertIsNone(self.store.public_share(result["share_id"], self.catalog))
        with self.assertRaises(ServiceError):
            self.store.preview_travelogue_share(self.token, item["id"], 1, self.catalog)
        self.assertEqual(self.store.travelogues(self.token, self.record["id"])[0]["text"], item["text"])

    def test_draft_private_edit_or_deletion_revokes_share_and_trip_deletion_cascades(self):
        item = self.draft()
        result, _ = self.publish(item)
        edited = self.store.edit_travelogue(self.token, item["id"], 1, title="Edited", reflection="private")
        self.assertIsNone(self.store.public_share(result["share_id"], self.catalog))
        result, _ = self.publish(edited, request_id="republish")
        self.store.delete_travelogue(self.token, item["id"], edited["revision"])
        self.assertIsNone(self.store.public_share(result["share_id"], self.catalog))
        item = self.draft()
        result, _ = self.publish(item, request_id="trip-delete")
        self.store.delete_personal_trip(self.token, self.record["id"], self.record["revision"])
        self.assertIsNone(self.store.public_share(result["share_id"], self.catalog))
        with self.store._connection() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM travelogue_drafts").fetchone()[0], 0)

    def test_publication_receipt_and_share_rollback_together_on_failure(self):
        item = self.draft()
        preview = self.store.preview_travelogue_share(self.token, item["id"], 1, self.catalog)
        with patch.object(self.store, "_metric", side_effect=ValueError("failed")), self.assertRaises(ValueError):
            self.store.publish_travelogue(self.token, item["id"], 1, preview, self.catalog, request_id="failure")
        self.assertEqual(self.store.shares(self.token), [])
        with self.store._connection() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM travelogue_receipts").fetchone()[0], 0)
        self.store.publish_travelogue(self.token, item["id"], 1, preview, self.catalog, request_id="failure")

    def test_cross_identity_cannot_read_edit_publish_or_adopt_private_prose(self):
        item = self.draft()
        other = self.store.new_identity()
        for action in (lambda: self.service.facts(other, self.record["id"]),
                       lambda: self.store.travelogues(other, self.record["id"]),
                       lambda: self.store.edit_travelogue(other, item["id"], 1, title="hack", reflection=""),
                       lambda: self.store.preview_travelogue_share(other, item["id"], 1, self.catalog)):
            with self.assertRaises(ServiceError):
                action()
        result = self.run_command()
        with self.assertRaises(ServiceError):
            self.runtime.approve(other, result["proposal_ids"][0])

    def test_rediscovery_and_new_plan_preserve_original_trip_no_visited_points_or_copied_events(self):
        suggestions = self.service.rediscovery(self.token, self.record["id"])
        self.assertNotIn("b", [r["location_id"] for r in suggestions["candidates"]])
        result = self.runtime.propose_next_trip(self.token, session_id=self.session["id"], request_id="next", date="2026-10-20", location_ids=["c"])
        self.assertEqual(result["task_status"], "awaiting_review")
        adopted = self.runtime.approve(self.token, result["proposal_ids"][0])
        self.assertTrue(adopted["ok"])
        self.assertEqual(self.store.get_personal_trip(self.token, self.record["id"]), self.record)
        self.assertNotEqual(adopted["data"]["id"], self.record["id"])
        self.assertNotIn("b", [s["location_id"] for d in adopted["data"]["plan"]["days"] for s in d["stops"]])
        self.assertEqual(self.store.ai_usage(self.token)["calls"], 0)

    def test_next_proposal_invalidates_on_interest_change_and_public_copy_is_only_new_plan(self):
        result = self.runtime.propose_next_trip(self.token, session_id=self.session["id"], request_id="next", date="2026-10-20", location_ids=["c"])
        self.store.save_preferences(self.token, {"follows": [], "dismissed": ["c"], "measure_consent": False}, self.catalog)
        adopted = self.runtime.approve(self.token, result["proposal_ids"][0])
        self.assertEqual(adopted["error"]["code"], "proposal_stale")
        item = self.draft()
        shared, _ = self.publish(item)
        copied = self.store.copy_share(self.token, shared["share_id"], "2026-10-20", self.catalog)
        self.assertEqual(copied["events"], [])
        self.assertEqual(copied["state"], "draft")
        self.assertFalse(copied["plan"]["days"][0]["start"]["confirmed"])
        self.assertIsInstance(copied["plan"]["days"][0]["stops"][0]["stay_min"], int)

    def test_deleted_scene_cannot_be_new_photo_pair_and_private_exif_is_stripped(self):
        entry = self.entry()
        changed = deepcopy(self.catalog)
        changed["scenes"][0]["upstream_removed"] = True
        with self.assertRaises(ValueError):
            self.store.save_photo(self.token, entry["id"], image_bytes(), taken_on="2026-10-01", rights="own", scope="private", scene_id="scene-b", catalog=changed)
        self.store.save_photo(self.token, entry["id"], image_bytes(), taken_on="2026-10-01", rights="own", scope="private", catalog=self.catalog)
        with Image.open(BytesIO(self.store.photos(self.token)[0]["image"])) as image:
            self.assertEqual(len(image.getexif()), 0)

    def test_workspace_no_key_generate_adopt_publish_revoke_and_reopen(self):
        script = '''
import streamlit as st
from components.agent_workspace import render_agent_workspace
render_agent_workspace(st.session_state.agent, st.session_state.store, st.session_state.token,
                       st.session_state.catalog, "")
'''
        agent = Mock(search_service=Mock(), retriever=Mock())
        app = AppTest.from_string(script, default_timeout=20)
        for key, value in (("agent", agent), ("store", self.store), ("token", self.token), ("catalog", self.catalog)):
            app.session_state[key] = value
        app.run()
        self.assertEqual(len(app.exception), 0)
        prefix = f"awa_after_{self.session['id']}_{self.record['id']}"
        app.button(key=f"{prefix}_generate").click().run()
        self.assertEqual(len(app.exception), 0)
        proposal = next(p for p in self.persistence.proposals(self.token, self.session["id"]) if p["state"] == "pending")
        app.button(key=f"awa_approve_{proposal['id']}").click().run()
        self.assertEqual(len(app.exception), 0)
        item = self.store.travelogues(self.token, self.record["id"])[0]
        self.assertEqual(self.persistence.session(self.token, self.session["id"])["active_trip"]["id"], self.record["id"])
        self.assertTrue(any("私人游记" in m["content"] for m in self.persistence.session(self.token, self.session["id"])["messages"]))
        key = f"{prefix}_{item['id']}_1"
        next(b for b in app.button if b.label == "预览游记公开副本").click().run()
        self.assertEqual(len(app.exception), 0)
        app.checkbox(key=f"{key}_share_confirm").check().run()
        app.button(key=f"{key}_publish").click().run()
        self.assertEqual(len(app.exception), 0)
        share = self.store.shares(self.token)[0]
        self.assertIsNotNone(self.store.public_share(share["id"], self.catalog))
        app.button(key=f"{prefix}_revoke_{share['id']}").click().run()
        self.assertEqual(len(app.exception), 0)
        self.assertIsNone(self.store.public_share(share["id"], self.catalog))
        reopened = AppTest.from_string(script, default_timeout=20)
        for name, value in (("agent", agent), ("store", TravelogueStore(self.path)), ("token", self.token), ("catalog", self.catalog)):
            reopened.session_state[name] = value
        reopened.run()
        self.assertEqual(len(reopened.exception), 0)
        self.assertTrue(any(t.value == item["text"] for t in reopened.text))
