"""Stage 1.1 tests: online SQLite backup CLI, fresh-clone pilot seed fallback, and ops artifacts."""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.agent import AnimeRagAgent
from core.pilot import load_pilot
from core.public_snapshot import resolve_snapshot
from core.travelogue_store import TravelogueStore
from core.trip import empty_plan, new_requirements, stop_spec
from data_factory import build_kb
from data_factory.release import publish_offline
from scripts.backup_private_db import backup_private_database, main as backup_cli_main


class Stage1OpsTests(unittest.TestCase):
    def test_online_sqlite_backup_verifies_integrity_and_prunes_retention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live_dir = root / "live"
            backup_dir = root / "backups"
            store = TravelogueStore(live_dir / "private.sqlite3")
            token = store.new_identity()
            catalog = load_pilot()
            loc_id = catalog["locations"][0]["id"]
            plan = empty_plan(new_requirements("2026-12-20", 1, anime_ids=["328609"], title="热备测试行程"))
            plan["days"][0]["stops"] = [stop_spec(loc_id)]
            saved = store.create_personal_trip(token, plan)

            # Reject backing up into the live DB directory itself
            with self.assertRaises(ValueError):
                backup_private_database(store.path, live_dir)

            # Keep an unrelated file in backup_dir to verify pruning never touches non-backup files
            backup_dir.mkdir(parents=True, exist_ok=True)
            unrelated = backup_dir / "README.txt"
            unrelated.write_text("keep me", encoding="utf-8")

            first = backup_private_database(store.path, backup_dir, keep=2)
            second = backup_private_database(store.path, backup_dir, keep=2)
            third = backup_private_database(store.path, backup_dir, keep=2)

            self.assertEqual(first["integrity"], "ok")
            self.assertEqual(third["user_version"], 2)
            self.assertEqual(len(third["pruned"]), 1)
            self.assertTrue(unrelated.exists())

            remaining = sorted(p.name for p in backup_dir.glob("private-*.sqlite3"))
            self.assertEqual(len(remaining), 2)
            self.assertIn(Path(second["backup_path"]).name, remaining)
            self.assertIn(Path(third["backup_path"]).name, remaining)

            # Confirm backed-up database is independently readable and preserves saved Trip
            restored = TravelogueStore(third["backup_path"])
            loaded = restored.get_personal_trip(token, saved["id"])
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["plan"]["requirements"]["title"], "热备测试行程")

            # Exercise CLI entrypoint
            rc = backup_cli_main(["--db", str(store.path), "--dest-dir", str(backup_dir), "--keep", "2"])
            self.assertEqual(rc, 0)
            with sqlite3.connect(third["backup_path"]) as conn:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_fresh_clone_without_raw_files_builds_pilot_seed_snapshot_and_agent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "missing_raw"
            snap_dir = Path(tmp) / "snapshots"
            with (
                patch.object(build_kb, "BANGUMI_FILE", str(missing_dir / "bangumi.json")),
                patch.object(build_kb, "MANUAL_FILE", str(missing_dir / "manual.json")),
                patch.object(build_kb, "ANITABI_FILE", str(missing_dir / "anitabi.json")),
                patch("data_factory.release.ANITABI_FILE", str(missing_dir / "anitabi.json")),
            ):
                payload = build_kb.build_knowledge_base(write=False)
                self.assertEqual(
                    payload["stats"]["source_metadata"]["bootstrap_mode"],
                    "pilot_seed_fallback",
                )
                self.assertEqual(payload["stats"]["anime_count"], len(load_pilot()["anime"]))
                self.assertGreater(payload["stats"]["spot_count"], 50)

                published = publish_offline(str(snap_dir))
                resolved = resolve_snapshot(str(snap_dir))
                self.assertEqual(published["version"], resolved["version"])

                with patch.dict(os.environ, {"ANIMEWAY_SNAPSHOT_DIR": str(snap_dir)}, clear=False):
                    agent = AnimeRagAgent()
                    results = agent.search_service.search_anime("孤独摇滚", k=3)
                    self.assertTrue(any("孤独摇滚" in str(item) for item in results))

    def test_container_and_gitignore_hygiene(self) -> None:
        root = Path(__file__).resolve().parents[1]
        dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
        gitignore = (root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("USER animeway", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)
        self.assertIn("/_stcore/health", dockerfile)
        self.assertNotIn("!knowledge_base/animeway.sqlite3", gitignore)
        self.assertIn("/knowledge_base/index.json", gitignore)
        self.assertIn("/knowledge_base/raw/*.json", gitignore)


if __name__ == "__main__":
    unittest.main()
