"""Unified cross-device portable archive and short-lived one-time encrypted sync codes.

Security & persistence invariants:
- Never exports or stores raw browser bearer tokens.
- Sync codes are never stored in plaintext: SQLite stores only a domain-separated SHA-256 lookup
  digest, random salt, PBKDF2-HMAC-SHA256 CTR-encrypted zlib payload, and Encrypt-then-MAC tag.
- All business writes join idempotency receipts inside `store.atomic()`.
- No DDL is executed during export/import/sync operations; tables are initialized once in store init.
"""
from __future__ import annotations

import base64
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import struct
from typing import TYPE_CHECKING, Any
import uuid
import zlib

from core.after_trip import trip_facts
from core.agent_store import fingerprint
from core.journal import (
    MAX_JOURNAL_BACKUP,
    clean_photo,
    validate_entry,
    validate_photo,
    validate_preferences,
)
from core.private_store import (
    MAX_TRIPS,
    MAX_WISHLIST_ITEMS,
    _identifier,
    _json,
    _location,
    _now,
    _text,
    _timestamp,
    _trip,
)
from core.service_errors import ErrorCode, ServiceError
from core.trip import _int, _keys, validate_archive, validate_plan

if TYPE_CHECKING:
    from core.travelogue_store import TravelogueStore

PORTABLE_BUNDLE_KIND = "animeway_portable_bundle"
PORTABLE_BUNDLE_VERSION = 1
MAX_PORTABLE_BUNDLE_BYTES = 20 * 1024 * 1024
SYNC_CODE_TTL_SECONDS = 600
MAX_ACTIVE_SYNC_CODES = 5
_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_CODE_LEN = 12
_PBKDF2_ITERATIONS = 100_000


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_sync_code(raw_code: str) -> str:
    if not isinstance(raw_code, str):
        raise ServiceError(ErrorCode.INVALID_INPUT, "请输入有效的迁移码")
    cleaned = re.sub(r"[\s-]+", "", raw_code.strip().upper())
    if cleaned.startswith("AW") and len(cleaned) == _CODE_LEN + 2:
        cleaned = cleaned[2:]
    if len(cleaned) != _CODE_LEN or any(ch not in _CODE_ALPHABET for ch in cleaned):
        raise ServiceError(ErrorCode.INVALID_INPUT, "迁移码格式不正确，请核对 12 位字符")
    return cleaned


def _format_sync_code(clean_code: str) -> str:
    return f"AW-{clean_code[0:4]}-{clean_code[4:8]}-{clean_code[8:12]}"


def _sync_code_digest(clean_code: str) -> str:
    return hashlib.sha256(("animeway-sync-lookup-v1:" + clean_code).encode("ascii")).hexdigest()


def _derive_keys(clean_code: str, salt: bytes) -> tuple[bytes, bytes]:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        clean_code.encode("ascii"),
        salt,
        _PBKDF2_ITERATIONS,
        dklen=64,
    )
    return dk[:32], dk[32:]


def _xor_keystream(data: bytes, enc_key: bytes, salt: bytes) -> bytes:
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        block = hmac.new(
            enc_key,
            salt + struct.pack(">Q", counter),
            hashlib.sha256,
        ).digest()
        chunk_len = min(32, len(data) - offset)
        for idx in range(chunk_len):
            out[offset + idx] = data[offset + idx] ^ block[idx]
        offset += chunk_len
        counter += 1
    return bytes(out)


def _encrypt_bundle(clean_code: str, raw_bundle: str, expires_at: str) -> tuple[str, bytes, bytes, bytes]:
    compressed = zlib.compress(raw_bundle.encode("utf-8"), level=6)
    salt = secrets.token_bytes(16)
    code_digest = _sync_code_digest(clean_code)
    enc_key, mac_key = _derive_keys(clean_code, salt)
    ciphertext = _xor_keystream(compressed, enc_key, salt)
    aad = f"{code_digest}|{expires_at}".encode("ascii")
    mac = hmac.new(mac_key, aad + salt + ciphertext, hashlib.sha256).digest()
    return code_digest, salt, ciphertext, mac


def _decrypt_bundle(
    clean_code: str,
    code_digest: str,
    salt: bytes,
    ciphertext: bytes,
    mac: bytes,
    expires_at: str,
) -> str:
    enc_key, mac_key = _derive_keys(clean_code, salt)
    aad = f"{code_digest}|{expires_at}".encode("ascii")
    expected_mac = hmac.new(mac_key, aad + salt + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(expected_mac, mac):
        raise ServiceError(ErrorCode.ACTION_NOT_AUTHORIZED, "迁移码无效、已过期或已使用")
    compressed = _xor_keystream(ciphertext, enc_key, salt)
    try:
        decompressor = zlib.decompressobj()
        raw_bytes = decompressor.decompress(compressed, MAX_PORTABLE_BUNDLE_BYTES + 1)
        raw_bytes += decompressor.flush(MAX_PORTABLE_BUNDLE_BYTES + 1 - len(raw_bytes))
    except zlib.error as exc:
        raise ServiceError(ErrorCode.INVALID_INPUT, "迁移载荷损坏，无法恢复") from exc
    if len(raw_bytes) > MAX_PORTABLE_BUNDLE_BYTES or decompressor.unconsumed_tail:
        raise ServiceError(ErrorCode.QUOTA_EXCEEDED, "迁移包超出 20 MiB 限制")
    return raw_bytes.decode("utf-8")


def _validate_draft(raw: Any, draft_sources: set[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("草案格式不正确")
    _keys(
        raw,
        {"id", "revision", "source", "plan", "updated_at"},
        {"id", "revision", "source", "plan", "updated_at"},
    )
    source = raw["source"]
    if not isinstance(source, str) or source not in draft_sources:
        raise ValueError("不支持的草案来源")
    return {
        "id": _identifier(raw["id"]),
        "revision": _int(raw["revision"], 1, 1_000_000),
        "source": source,
        "plan": validate_plan(raw["plan"]),
        "updated_at": _timestamp(raw["updated_at"], "updated_at"),
    }


def _validate_travelogue(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("游记草稿格式不正确")
    required = {
        "id",
        "trip_id",
        "base_revision",
        "basis_hash",
        "title",
        "evidence_ids",
        "blocks",
        "text",
        "warning",
        "revision",
        "reflection",
        "created_at",
        "updated_at",
    }
    _keys(raw, required, required)
    if not isinstance(raw["blocks"], list) or not 1 <= len(raw["blocks"]) <= 30:
        raise ValueError("游记事实块数量无效")
    if not isinstance(raw["evidence_ids"], list) or len(raw["evidence_ids"]) != len(raw["blocks"]):
        raise ValueError("游记事实索引不匹配")
    clean_blocks: list[dict[str, Any]] = []
    for block in raw["blocks"]:
        if not isinstance(block, dict):
            raise ValueError("游记事实块格式无效")
        block_keys = {
            "id",
            "location_id",
            "name",
            "date",
            "at_min",
            "stay_min",
            "entry_id",
            "source",
            "clause",
            "source_url",
            "current_access_blocked",
        }
        _keys(block, block_keys, block_keys)
        if type(block["current_access_blocked"]) is not bool:
            raise ValueError("游记访问标记无效")
        if block["source"] not in {"confirmed_journal", "explicit_visit_event"}:
            raise ValueError("游记事实来源无效")
        at_min = block["at_min"]
        if at_min is not None:
            _int(at_min, 0, 1440)
        stay_min = block["stay_min"]
        if stay_min is not None:
            _int(stay_min, 1, 1440)
        clean_blocks.append(
            {
                "id": _identifier(block["id"]),
                "location_id": _identifier(block["location_id"]),
                "name": _text(block["name"], "block name", 300, empty=False),
                "date": _text(block["date"], "block date", 20, empty=False),
                "at_min": at_min,
                "stay_min": stay_min,
                "entry_id": _identifier(block["entry_id"]) if block["entry_id"] else "",
                "source": block["source"],
                "clause": _text(block["clause"], "clause", 600, empty=False),
                "source_url": _text(block["source_url"], "source_url", 2048),
                "current_access_blocked": block["current_access_blocked"],
            }
        )
    item = {
        "id": _identifier(raw["id"]),
        "trip_id": _identifier(raw["trip_id"]),
        "base_revision": _int(raw["base_revision"], 1, 1_000_000),
        "basis_hash": _identifier(raw["basis_hash"], "basis_hash"),
        "title": _text(raw["title"], "title", 120, empty=False),
        "evidence_ids": [_identifier(eid) for eid in raw["evidence_ids"]],
        "blocks": clean_blocks,
        "text": _text(raw["text"], "text", 20_000, empty=False),
        "warning": _text(raw["warning"], "warning", 1000),
        "revision": _int(raw["revision"], 1, 1_000_000),
        "reflection": _text(raw["reflection"], "reflection", 3000),
        "created_at": _timestamp(raw["created_at"], "created_at"),
        "updated_at": _timestamp(raw["updated_at"], "updated_at"),
    }
    if len(_json(item).encode("utf-8")) > 32_000:
        raise ValueError("单份游记超过 32 KB 上限")
    return item


def export_portable_bundle(store: TravelogueStore, token: str) -> str:
    """Export all portable user data (Trips, drafts, wishlist, legacy trips, journal, photos, travelogues)."""
    with store._connection() as conn:
        owner = store._owner(conn, token)
        if not conn.in_transaction:
            conn.execute("BEGIN")
        wishlist = [
            _location(json.loads(row["body"]), strict=True)
            for row in conn.execute(
                "SELECT body FROM wishlist WHERE owner=? ORDER BY location_id",
                (owner,),
            )
        ]
        legacy_trips = [
            _trip(json.loads(row["body"]), strict=True)
            for row in conn.execute(
                "SELECT body FROM trips WHERE owner=? ORDER BY trip_id",
                (owner,),
            )
        ]
        personal_trips = [
            validate_archive(json.loads(row["body"]))
            for row in conn.execute(
                "SELECT body FROM personal_trips WHERE owner=? ORDER BY trip_id",
                (owner,),
            )
        ]
        drafts = [
            {
                "id": row["draft_id"],
                "revision": row["revision"],
                "source": row["source"],
                "plan": validate_plan(json.loads(row["body"])),
                "updated_at": row["updated_at"],
            }
            for row in conn.execute(
                "SELECT draft_id,revision,source,body,updated_at "
                "FROM personal_trip_drafts WHERE owner=? ORDER BY draft_id",
                (owner,),
            )
        ]
        journal = store._journal_payload(conn, owner)
        travelogues = [
            _validate_travelogue(json.loads(row["body"]))
            for row in conn.execute(
                "SELECT body FROM travelogue_drafts WHERE owner=? ORDER BY id",
                (owner,),
            )
        ]
    bundle = {
        "kind": PORTABLE_BUNDLE_KIND,
        "schema_version": PORTABLE_BUNDLE_VERSION,
        "wishlist": wishlist,
        "legacy_trips": legacy_trips,
        "personal_trips": personal_trips,
        "personal_trip_drafts": drafts,
        "journal": journal,
        "travelogues": travelogues,
    }
    encoded = _json(bundle)
    if len(encoded.encode("utf-8")) > MAX_PORTABLE_BUNDLE_BYTES:
        raise ServiceError(ErrorCode.QUOTA_EXCEEDED, "全量迁移包超过 20 MiB 上限，请先精简照片")
    return encoded


def _parse_and_validate_bundle(raw: str, draft_sources: set[str]) -> tuple[dict[str, Any], list[tuple[dict[str, Any], bytes]], str]:
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_PORTABLE_BUNDLE_BYTES:
        raise ValueError("全量迁移包不得超过 20 MiB")
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError("迁移包 JSON 格式无效") from exc
    expected_top = {
        "kind",
        "schema_version",
        "wishlist",
        "legacy_trips",
        "personal_trips",
        "personal_trip_drafts",
        "journal",
        "travelogues",
    }
    if (
        not isinstance(payload, dict)
        or payload.get("kind") != PORTABLE_BUNDLE_KIND
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != PORTABLE_BUNDLE_VERSION
        or set(payload) != expected_top
    ):
        raise ValueError("不支持的全量迁移包版本或字段")

    if not isinstance(payload["wishlist"], list) or len(payload["wishlist"]) > MAX_WISHLIST_ITEMS:
        raise ValueError("愿望清单数量超出上限")
    if not isinstance(payload["legacy_trips"], list) or len(payload["legacy_trips"]) > MAX_TRIPS:
        raise ValueError("旧版手册数量超出上限")
    if not isinstance(payload["personal_trips"], list) or len(payload["personal_trips"]) > MAX_TRIPS:
        raise ValueError("个人 Trip 数量超出上限")
    if not isinstance(payload["personal_trip_drafts"], list) or len(payload["personal_trip_drafts"]) > 8:
        raise ValueError("未保存草案数量超出上限")
    if not isinstance(payload["travelogues"], list) or len(payload["travelogues"]) > 100:
        raise ValueError("私人游记数量超出上限")

    wishlist = [_location(item, strict=True) for item in payload["wishlist"]]
    legacy_trips = [_trip(item, strict=True) for item in payload["legacy_trips"]]
    personal_trips = [validate_archive(item) for item in payload["personal_trips"]]
    drafts = [_validate_draft(item, draft_sources) for item in payload["personal_trip_drafts"]]
    travelogues = [_validate_travelogue(item) for item in payload["travelogues"]]

    if len({t["id"] for t in legacy_trips}) != len(legacy_trips):
        raise ValueError("旧版手册编号重复")
    if len({t["id"] for t in personal_trips}) != len(personal_trips):
        raise ValueError("个人 Trip 编号重复")
    if len({d["id"] for d in drafts}) != len(drafts):
        raise ValueError("未保存草案编号重复")
    if len({tv["id"] for tv in travelogues}) != len(travelogues):
        raise ValueError("私人游记编号重复")

    trip_ids_in_bundle = {t["id"] for t in personal_trips}
    if any(tv["trip_id"] not in trip_ids_in_bundle for tv in travelogues):
        raise ValueError("私人游记引用了迁移包中不存在的 Trip")

    journal_raw = payload["journal"]
    if not isinstance(journal_raw, dict):
        raise ValueError("巡礼记录模块格式无效")
    _keys(
        journal_raw,
        {"schema_version", "entries", "photos", "preferences", "deleted_sources"},
        {"schema_version", "entries", "photos", "preferences", "deleted_sources"},
    )
    if (
        type(journal_raw["schema_version"]) is not int
        or journal_raw["schema_version"] != 1
        or not isinstance(journal_raw["entries"], list)
        or len(journal_raw["entries"]) > 500
        or not isinstance(journal_raw["photos"], list)
        or len(journal_raw["photos"]) > 50
        or not isinstance(journal_raw["deleted_sources"], list)
    ):
        raise ValueError("巡礼记录或照片数量超出上限")
    if len(_json(journal_raw).encode("utf-8")) > MAX_JOURNAL_BACKUP:
        raise ValueError("巡礼记录与照片部分超过 16 MiB 上限")

    entries = [validate_entry(item) for item in journal_raw["entries"]]
    entry_ids = {e["id"] for e in entries}
    if len(entry_ids) != len(entries):
        raise ValueError("巡礼足迹编号重复")
    prefs = validate_preferences(journal_raw["preferences"])
    deleted_sources = [_text(item, "source key", 400) for item in journal_raw["deleted_sources"]]

    photos: list[tuple[dict[str, Any], bytes]] = []
    seen_photos: set[str] = set()
    for photo_item in journal_raw["photos"]:
        if not isinstance(photo_item, dict):
            raise ValueError("照片记录格式无效")
        _keys(
            photo_item,
            {"id", "entry_id", "scene_id", "taken_on", "rights", "scope", "caption", "data"},
            {"id", "entry_id", "scene_id", "taken_on", "rights", "scope", "caption", "data"},
        )
        meta = validate_photo({k: v for k, v in photo_item.items() if k != "data"})
        if meta["id"] in seen_photos or meta["entry_id"] not in entry_ids:
            raise ValueError("照片编号重复或缺少归属足迹")
        seen_photos.add(meta["id"])
        image = clean_photo(base64.b64decode(photo_item["data"], validate=True))
        photos.append((meta, image))

    canonical = {
        "wishlist": sorted(wishlist, key=lambda x: x["id"]),
        "legacy_trips": sorted(legacy_trips, key=lambda x: x["id"]),
        "personal_trips": sorted(personal_trips, key=lambda x: x["id"]),
        "personal_trip_drafts": sorted(drafts, key=lambda x: x["id"]),
        "entries": sorted(entries, key=lambda x: x["id"]),
        "photos": sorted(
            [{**m, "sha256": hashlib.sha256(img).hexdigest()} for m, img in photos],
            key=lambda x: x["id"],
        ),
        "deleted_sources": sorted(set(deleted_sources)),
        "travelogues": sorted(travelogues, key=lambda x: x["id"]),
    }
    digest = hashlib.sha256(_json(canonical).encode("utf-8")).hexdigest()
    parsed = {
        "wishlist": wishlist,
        "legacy_trips": legacy_trips,
        "personal_trips": personal_trips,
        "personal_trip_drafts": drafts,
        "entries": entries,
        "preferences": prefs,
        "deleted_sources": deleted_sources,
        "travelogues": travelogues,
    }
    return parsed, photos, digest


def _remap_source_key(source_key: str, trip_map: dict[str, str]) -> str:
    if not source_key:
        return ""
    parts = source_key.split(":", 1)
    if len(parts) == 2 and parts[0] in trip_map:
        return f"{trip_map[parts[0]]}:{parts[1]}"
    return ""


def _apply_validated_bundle(
    store: TravelogueStore,
    conn: sqlite3.Connection,
    owner: str,
    parsed: dict[str, Any],
    photos: list[tuple[dict[str, Any], bytes]],
    digest: str,
    catalog: dict[str, Any] | None,
) -> dict[str, Any]:
    if conn.execute(
        "SELECT 1 FROM portable_bundle_imports WHERE owner=? AND digest=?",
        (owner, digest),
    ).fetchone():
        return {
            "already_imported": True,
            "digest": digest,
            "personal_trips_added": 0,
            "drafts_added": 0,
            "entries_added": 0,
            "photos_added": 0,
            "travelogues_added": 0,
            "wishlist_added": 0,
            "legacy_trips_added": 0,
        }

    wishlist = parsed["wishlist"]
    legacy_trips = parsed["legacy_trips"]
    personal_trips = parsed["personal_trips"]
    drafts = parsed["personal_trip_drafts"]
    entries = parsed["entries"]
    prefs = parsed["preferences"]
    deleted_sources = parsed["deleted_sources"]
    travelogues = parsed["travelogues"]

    existing_wishes = {
        row[0] for row in conn.execute("SELECT location_id FROM wishlist WHERE owner=?", (owner,))
    }
    if len(existing_wishes | {item["id"] for item in wishlist}) > MAX_WISHLIST_ITEMS:
        raise ValueError("导入后愿望清单超出上限")
    if (
        conn.execute("SELECT count(*) FROM trips WHERE owner=?", (owner,)).fetchone()[0]
        + len(legacy_trips)
        > MAX_TRIPS
    ):
        raise ValueError("导入后旧版手册超出上限")
    if (
        conn.execute("SELECT count(*) FROM personal_trips WHERE owner=?", (owner,)).fetchone()[0]
        + len(personal_trips)
        > MAX_TRIPS
    ):
        raise ValueError("导入后个人 Trip 超出上限")
    if (
        conn.execute(
            "SELECT count(*) FROM personal_trip_drafts WHERE owner=?",
            (owner,),
        ).fetchone()[0]
        + len(drafts)
        > store.MAX_DRAFTS
    ):
        raise ValueError("导入后未保存草案超出 8 份上限，请先清理草案")
    if (
        conn.execute("SELECT count(*) FROM journal_entries WHERE owner=?", (owner,)).fetchone()[0]
        + len(entries)
        > 500
        or conn.execute("SELECT count(*) FROM journal_photos WHERE owner=?", (owner,)).fetchone()[0]
        + len(photos)
        > 50
    ):
        raise ValueError("导入后巡礼足迹或照片超出上限")
    if (
        conn.execute("SELECT count(*) FROM travelogue_drafts WHERE owner=?", (owner,)).fetchone()[0]
        + len(travelogues)
        > 100
    ):
        raise ValueError("导入后私人游记超出 100 份上限")

    existing_trip_ids = {
        row[0] for row in conn.execute("SELECT trip_id FROM personal_trips WHERE owner=?", (owner,))
    }
    existing_draft_ids = {
        row[0]
        for row in conn.execute("SELECT draft_id FROM personal_trip_drafts WHERE owner=?", (owner,))
    }
    existing_legacy_ids = {
        row[0] for row in conn.execute("SELECT trip_id FROM trips WHERE owner=?", (owner,))
    }
    existing_entry_ids = {
        row[0] for row in conn.execute("SELECT id FROM journal_entries WHERE owner=?", (owner,))
    }
    existing_photo_ids = {
        row[0] for row in conn.execute("SELECT id FROM journal_photos WHERE owner=?", (owner,))
    }
    existing_travelogue_ids = {
        row[0] for row in conn.execute("SELECT id FROM travelogue_drafts WHERE owner=?", (owner,))
    }

    now = _now()
    wishlist_added = 0
    for point in wishlist:
        cur = conn.execute(
            "INSERT OR IGNORE INTO wishlist VALUES(?,?,?,?)",
            (owner, point["id"], _json(point), now),
        )
        wishlist_added += cur.rowcount

    for ltrip in legacy_trips:
        copy_legacy = deepcopy(ltrip)
        if copy_legacy["id"] in existing_legacy_ids:
            copy_legacy["id"] = uuid.uuid4().hex
        existing_legacy_ids.add(copy_legacy["id"])
        conn.execute("INSERT INTO trips VALUES(?,?,?)", (owner, copy_legacy["id"], _json(copy_legacy)))

    trip_map: dict[str, str] = {}
    stored_trips: dict[str, dict[str, Any]] = {}
    for ptrip in personal_trips:
        copy_trip = deepcopy(ptrip)
        old_id = copy_trip["id"]
        new_id = uuid.uuid4().hex if (old_id in existing_trip_ids or old_id in existing_draft_ids) else old_id
        copy_trip["id"] = new_id
        existing_trip_ids.add(new_id)
        trip_map[old_id] = new_id
        stored_trips[new_id] = copy_trip
        conn.execute("INSERT INTO personal_trips VALUES(?,?,?)", (owner, new_id, _json(copy_trip)))

    for draft in drafts:
        copy_draft = deepcopy(draft)
        new_draft_id = (
            uuid.uuid4().hex
            if (copy_draft["id"] in existing_draft_ids or copy_draft["id"] in existing_trip_ids)
            else copy_draft["id"]
        )
        existing_draft_ids.add(new_draft_id)
        conn.execute(
            "INSERT INTO personal_trip_drafts VALUES(?,?,?,?,?,?)",
            (
                owner,
                new_draft_id,
                copy_draft["revision"],
                copy_draft["source"],
                _json(copy_draft["plan"]),
                copy_draft["updated_at"],
            ),
        )

    entry_map: dict[str, str] = {}
    for entry in entries:
        copy_entry = deepcopy(entry)
        old_eid = copy_entry["id"]
        new_eid = uuid.uuid4().hex if old_eid in existing_entry_ids else old_eid
        existing_entry_ids.add(new_eid)
        entry_map[old_eid] = new_eid
        mapped_trip_id = trip_map.get(copy_entry["trip_id"], "") if copy_entry["trip_id"] else ""
        mapped_source = _remap_source_key(copy_entry["source_key"], trip_map)
        copy_entry.update(id=new_eid, trip_id=mapped_trip_id, source_key=mapped_source)
        conn.execute("INSERT INTO journal_entries VALUES(?,?,?)", (owner, new_eid, _json(copy_entry)))

    for meta, image in photos:
        copy_meta = deepcopy(meta)
        new_pid = uuid.uuid4().hex if copy_meta["id"] in existing_photo_ids else copy_meta["id"]
        existing_photo_ids.add(new_pid)
        copy_meta.update(id=new_pid, entry_id=entry_map[copy_meta["entry_id"]], scope="private")
        conn.execute(
            "INSERT INTO journal_photos VALUES(?,?,?,?,?)",
            (owner, new_pid, copy_meta["entry_id"], _json(copy_meta), image),
        )

    current_prefs = store._prefs(conn, owner)
    known_follows = {(f["kind"], f["id"]) for f in current_prefs["follows"]}
    current_prefs["follows"] += [
        f for f in prefs["follows"] if (f["kind"], f["id"]) not in known_follows
    ]
    current_prefs["dismissed"] = list(
        dict.fromkeys(current_prefs["dismissed"] + prefs["dismissed"])
    )
    validate_preferences(current_prefs)
    conn.execute(
        "INSERT INTO journal_preferences VALUES(?,?) "
        "ON CONFLICT(owner) DO UPDATE SET body=excluded.body",
        (owner, _json(current_prefs)),
    )

    for key in deleted_sources:
        remapped = _remap_source_key(key, trip_map) or key
        conn.execute("INSERT OR IGNORE INTO journal_tombstones VALUES(?,?)", (owner, remapped))

    for tv in travelogues:
        copy_tv = deepcopy(tv)
        new_tv_id = uuid.uuid4().hex if copy_tv["id"] in existing_travelogue_ids else copy_tv["id"]
        existing_travelogue_ids.add(new_tv_id)
        old_tid = copy_tv["trip_id"]
        new_tid = trip_map[old_tid]
        id_changed = new_tid != old_tid or any(
            b["entry_id"] and entry_map.get(b["entry_id"], b["entry_id"]) != b["entry_id"]
            for b in copy_tv["blocks"]
        )
        new_blocks: list[dict[str, Any]] = []
        new_eids: list[str] = []
        for block in copy_tv["blocks"]:
            b_copy = deepcopy(block)
            if b_copy["entry_id"]:
                b_copy["entry_id"] = entry_map.get(b_copy["entry_id"], "")
            if new_tid != old_tid:
                b_copy["id"] = "fact:" + fingerprint([new_tid, b_copy["date"], b_copy["location_id"]])[:32]
            new_blocks.append(b_copy)
            new_eids.append(b_copy["id"])
        copy_tv.update(id=new_tv_id, trip_id=new_tid, blocks=new_blocks, evidence_ids=new_eids)
        if id_changed and catalog is not None and new_tid in stored_trips:
            copy_tv["basis_hash"] = trip_facts(conn, owner, stored_trips[new_tid], catalog)["basis_hash"]
        store._write_draft(conn, owner, copy_tv)

    store._check_portable_size(conn, owner)
    store._journal_size(conn, owner)
    conn.execute("INSERT INTO portable_bundle_imports VALUES(?,?,?)", (owner, digest, now))
    store._event(
        conn,
        owner,
        "restore_backup",
        metadata={
            "wishlist_count": wishlist_added,
            "trip_count": len(legacy_trips) + len(personal_trips),
        },
    )
    return {
        "already_imported": False,
        "digest": digest,
        "personal_trips_added": len(personal_trips),
        "drafts_added": len(drafts),
        "entries_added": len(entries),
        "photos_added": len(photos),
        "travelogues_added": len(travelogues),
        "wishlist_added": wishlist_added,
        "legacy_trips_added": len(legacy_trips),
    }


def import_portable_bundle(
    store: TravelogueStore,
    token: str,
    raw: str,
    *,
    request_id: str = "",
    catalog: dict[str, Any] | None = None,
    preview: bool = False,
) -> dict[str, Any]:
    """Validate and atomically import a unified cross-device bundle with idempotency receipt."""
    parsed, photos, digest = _parse_and_validate_bundle(raw, store.DRAFT_SOURCES)
    if preview:
        with store._connection() as conn:
            owner = store._owner(conn, token)
            already = bool(
                conn.execute(
                    "SELECT 1 FROM portable_bundle_imports WHERE owner=? AND digest=?",
                    (owner, digest),
                ).fetchone()
            )
        return {
            "digest": digest,
            "already_imported": already,
            "counts": {
                "personal_trips": len(parsed["personal_trips"]),
                "drafts": len(parsed["personal_trip_drafts"]),
                "entries": len(parsed["entries"]),
                "photos": len(photos),
                "travelogues": len(parsed["travelogues"]),
                "wishlist": len(parsed["wishlist"]),
                "legacy_trips": len(parsed["legacy_trips"]),
            },
        }

    req_id = _identifier(request_id) if request_id else uuid.uuid4().hex
    signature = fingerprint(["bundle_import", digest])
    with store.atomic() as conn:
        owner = store._owner(conn, token)
        receipt = conn.execute(
            "SELECT signature,result FROM portable_migration_receipts WHERE owner=? AND request_id=?",
            (owner, req_id),
        ).fetchone()
        if receipt:
            if receipt[0] != signature:
                raise ServiceError(ErrorCode.IDEMPOTENCY_CONFLICT, "同一迁移请求不能更换文件内容")
            return json.loads(receipt[1])
        result = _apply_validated_bundle(store, conn, owner, parsed, photos, digest, catalog)
        conn.execute(
            "INSERT INTO portable_migration_receipts VALUES(?,?,?,?)",
            (owner, req_id, signature, _json(result)),
        )
        return result


def create_sync_code(
    store: TravelogueStore,
    token: str,
    *,
    ttl_seconds: int = SYNC_CODE_TTL_SECONDS,
) -> dict[str, Any]:
    """Create a 10-minute one-time encrypted sync code without persisting raw code or bearer token."""
    if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 1800:
        raise ServiceError(ErrorCode.INVALID_INPUT, "迁移码有效期需在 1 至 30 分钟之间")
    raw_bundle = export_portable_bundle(store, token)
    now_dt = _utc_now()
    now_iso = now_dt.isoformat(timespec="microseconds")
    expires_iso = (now_dt + timedelta(seconds=ttl_seconds)).isoformat(timespec="microseconds")

    clean_code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LEN))
    code_digest, salt, ciphertext, mac = _encrypt_bundle(clean_code, raw_bundle, expires_iso)

    with store.atomic() as conn:
        owner = store._owner(conn, token)
        conn.execute(
            "DELETE FROM portable_sync_codes WHERE expires_at <= ? OR consumed_at != ''",
            (now_iso,),
        )
        active_count = conn.execute(
            "SELECT count(*) FROM portable_sync_codes WHERE source_owner=? AND consumed_at='' AND expires_at > ?",
            (owner, now_iso),
        ).fetchone()[0]
        if active_count >= MAX_ACTIVE_SYNC_CODES:
            raise ServiceError(
                ErrorCode.QUOTA_EXCEEDED,
                "当前未使用的有效迁移码已达 5 个上限，请使用已有迁移码或稍候再试",
            )
        conn.execute(
            "INSERT INTO portable_sync_codes VALUES(?,?,?,?,?,?,?,'')",
            (code_digest, owner, salt, ciphertext, mac, now_iso, expires_iso),
        )
    return {
        "code": _format_sync_code(clean_code),
        "expires_at": expires_iso,
        "ttl_seconds": ttl_seconds,
    }


def redeem_sync_code(
    store: TravelogueStore,
    token: str,
    raw_code: str,
    *,
    request_id: str,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Redeem a short-lived one-time sync code atomically and wipe the encrypted payload."""
    req_id = _identifier(request_id)
    clean_code = _normalize_sync_code(raw_code)
    code_digest = _sync_code_digest(clean_code)
    signature = fingerprint(["redeem_sync_code", code_digest])
    now_iso = _utc_now().isoformat(timespec="microseconds")

    with store.atomic() as conn:
        owner = store._owner(conn, token)
        receipt = conn.execute(
            "SELECT signature,result FROM portable_migration_receipts WHERE owner=? AND request_id=?",
            (owner, req_id),
        ).fetchone()
        if receipt:
            if receipt[0] != signature:
                raise ServiceError(ErrorCode.IDEMPOTENCY_CONFLICT, "同一迁移请求不能更换迁移码")
            return json.loads(receipt[1])

        row = conn.execute(
            "SELECT salt,ciphertext,mac,expires_at,consumed_at "
            "FROM portable_sync_codes WHERE code_digest=?",
            (code_digest,),
        ).fetchone()
        if not row or row["consumed_at"] != "" or str(row["expires_at"]) <= now_iso:
            conn.execute(
                "DELETE FROM portable_sync_codes WHERE expires_at <= ?",
                (now_iso,),
            )
            raise ServiceError(
                ErrorCode.ACTION_NOT_AUTHORIZED,
                "迁移码不存在、已使用或已超过有效期，请在原设备重新生成",
            )

        raw_bundle = _decrypt_bundle(
            clean_code,
            code_digest,
            bytes(row["salt"]),
            bytes(row["ciphertext"]),
            bytes(row["mac"]),
            str(row["expires_at"]),
        )
        parsed, photos, digest = _parse_and_validate_bundle(raw_bundle, store.DRAFT_SOURCES)
        result = _apply_validated_bundle(store, conn, owner, parsed, photos, digest, catalog)
        conn.execute(
            "UPDATE portable_sync_codes SET ciphertext=?, mac=?, consumed_at=? WHERE code_digest=?",
            (b"", b"", now_iso, code_digest),
        )
        conn.execute(
            "INSERT INTO portable_migration_receipts VALUES(?,?,?,?)",
            (owner, req_id, signature, _json(result)),
        )
        return result
