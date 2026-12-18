"""Wave-2 (2026-12-18) Tokyo pilot catalog expansion tests.

Verifies the admission contract from `docs/data-scope.md` across all 8 newly added works:
1. Canonical place/scene/upstream traceability and strict `unknown` / `prototype` / non-display boundaries.
2. Cross-work physical co-locations (聖橋, 日本武道館外公共区域, 都立石神井公園) and prototype route adoption.
3. Full per-work Trip lifecycle: Search -> Select -> Draft -> Edit -> Save -> Reopen -> Re-evaluate on withdrawal -> Portable bundle migration.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from core.pilot import filter_locations, load_pilot, search_pilot
from core.place_links import trip_eligible
from core.travelogue_store import TravelogueStore
from core.trip import empty_plan, evaluate, new_requirements, stop_spec
from core.trip_adoption import draft_from_legacy

WAVE2_WORKS = {
    "927": "秒速5厘米",
    "58949": "言叶之庭",
    "100444": "四月是你的谎言",
    "10380": "命运石之门",
    "364450": "莉可丽丝",
    "431767": "GIRLS BAND CRY",
    "454684": "BanG Dream! Ave Mujica",
    "362577": "铃芽之旅",
}


class TokyoWave2ExpansionTests(unittest.TestCase):
    def test_wave2_records_preserve_canonical_places_scenes_and_rights_boundaries(self) -> None:
        data = load_pilot()
        work_ids = {w["id"] for w in data["anime"]}
        self.assertEqual(len(data["anime"]), 16)
        self.assertTrue(set(WAVE2_WORKS) <= work_ids)

        wave2_places = [p for p in data["locations"] if p.get("reviewed_at") == "2026-12-18"]
        self.assertEqual(len(wave2_places), 29)

        source_to_place: dict[tuple[str, str], str] = {}
        for place in wave2_places:
            self.assertTrue(trip_eligible(place, data), place["id"])
            self.assertEqual(place["city"], "东京都")
            self.assertEqual(place["access"]["status"], "unknown")
            self.assertIsNone(place["access"]["hours"])
            self.assertIsNone(place["access"]["fees"])
            self.assertEqual(place["geography"]["status"], "desk_reviewed")
            for src in place["upstream"]:
                key = (str(src["anime_id"]), str(src["record_id"]))
                self.assertNotIn(key, source_to_place)
                source_to_place[key] = place["id"]

        self.assertEqual(len(source_to_place), 58)
        wave2_scenes = [s for s in data["scenes"] if s["anime_id"] in WAVE2_WORKS]
        self.assertEqual(len(wave2_scenes), 58)
        for scene in wave2_scenes:
            self.assertEqual(
                source_to_place[(scene["anime_id"], scene["upstream_record_id"])],
                scene["location_id"],
            )
            self.assertEqual(scene["match_status"], "community_reported")
            self.assertFalse(scene["media"]["display_allowed"])
            self.assertFalse(scene["media"]["download_allowed"])
            self.assertFalse(scene["media"]["share_allowed"])

        wave2_routes = [r for r in data["routes"] if r.get("reviewed_at") == "2026-12-18"]
        self.assertEqual(len(wave2_routes), 8)
        for route in wave2_routes:
            self.assertEqual(route["status"], "prototype")
            self.assertFalse(route["publication"]["content_ready"])
            self.assertFalse(route["publication"]["field_verified"])
            self.assertFalse(route["publication"]["user_validated"])
            self.assertTrue(all(c["duration_min"] is None for c in route["connections"]))

    def test_cross_work_colocations_and_prototype_routes_adopt_cleanly(self) -> None:
        data = load_pilot()
        by_id = {p["id"]: p for p in data["locations"]}

        hijiribashi = by_id["loc-tokyo-hijiribashi"]
        self.assertEqual(set(hijiribashi["anime_ids"]), {"927", "362577"})
        self.assertEqual(len(hijiribashi["upstream"]), 2)

        budokan = by_id["loc-tokyo-nippon-budokan-front"]
        self.assertEqual(set(budokan["anime_ids"]), {"431767", "454684"})
        self.assertEqual(len(budokan["upstream"]), 4)

        shakujii = by_id["loc-tokyo-shakujii-park"]
        self.assertEqual(set(shakujii["anime_ids"]), {"100444", "431767"})
        self.assertEqual(len(shakujii["upstream"]), 3)

        # Verify district search works for all 4 newly added Tokyo districts
        for dest_id in ("nerima", "akihabara", "sumida", "kudan"):
            found = filter_locations(data, destination_id=dest_id)
            self.assertGreaterEqual(len(found), 2, dest_id)

        # Adopt multi-work prototype route into an editable Trip plan
        route = next(r for r in data["routes"] if r["id"] == "route-kitanomaru-budokan")
        items = [
            {"id": stop["location_id"], "required": stop["required"], "stay_max": stop["stay_max"]}
            for stop in route["stops"]
        ]
        plan = draft_from_legacy(
            items,
            data,
            selected_ids=[item["id"] for item in items],
            start_date="2026-12-25",
            day_count=1,
            title="北之丸共线草案",
        )
        self.assertEqual(
            [s["location_id"] for s in plan["days"][0]["stops"]],
            ["loc-tokyo-kitanomaru-tayasumon", "loc-tokyo-nippon-budokan-front"],
        )
        self.assertEqual(set(plan["requirements"]["anime_ids"]), {"454684", "431767"})

    def test_every_wave2_work_completes_search_draft_edit_save_withdraw_and_migration(self) -> None:
        catalog = load_pilot()
        with tempfile.TemporaryDirectory() as tmp:
            store = TravelogueStore(Path(tmp) / "private.sqlite3")
            owner_token = store.new_identity()

            for work_id, title_cn in WAVE2_WORKS.items():
                with self.subTest(work_id=work_id, title=title_cn):
                    # 1. Search by Chinese title and explicit anime_id
                    hits_by_title = filter_locations(catalog, query=title_cn)
                    hits_by_id = search_pilot("", anime_id=work_id)
                    self.assertGreaterEqual(len(hits_by_id), 3)
                    self.assertTrue({p["id"] for p in hits_by_id} <= {p["id"] for p in hits_by_title})

                    # 2. Select 2 eligible places -> create draft
                    selected = hits_by_id[:2]
                    plan = empty_plan(
                        new_requirements(
                            "2026-12-26",
                            1,
                            anime_ids=[work_id],
                            title=f"{title_cn} 东京巡礼",
                        )
                    )
                    plan["days"][0]["stops"] = [
                        stop_spec(selected[0]["id"], required=True),
                        stop_spec(selected[1]["id"], required=False),
                    ]
                    draft = store.create_personal_draft(owner_token, plan, source="manual")

                    # 3. Edit draft stop stay minutes on the editable optional stop
                    edited = store.edit_personal_draft(
                        owner_token,
                        draft["id"],
                        draft["revision"],
                        {
                            "kind": "stay",
                            "date": "2026-12-26",
                            "location_id": selected[1]["id"],
                            "value": 35,
                        },
                        catalog,
                    )
                    self.assertEqual(edited["plan"]["days"][0]["stops"][1]["stay_min"], 35)

                    # 4. Save/commit draft -> reopen saved Trip
                    saved = store.commit_personal_draft(owner_token, edited["id"], edited["revision"])
                    reopened = store.get_personal_trip(owner_token, saved["id"])
                    self.assertIsNotNone(reopened)
                    assert reopened is not None
                    self.assertEqual(reopened["plan"]["days"][0]["stops"][1]["stay_min"], 35)

                    # 5. Re-evaluate after simulated withdrawal of stop 2:
                    # must flag `access_blocked` conflict while preserving user's saved stop list!
                    withdrawn_catalog = deepcopy(catalog)
                    for loc in withdrawn_catalog["locations"]:
                        if loc["id"] == selected[1]["id"]:
                            loc["withdrawn"] = True
                    recheck = evaluate(reopened["plan"], withdrawn_catalog, reopened["events"])
                    self.assertEqual(recheck["status"], "conflict")
                    self.assertTrue(
                        any(
                            issue["code"] == "access_blocked"
                            and issue.get("location_id") == selected[1]["id"]
                            for issue in recheck["issues"]
                        )
                    )
                    self.assertEqual(len(reopened["plan"]["days"][0]["stops"]), 2)

            # 6. Portable bundle export & restore across all 8 newly saved Wave-2 Trips
            bundle = store.export_portable_bundle(owner_token)
            mobile_token = store.new_identity()
            restored = store.import_portable_bundle(
                mobile_token,
                bundle,
                request_id="wave2-restore",
                catalog=catalog,
            )
            self.assertEqual(restored["personal_trips_added"], len(WAVE2_WORKS))


if __name__ == "__main__":
    unittest.main()
