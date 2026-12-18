from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import contributions
from core.map_catalog import build_map_catalog
from core.map_query import MapQueryService
from core.pilot import load_pilot
from core.public_snapshot import resolve_snapshot
from core.sqlite_retrieval import SQLiteRetriever
from core.travelogue_store import TravelogueStore
from data_factory.map_reconcile import reconcile_catalog
from data_factory.snapshot import publish_snapshot, rollback_snapshot
from data_factory.sqlite_index import SCHEMA_VERSION, build_runtime_index
from data_factory.sync import digest_json, refresh_subjects


def _build_synthetic_payload() -> tuple[dict, list[dict]]:
    raw = [
        {
            "id": "spot-shelter",
            "anime_id": 1001,
            "name": "下北沢 SHELTER",
            "lat": 35.6615,
            "lon": 139.6685,
            "city": "东京都",
            "episode": "1",
            "image": "https://image.anitabi.cn/points/1001/spot-shelter.jpg",
        },
        {
            "id": "spot-cafe",
            "anime_id": 1001,
            "name": "下北沢 喫茶カフェ",
            "lat": 35.6620,
            "lon": 139.6690,
            "city": "东京都",
            "episode": "2",
        },
        {
            "id": "spot-noise",
            "anime_id": 1002,
            "name": "普通路口",
            "lat": 35.0116,
            "lon": 135.7681,
            "city": "区",
        },
    ]
    items = [
        {
            "anime_id": 1001,
            "meta": {
                "id": 1001,
                "titles": {"cn": "孤独摇滚！", "jp": "ぼっち・ざ・ろっく！"},
                "cover": "",
                "type": "TV",
                "score": 9.2,
                "tags": ["音乐", "乐队", "日常"],
                "description": "下北泽少女乐队物语",
            },
            "spots": [raw[0], raw[1]],
            "rag_content": "孤独摇滚 下北泽 shelter 喫茶カフェ 音乐 乐队",
        },
        {
            "anime_id": 1002,
            "meta": {
                "id": 1002,
                "titles": {"cn": "路人短篇", "jp": "モブ短編"},
                "cover": "",
                "type": "OVA",
                "score": 5.1,
                "tags": ["测试"],
                "description": "一段与巡礼无关的简介",
            },
            "spots": [raw[2]],
            "rag_content": "路人短篇 普通路口",
        },
    ]
    payload = {
        "stats": {
            "schema_version": SCHEMA_VERSION,
            "anime_count": len(items),
            "spot_count": len(raw),
            "source_metadata": {"test": True},
        },
        "items": items,
    }
    return payload, raw


class P1ETLAndRetrievalTests(unittest.TestCase):
    def test_sync_unchanged_shape_limited_404_and_drop_gate(self) -> None:
        subjects = [
            {"id": 10, "name": "Unchanged Work"},
            {"id": 20, "name": "Shape Limited Work"},
            {"id": 30, "name": "Missing 404 Work"},
            {"id": 40, "name": "Large Drop Work"},
        ]
        existing_raw = [
            {"id": f"p{i}", "anime_id": 10, "name": f"Spot {i}", "lat": 35.68, "lon": 139.70}
            for i in range(5)
        ] + [
            {"id": f"d{i}", "anime_id": 40, "name": f"Drop {i}", "lat": 35.68, "lon": 139.70}
            for i in range(10)
        ]
        state = {
            "10": {"status": "success", "upstream_modified": 1700000000, "retries": 0},
        }

        def fake_fetch(url: str):
            if "/10/lite" in url:
                return 200, {"modified": 1700000000, "pointsLength": 5}, ""
            if "/10/points/detail" in url:
                raise AssertionError("unchanged work must skip detail fetch")
            if "/20/lite" in url:
                return 200, {"modified": 1700000001, "pointsLength": 1}, ""
            if "/20/points/detail" in url:
                # Upstream row without coordinates -> shape_limited on uncached work
                return 200, [{"id": "u1", "name": "No Coord Spot", "ep": 1}], ""
            if "/30/" in url:
                return 404, None, "HTTP 404"
            if "/40/lite" in url:
                return 200, {"modified": 1700000002, "pointsLength": 2}, ""
            if "/40/points/detail" in url:
                # Only 2 of 10 points returned (>20% drop without review approval)
                return (
                    200,
                    [
                        {"id": "d0", "name": "Drop 0", "geo": [35.68, 139.70]},
                        {"id": "d1", "name": "Drop 1", "geo": [35.68, 139.70]},
                    ],
                    "",
                )
            raise AssertionError(f"Unexpected URL: {url}")

        bundle = refresh_subjects(
            subjects,
            existing_raw,
            state,
            refresh_ids=["10", "20", "30", "40"],
            delay=0.0,
            fetch=fake_fetch,
        )
        works = bundle["report"]["works"]
        self.assertEqual(works["10"]["status"], "unchanged")
        self.assertTrue(works["10"]["skipped_detail"])
        self.assertEqual(works["20"]["status"], "shape_limited")
        self.assertIn("20", bundle["report"]["shape_limited_work_ids"])
        self.assertEqual(works["30"]["status"], "not_found")
        self.assertEqual(works["40"]["status"], "failed")
        self.assertFalse(bundle["report"]["publishable"])

    def test_snapshot_publish_fallback_and_rollback_plus_map_query(self) -> None:
        payload, raw = _build_synthetic_payload()
        editorial = load_pilot()
        map_catalog = reconcile_catalog(build_map_catalog(payload, editorial), None)
        good_report = {
            "publishable": True,
            "failures": [],
            "raw_checksum": digest_json(raw),
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "releases"
            with self.assertRaisesRegex(ValueError, "incomplete or requires review"):
                publish_snapshot(
                    root,
                    payload,
                    map_catalog,
                    raw=raw,
                    state={},
                    sync_report={"publishable": False, "failures": ["err"], "raw_checksum": ""},
                )

            v1 = publish_snapshot(
                root, payload, map_catalog, raw=raw, state={}, sync_report=good_report
            )
            self.assertTrue(Path(v1["db_path"]).exists())

            v2 = publish_snapshot(
                root,
                payload,
                map_catalog,
                raw=raw,
                state={},
                sync_report=good_report,
                expected_version=v1["version"],
            )
            self.assertNotEqual(v1["version"], v2["version"])
            self.assertEqual(resolve_snapshot(root)["version"], v2["version"])

            # Corrupt v2 manifest-tracked file -> resolve_snapshot automatically falls back to v1!
            v2_raw = root / "versions" / v2["version"] / "raw.json"
            original_bytes = v2_raw.read_bytes()
            v2_raw.write_bytes(b"corrupted")
            fallback_resolved = resolve_snapshot(root)
            self.assertEqual(fallback_resolved["version"], v1["version"])
            self.assertTrue(len(fallback_resolved["fallback_reasons"]) == 1)

            # Restore v2 bytes and exercise explicit operator rollback_snapshot.
            v2_raw.write_bytes(original_bytes)
            rolled = rollback_snapshot(root)
            self.assertEqual(rolled["version"], v1["version"])
            self.assertEqual(resolve_snapshot(root)["version"], v1["version"])

            # Exercise MapQueryService against the published snapshot!
            service = MapQueryService.from_snapshot(root, editorial_provider=lambda: editorial)
            tokyo_box = [139.5, 35.5, 139.9, 35.8]
            points_res = service.query_places(
                tokyo_box,
                zoom=13,
                filters={"destination_id": "tokyo"},
                limit=500,
            )
            self.assertEqual(points_res["mode"], "points")
            self.assertGreater(points_res["total"], 10)

            clustered = service.query_places(tokyo_box, zoom=4, limit=500)
            self.assertEqual(clustered["mode"], "clusters")
            self.assertTrue(clustered["requires_zoom"])

            first_place_id = editorial["locations"][0]["id"]
            detail = service.get_place(first_place_id)
            self.assertIsNotNone(detail)
            assert detail is not None
            self.assertEqual(detail["place"]["id"], first_place_id)

            work_id = str(editorial["anime"][0]["id"])
            page = service.work_page(work_id, limit=10)
            self.assertIsNotNone(page)
            assert page is not None
            self.assertGreater(page["total"], 0)

            with self.assertRaises(ValueError):
                service.query_places([200, 0, 210, 10], zoom=10)
            with self.assertRaises(ValueError):
                service.query_places(tokyo_box, zoom=10, filters={"unknown_key": 1})

    def test_sqlite_retriever_readonly_ranking_like_escape_and_batch_hydration(self) -> None:
        payload, _ = _build_synthetic_payload()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "index.sqlite3")
            build_runtime_index(payload, db_path)
            retriever = SQLiteRetriever(db_path)

            # Unmatched gibberish query never passes threshold.
            self.assertEqual(retriever.search_anime("完全不存在的宇宙番剧XYZ"), [])

            # Tokyo + cafe query finds Tokyo cafe and does NOT match 1-char city "区".
            spots = retriever.search_spots("东京 咖啡店", k=10)
            spot_ids = [s["id"] for s in spots]
            self.assertIn("spot-cafe", spot_ids)
            self.assertNotIn("spot-noise", spot_ids)

            # Iconic spot boost ranks SHELTER ahead of generic spot on work query.
            bocchi_spots = retriever.search_spots("孤独摇滚", k=10)
            self.assertGreaterEqual(len(bocchi_spots), 2)
            self.assertEqual(bocchi_spots[0]["id"], "spot-shelter")

            # SQLite LIKE wildcards in city terms do not match arbitrary cities.
            self.assertEqual(retriever._spot_rows_for_cities(["%_%"], 10), [])

            # Batch get_anime_items uses a single read-only connection instead of N+1.
            connect_calls = 0
            real_connect = retriever._connect

            def counted_connect():
                nonlocal connect_calls
                connect_calls += 1
                return real_connect()

            with patch.object(retriever, "_connect", side_effect=counted_connect):
                hydrated = retriever.get_anime_items([1001, 1002])
            self.assertEqual([item["anime_id"] for item in hydrated], [1001, 1002])
            self.assertEqual(connect_calls, 1)

    def test_contributions_invite_review_supplement_and_withdraw_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TravelogueStore(Path(tmp) / "private.sqlite3")
            token = store.new_identity()
            baseline = load_pilot()
            loc = baseline["locations"][0]
            work_id = baseline["anime"][0]["id"]
            dest_id = baseline["destinations"][0]["id"]

            # New location requires an active invite, whereas correction on existing place works directly.
            with self.assertRaisesRegex(ValueError, "邀请"):
                contributions.submission(
                    store,
                    token,
                    kind="new_location",
                    description="新发现点位",
                    evidence_url="https://anitabi.cn/map",
                    observed_on="2026-10-01",
                    proposal={
                        "name": "新巡礼角落",
                        "lat": 35.66,
                        "lon": 139.67,
                        "anime_id": work_id,
                        "destination_id": dest_id,
                    },
                    catalog=baseline,
                )

            secret = contributions.issue_invite(store, "ops-reviewer", days=7, uses=1)
            contributions.redeem_invite(store, token, secret)
            cid = contributions.submission(
                store,
                token,
                kind="correction",
                location_id=loc["id"],
                description="入口说明需要补充",
                evidence_url="https://anitabi.cn/map",
                observed_on="2026-10-01",
                catalog=baseline,
            )
            contributions.review(
                store,
                cid,
                status="needs_info",
                reviewer="ops-reviewer",
                note="请补充现场标识说明",
                minutes=5,
                catalog=baseline,
            )
            contributions.supplement(
                store,
                token,
                cid,
                "现场有公共步道标识，仅限外部拍摄",
                "https://anitabi.cn/map?spot=1",
            )
            accepted = contributions.review(
                store,
                cid,
                status="accepted",
                reviewer="ops-reviewer",
                note="已核实公共外部观看条件",
                minutes=10,
                patch={
                    "entry": "仅限公共步道外部观看",
                    "source_url": "https://anitabi.cn/map?spot=1",
                    "access": {
                        "status": "public_exterior",
                        "summary": "公共区域可观看外观",
                        "source_url": "https://anitabi.cn/map?spot=1",
                        "checked_at": "2026-10-02",
                        "hours": None,
                        "fees": None,
                    },
                },
                catalog=baseline,
            )
            edit_id = accepted["edit_id"]
            self.assertTrue(bool(edit_id))

            overlaid = store.catalog(baseline)
            updated_loc = next(p for p in overlaid["locations"] if p["id"] == loc["id"])
            self.assertEqual(updated_loc["entry"], "仅限公共步道外部观看")

            # Withdraw rolls back the live overlay cleanly.
            contributions.withdraw_edit(store, edit_id, "ops-reviewer", "上游链接变更，回撤复核")
            restored = store.catalog(baseline)
            restored_loc = next(p for p in restored["locations"] if p["id"] == loc["id"])
            self.assertEqual(restored_loc["entry"], loc.get("entry", ""))


if __name__ == "__main__":
    unittest.main()
