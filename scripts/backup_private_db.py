"""Online SQLite backup, integrity check, and retention pruning for private.sqlite3."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import quote
import uuid

BACKUP_PREFIX = "private-"
BACKUP_SUFFIX = ".sqlite3"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_file(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def backup_private_database(
    source_path: str | Path,
    dest_dir: str | Path,
    *,
    keep: int = 14,
    pages: int = 256,
    sleep_seconds: float = 0.01,
) -> dict[str, Any]:
    """Perform a consistent online SQLite backup without blocking readers or copying raw WAL files."""
    if type(keep) is not int or keep < 0:
        raise ValueError("keep must be a non-negative integer")
    if type(pages) is not int or pages <= 0:
        raise ValueError("pages must be a positive integer")

    source = Path(source_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Private database not found: {source}")

    target_dir = Path(dest_dir).expanduser().resolve()
    if source.parent == target_dir:
        raise ValueError("Backup destination directory must be separate from live database directory")
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        target_dir.chmod(0o700)
    except OSError:
        pass

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    final_name = f"{BACKUP_PREFIX}{stamp}-{uuid.uuid4().hex[:8]}{BACKUP_SUFFIX}"
    final_path = target_dir / final_name
    stage_path = target_dir / f".{final_name}.tmp"

    source_uri = f"file:{quote(str(source))}?mode=ro"
    try:
        with closing(sqlite3.connect(source_uri, uri=True, timeout=30.0)) as src_conn:
            with closing(sqlite3.connect(str(stage_path), timeout=30.0)) as dst_conn:
                src_conn.backup(dst_conn, pages=pages, sleep=sleep_seconds)
                dst_conn.execute("PRAGMA journal_mode=DELETE")
                dst_conn.commit()

        with closing(sqlite3.connect(f"file:{quote(str(stage_path))}?mode=ro", uri=True)) as check_conn:
            integrity = check_conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                detail = integrity[0] if integrity else "empty"
                raise ValueError(f"Backup integrity_check failed: {detail}")
            fk_errors = check_conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_errors:
                raise ValueError(f"Backup foreign_key_check failed: {len(fk_errors)} violation(s)")
            user_version = int(check_conn.execute("PRAGMA user_version").fetchone()[0])

        try:
            stage_path.chmod(0o600)
        except OSError:
            pass
        _fsync_file(stage_path)
        os.replace(stage_path, final_path)
        _fsync_dir(target_dir)
    finally:
        stage_path.unlink(missing_ok=True)

    pruned: list[str] = []
    if keep > 0:
        others = sorted(
            (
                item
                for item in target_dir.iterdir()
                if item != final_path
                and item.is_file()
                and not item.is_symlink()
                and item.name.startswith(BACKUP_PREFIX)
                and item.name.endswith(BACKUP_SUFFIX)
            ),
            key=lambda item: (item.name, item.stat().st_mtime_ns),
            reverse=True,
        )
        retain_others = max(0, keep - 1)
        for old_file in others[retain_others:]:
            old_file.unlink()
            pruned.append(old_file.name)
        if pruned:
            _fsync_dir(target_dir)

    return {
        "source_path": str(source),
        "backup_path": str(final_path),
        "bytes": final_path.stat().st_size,
        "sha256": _sha256(final_path),
        "user_version": user_version,
        "integrity": "ok",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "pruned": pruned,
    }


def main(argv: list[str] | None = None) -> int:
    default_dir = Path(os.environ.get("ANIMEWAY_DATA_DIR") or ".animeway")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        type=Path,
        default=default_dir / "private.sqlite3",
        help="Path to live private.sqlite3",
    )
    parser.add_argument(
        "--dest-dir",
        type=Path,
        required=True,
        help="Separate directory to store verified timestamped SQLite backups",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=14,
        help="Number of newest private-*.sqlite3 backups to retain (0 disables pruning)",
    )
    args = parser.parse_args(argv)
    summary = backup_private_database(args.db, args.dest_dir, keep=args.keep)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
