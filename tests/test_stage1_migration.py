"""Stage 1.2 tests: unified portable migration bundle and one-time encrypted sync codes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from core.after_trip import AfterTripService
from core.pilot import load_pilot
from core.service_errors import ErrorCode, ServiceError
from core.travelogue_store import TravelogueStore
from core.trip import empty_plan, new_requirements, stop_spec


def _tiny_png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (24, 24), color=(80, 140, 220)).save(buf, format="PNG")
    return buf.getvalue()


class Stage1MigrationTests(unittest.TestCase):
    def _populate_desktop_profile(
        self,
        store: TravelogueStore,
        catalog: dict,
    ) -> tuple[str, dict, dict, dict, dict]:
        desktop_token = store.new_identity()
        locs = [loc for loc in catalog["locations"] if not loc.get("withdrawn")]
        loc_a, loc_b = locs[0], locs[1]

        # 1. Wishlist
        store.add_wishlist(desktop_token, loc_a)

        # 2. Unsaved Draft
        draft_plan = empty_plan(
            new_requirements("2026-12-22", 1, anime_ids=loc_b["anime_ids"][:1], title="未保存台场草案")
        )
        draft_plan["days"][0]["stops"] = [stop_spec(loc_b["id"])]
        draft = store.create_personal_draft(desktop_token, draft_plan, source="manual")

        # 3. Saved Personal Trip with confirmed visit event (past/today date in Tokyo)
        visit_date = "2026-12-10"
        trip_plan = empty_plan(
            new_requirements(visit_date, 1, anime_ids=loc_a["anime_ids"][:1], title="下北泽巡礼正式行程")
        )
        trip_plan["days"][0]["stops"] = [stop_spec(loc_a["id"])]
        saved_trip = store.create_personal_trip(desktop_token, trip_plan)
        saved_trip = store.begin_personal_trip(
            desktop_token,
            saved_trip["id"],
            saved_trip["revision"],
            catalog,
        )
        saved_trip = store.record_personal_event(
            desktop_token,
            saved_trip["id"],
            saved_trip["revision"],
            visit_date,
            "visit",
            600,
            catalog,
        )

        # 4. Journal entry + photo linked to saved_trip
        entry = store.save_entry(
            desktop_token,
            location_id=loc_a["id"],
            trip_id=saved_trip["id"],
            visited_on=visit_date,
            stay_min=45,
            confirmed=True,
            note="机密私人笔记不应在同步表以明文保存",
            short_text="下北泽演出场地打卡",
            catalog=catalog,
        )
        store.save_photo(
            desktop_token,
            entry["id"],
            _tiny_png_bytes(),
            scene_id="",
            taken_on=visit_date,
            rights="own",
            scope="share_allowed",
            caption="门口",
            catalog=catalog,
        )

        # 5. Private travelogue linked to saved_trip & journal entry
        preview = AfterTripService(store, catalog).preview(
            desktop_token,
            saved_trip["id"],
            saved_trip["revision"],
        )
        travelogue = store.create_travelogue(desktop_token, preview, catalog)
        travelogue = store.edit_travelogue(
            desktop_token,
            travelogue["id"],
            travelogue["revision"],
            title="下北泽冬日游记",
            reflection="只留给自己的巡礼感想",
        )
        return desktop_token, saved_trip, draft, entry, travelogue

    def test_unified_portable_bundle_roundtrip_and_collision_remap(self) -> None:
        catalog = load_pilot()
        with tempfile.TemporaryDirectory() as tmp:
            store = TravelogueStore(Path(tmp) / "private.sqlite3")
            desktop_token, saved_trip, draft, entry, travelogue = self._populate_desktop_profile(
                store,
                catalog,
            )
            raw_bundle = store.export_portable_bundle(desktop_token)
            self.assertNotIn(desktop_token, raw_bundle)

            # Mobile fresh identity imports the full bundle
            mobile_token = store.new_identity()
            preview = store.import_portable_bundle(
                mobile_token,
                raw_bundle,
                catalog=catalog,
                preview=True,
            )
            self.assertFalse(preview["already_imported"])
            self.assertEqual(preview["counts"]["personal_trips"], 1)
            self.assertEqual(preview["counts"]["drafts"], 1)
            self.assertEqual(preview["counts"]["entries"], 1)
            self.assertEqual(preview["counts"]["photos"], 1)
            self.assertEqual(preview["counts"]["travelogues"], 1)
            self.assertEqual(preview["counts"]["wishlist"], 1)

            imported = store.import_portable_bundle(
                mobile_token,
                raw_bundle,
                request_id="req-mobile-1",
                catalog=catalog,
            )
            self.assertFalse(imported["already_imported"])
            self.assertEqual(imported["personal_trips_added"], 1)
            self.assertEqual(imported["drafts_added"], 1)
            self.assertEqual(imported["travelogues_added"], 1)

            # Idempotent replay with same request_id returns exact receipt
            replay = store.import_portable_bundle(
                mobile_token,
                raw_bundle,
                request_id="req-mobile-1",
                catalog=catalog,
            )
            self.assertEqual(replay, imported)

            # Second import under a new request_id deduplicates by canonical bundle digest
            dedup = store.import_portable_bundle(
                mobile_token,
                raw_bundle,
                request_id="req-mobile-2",
                catalog=catalog,
            )
            self.assertTrue(dedup["already_imported"])

            # Verify migrated data integrity & travelogue share preview validity on mobile!
            m_trips = store.list_personal_trips(mobile_token)
            m_drafts = store.list_personal_drafts(mobile_token)
            m_entries = store.entries(mobile_token)
            m_photos = store.photos(mobile_token)
            self.assertEqual(len(m_trips), 1)
            self.assertEqual(len(m_drafts), 1)
            self.assertEqual(m_drafts[0]["id"], draft["id"])
            self.assertEqual(len(m_entries), 1)
            self.assertEqual(m_entries[0]["trip_id"], m_trips[0]["id"])
            self.assertEqual(len(m_photos), 1)
            # Imported photos always default back to private scope for safety
            self.assertEqual(m_photos[0]["scope"], "private")

            m_travelogues = store.travelogues(mobile_token, m_trips[0]["id"])
            self.assertEqual(len(m_travelogues), 1)
            self.assertEqual(m_travelogues[0]["title"], "下北泽冬日游记")
            self.assertEqual(m_travelogues[0]["reflection"], "只留给自己的巡礼感想")
            share_preview = store.preview_travelogue_share(
                mobile_token,
                m_travelogues[0]["id"],
                m_travelogues[0]["revision"],
                catalog,
            )
            self.assertEqual(share_preview["title"], "下北泽冬日游记")

            # Also verify importing into the SAME desktop profile (after editing bundle slightly so digest differs)
            # cleanly remaps colliding IDs while keeping travelogue basis_hash valid!
            modified_raw = raw_bundle.replace("未保存台场草案", "未保存台场草案（副本）")
            same_owner_import = store.import_portable_bundle(
                desktop_token,
                modified_raw,
                request_id="req-desktop-copy",
                catalog=catalog,
            )
            self.assertEqual(same_owner_import["personal_trips_added"], 1)
            desktop_trips = store.list_personal_trips(desktop_token)
            self.assertEqual(len(desktop_trips), 2)
            remapped_trip = next(t for t in desktop_trips if t["id"] != saved_trip["id"])
            remapped_tvs = store.travelogues(desktop_token, remapped_trip["id"])
            self.assertEqual(len(remapped_tvs), 1)
            self.assertNotEqual(remapped_tvs[0]["id"], travelogue["id"])
            remap_share = store.preview_travelogue_share(
                desktop_token,
                remapped_tvs[0]["id"],
                remapped_tvs[0]["revision"],
                catalog,
            )
            self.assertEqual(remap_share["title"], "下北泽冬日游记")
            self.assertNotEqual(m_entries[0]["id"], "")
            self.assertEqual(entry["location_id"], m_entries[0]["location_id"])

    def test_one_time_encrypted_sync_code_hides_secrets_and_enforces_single_use_and_ttl(self) -> None:
        catalog = load_pilot()
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "private.sqlite3"
            store = TravelogueStore(db_path)
            desktop_token, *_ = self._populate_desktop_profile(store, catalog)

            issued = store.create_sync_code(desktop_token, ttl_seconds=600)
            code = issued["code"]
            self.assertTrue(code.startswith("AW-"))

            # Inspect raw SQLite bytes/rows: NO raw token, NO raw sync code, NO plaintext private note!
            clean_chars = code.replace("-", "")[2:]
            with sqlite3.connect(db_path) as conn:
                rows = conn.execute(
                    "SELECT code_digest, source_owner, ciphertext FROM portable_sync_codes"
                ).fetchall()
                self.assertEqual(len(rows), 1)
                code_digest, source_owner, ciphertext = rows[0]
                self.assertNotEqual(code_digest, clean_chars)
                self.assertNotEqual(source_owner, desktop_token)
                self.assertNotIn("下北泽冬日游记".encode("utf-8"), bytes(ciphertext))
                self.assertNotIn("机密私人笔记".encode("utf-8"), bytes(ciphertext))
            raw_db_bytes = db_path.read_bytes()
            self.assertNotIn(desktop_token.encode("ascii"), raw_db_bytes)
            self.assertNotIn(clean_chars.encode("ascii"), raw_db_bytes)

            # Wrong code is rejected
            phone_token = store.new_identity()
            wrong_char = "2" if code[-1] != "2" else "3"
            with self.assertRaises(ServiceError) as bad_ctx:
                store.redeem_sync_code(
                    phone_token,
                    code[:-1] + wrong_char,
                    request_id="redeem-wrong",
                    catalog=catalog,
                )
            self.assertEqual(bad_ctx.exception.code, ErrorCode.ACTION_NOT_AUTHORIZED)

            # Valid redemption succeeds (accepts lowercase / without hyphens too)
            lower_unhyphenated = code.lower().replace("-", " ")
            outcome = store.redeem_sync_code(
                phone_token,
                lower_unhyphenated,
                request_id="redeem-1",
                catalog=catalog,
            )
            self.assertEqual(outcome["personal_trips_added"], 1)
            self.assertEqual(outcome["drafts_added"], 1)
            self.assertEqual(outcome["travelogues_added"], 1)

            # Ciphertext wiped immediately after redemption
            with sqlite3.connect(db_path) as conn:
                wiped = conn.execute(
                    "SELECT length(ciphertext), consumed_at FROM portable_sync_codes"
                ).fetchone()
                self.assertEqual(wiped[0], 0)
                self.assertNotEqual(wiped[1], "")

            # Idempotent replay with same request_id returns cached receipt
            replay = store.redeem_sync_code(
                phone_token,
                code,
                request_id="redeem-1",
                catalog=catalog,
            )
            self.assertEqual(replay, outcome)

            # Second distinct redemption attempt fails (strictly one-time)
            other_phone = store.new_identity()
            with self.assertRaises(ServiceError) as used_ctx:
                store.redeem_sync_code(
                    other_phone,
                    code,
                    request_id="redeem-second",
                    catalog=catalog,
                )
            self.assertEqual(used_ctx.exception.code, ErrorCode.ACTION_NOT_AUTHORIZED)

            # Expired sync code fails
            issued_exp = store.create_sync_code(desktop_token, ttl_seconds=60)
            future = datetime.now(timezone.utc) + timedelta(seconds=120)
            with patch("core.migration._utc_now", return_value=future):
                with self.assertRaises(ServiceError) as exp_ctx:
                    store.redeem_sync_code(
                        other_phone,
                        issued_exp["code"],
                        request_id="redeem-expired",
                        catalog=catalog,
                    )
                self.assertEqual(exp_ctx.exception.code, ErrorCode.ACTION_NOT_AUTHORIZED)


if __name__ == "__main__":
    unittest.main()
