from __future__ import annotations

from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
import streamlit as st

import app
from components import identity as identity_mod
from components.ui import render_anime_card
from core.agent_store import AgentStore
from core.journal_store import JournalStore
from core.journey_store import JourneyStore
from core.pilot import load_pilot
from core.private_store import _json
from core.retrieval import HybridRetriever
from core.travelogue_store import TravelogueStore
from data_factory.sync import refresh_subjects


def _sample_jpeg_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (32, 24), color=(80, 120, 200)).save(buf, format="JPEG")
    return buf.getvalue()


class P0HardeningTests(unittest.TestCase):
    def test_hybrid_retriever_ignores_poisoned_pickle_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            poison = Path(tmp) / "bm25_cache.pkl"
            poison.write_bytes(b"not-a-valid-pickle-and-never-loaded")
            kb = [
                {
                    "anime_id": 1,
                    "meta": {"titles": {"cn": "孤独摇滚", "jp": "ぼっち・ざ・ろっく！"}, "tags": []},
                    "rag_content": "下北泽 SHELTER",
                    "spots": [{"id": "s1", "name": "下北沢駅", "city": "东京都"}],
                }
            ]
            retriever = HybridRetriever(kb, cache_dir=tmp)
            results = retriever.search_anime("孤独摇滚", k=3)
            self.assertEqual(len(results), 1)
            self.assertEqual(poison.read_bytes(), b"not-a-valid-pickle-and-never-loaded")

    def test_sync_403_circuit_breaker_halts_remaining_works(self) -> None:
        subjects = [
            {"id": 101, "name": "作品A"},
            {"id": 102, "name": "作品B"},
            {"id": 103, "name": "作品C"},
        ]
        called: list[str] = []

        def fake_fetch(url: str):
            called.append(url)
            return 403, None, "HTTP 403"

        bundle = refresh_subjects(
            subjects,
            [],
            {},
            refresh_ids=["101", "102", "103"],
            force=True,
            delay=0.0,
            fetch=fake_fetch,
        )
        report = bundle["report"]
        self.assertEqual(len(called), 1)
        self.assertEqual(report["works"]["101"]["status"], "failed")
        self.assertEqual(report["works"]["102"]["status"], "not_attempted")
        self.assertEqual(report["works"]["103"]["status"], "not_attempted")
        self.assertEqual(report["throttled_work_ids"], ["102", "103"])

    def test_render_anime_card_escapes_image_without_inline_style(self) -> None:
        card = render_anime_card(
            {
                "name": "须贺神社",
                "anime_name": "你的名字。",
                "city": "东京",
                "lat": 35.68,
                "lon": 139.72,
                "image": "https://example.com/a.jpg?x=1;background:red)\" onload=\"alert(1)",
            }
        )
        self.assertNotIn("background-image:url", card)
        self.assertIn('<img class="spot-card__img"', card)
        self.assertIn('referrerpolicy="no-referrer"', card)
        self.assertNotIn('onload="alert(1)"', card)

    def test_identity_handshake_avoids_orphan_rows_and_clears_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TravelogueStore(Path(tmp) / "private.sqlite3")
            existing = store.new_identity()

            def count_identities() -> int:
                with store._connection() as conn:
                    return conn.execute("SELECT count(*) FROM identities").fetchone()[0]

            self.assertEqual(count_identities(), 1)
            st.session_state.clear()

            # 1. Cold session before iframe reports back: zero new rows minted.
            with patch.object(identity_mod, "_identity_component", return_value=None):
                self.assertIsNone(identity_mod.private_identity(store))
            self.assertEqual(count_identities(), 1)

            # 2. Returning user sends existing localStorage token: still 1 row, no orphan!
            with patch.object(
                identity_mod,
                "_identity_component",
                return_value={"token": existing, "persistent": True},
            ):
                resolved = identity_mod.private_identity(store)
            self.assertEqual(resolved, existing)
            self.assertEqual(count_identities(), 1)

            # 3. Populate sensitive session keys, then switch to a new browser candidate.
            fresh_candidate = store.generate_identity_token()
            st.session_state["_aw_identity_candidate"] = fresh_candidate
            st.session_state["dashscope_key"] = "sk-secret"
            st.session_state["amap_key"] = "amap-secret"
            st.session_state["aw_selected_location"] = "loc-1"
            st.session_state["aw_pending_explore_view"] = "地图探索"
            st.session_state["aw_agent_draft_1"] = "draft"

            with patch.object(
                identity_mod,
                "_identity_component",
                return_value={"token": fresh_candidate, "persistent": True},
            ):
                switched = identity_mod.private_identity(store)
            self.assertEqual(switched, fresh_candidate)
            self.assertEqual(count_identities(), 2)
            for evicted in (
                "dashscope_key",
                "amap_key",
                "aw_selected_location",
                "aw_pending_explore_view",
                "aw_agent_draft_1",
            ):
                self.assertNotIn(evicted, st.session_state)

            # 4. Arbitrary unverified token != candidate is never auto-registered.
            forged = store.generate_identity_token()
            with (
                patch.object(
                    identity_mod,
                    "_identity_component",
                    return_value={"token": forged, "persistent": True},
                ),
                patch.object(st, "rerun") as mocked_rerun,
            ):
                identity_mod.private_identity(store)
                mocked_rerun.assert_called_once()
            self.assertFalse(store.has_identity(forged))
            self.assertEqual(count_identities(), 2)
            st.session_state.clear()

    def test_stores_skip_repeat_ddl_support_nested_atomic_and_exact_journal_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TravelogueStore(Path(tmp) / "private.sqlite3")
            token = store.new_identity()
            catalog = load_pilot()
            loc = catalog["locations"][0]

            AgentStore(store)
            JourneyStore(store)
            with patch.object(
                store,
                "atomic",
                side_effect=AssertionError("Repeated wrapper init should not lock DB"),
            ):
                AgentStore(store)
                JourneyStore(store)

            # Nested transactions inside store.atomic() must not raise OperationalError.
            with store.atomic():
                store.add_wishlist(
                    token,
                    {
                        "id": loc["id"],
                        "name": loc["name"],
                        "lat": loc["lat"],
                        "lon": loc["lon"],
                        "city": loc["city"],
                        "anime_ids": loc["anime_ids"],
                        "scene_ids": loc["scene_ids"],
                        "source_url": loc["source_url"],
                    },
                )
                backup = store.export_backup(token)
                self.assertIn(loc["id"], backup)
                journal_raw = store.export_journal(token)
                self.assertIn('"schema_version":1', journal_raw)

            # Exact byte parity between SQL _journal_byte_size and serialized _journal_payload.
            e1 = store.save_entry(
                token,
                location_id=loc["id"],
                visited_on="2026-10-01",
                confirmed=True,
                stay_min=25,
                note="下北泽巡礼记录",
                short_text="到访打卡",
                catalog=catalog,
            )
            e2 = store.save_entry(
                token,
                location_id=catalog["locations"][1]["id"],
                visited_on="2026-10-02",
                confirmed=True,
                note="第二站",
                catalog=catalog,
            )
            p1 = store.save_photo(
                token,
                e1["id"],
                _sample_jpeg_bytes(),
                taken_on="2026-10-01",
                rights="own",
                scope="private",
                caption="街景",
                catalog=catalog,
            )
            store.save_photo(
                token,
                e2["id"],
                _sample_jpeg_bytes(),
                taken_on="2026-10-02",
                rights="own",
                scope="private",
                catalog=catalog,
            )
            store.save_preferences(
                token,
                {
                    "follows": [
                        {
                            "kind": "destination",
                            "id": "tokyo",
                            "since": "2026-10-01T00:00:00+00:00",
                        }
                    ],
                    "dismissed": [loc["id"]],
                    "measure_consent": False,
                },
                catalog,
            )
            with store._connection() as conn:
                owner = store._owner(conn, token)
                sql_bytes = store._journal_byte_size(conn, owner)
                exact_bytes = len(_json(store._journal_payload(conn, owner)).encode("utf-8"))
            self.assertEqual(sql_bytes, exact_bytes)

            only_e1 = store.photos(token, entry_id=e1["id"])
            self.assertEqual([item["id"] for item in only_e1], [p1["id"]])

    def test_pilot_deep_copy_cache_and_dark_mode_css_rules(self) -> None:
        first = load_pilot()
        first["locations"].clear()
        second = load_pilot()
        self.assertGreater(len(second["locations"]), 0)

        with tempfile.TemporaryDirectory() as tmp:
            cached_store = app.load_private_store.__wrapped__(tmp)
            self.assertIsInstance(cached_store, TravelogueStore)
            self.assertIsInstance(cached_store, JournalStore)

        css = (app.ROOT_DIR / "assets/style.css").read_text(encoding="utf-8")
        self.assertIn('body:has(.aw-theme-dark) button[data-testid="stBaseButton-primary"]', css)
        self.assertIn(
            'body:has(.aw-theme-dark) button[data-testid="stBaseButton-primaryFormSubmit"]',
            css,
        )


if __name__ == "__main__":
    unittest.main()
