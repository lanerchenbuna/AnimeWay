"""Private evidence-bound prose and explicitly reviewed, revocable public copies."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import uuid

from core.after_trip import AfterTripService, trip_facts
from core.agent_store import fingerprint
from core.journal_store import JournalStore
from core.place_links import blocked
from core.private_store import _identifier, _json, _now, _text
from core.service_errors import ErrorCode, ServiceError
from core.trip import _keys


class TravelogueStore(JournalStore):
    def __init__(self, path: str | Path | None = None) -> None:
        super().__init__(path)
        with self.atomic() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS travelogue_schema(version INTEGER NOT NULL)")
            row = conn.execute("SELECT version FROM travelogue_schema").fetchone()
            if row and row[0] != 1:
                raise ServiceError(ErrorCode.STORAGE_UNAVAILABLE, "游记数据版本不兼容，原数据保留")
            if not row:
                conn.execute("INSERT INTO travelogue_schema VALUES(1)")
            conn.execute("CREATE TABLE IF NOT EXISTS travelogue_drafts(owner TEXT NOT NULL,id TEXT NOT NULL,trip_id TEXT NOT NULL,body TEXT NOT NULL,PRIMARY KEY(owner,id),FOREIGN KEY(owner,trip_id) REFERENCES personal_trips(owner,trip_id) ON DELETE CASCADE)")
            conn.execute("CREATE TABLE IF NOT EXISTS travelogue_shares(share_id TEXT PRIMARY KEY REFERENCES route_shares(id) ON DELETE CASCADE,owner TEXT NOT NULL,draft_id TEXT NOT NULL,revision INTEGER NOT NULL,basis_hash TEXT NOT NULL,FOREIGN KEY(owner,draft_id) REFERENCES travelogue_drafts(owner,id) ON DELETE CASCADE)")
            conn.execute("CREATE TABLE IF NOT EXISTS travelogue_receipts(owner TEXT NOT NULL REFERENCES identities(owner),request_id TEXT NOT NULL,signature TEXT NOT NULL,result TEXT NOT NULL,PRIMARY KEY(owner,request_id))")
            conn.execute("CREATE TABLE IF NOT EXISTS migration_schema(version INTEGER NOT NULL)")
            mrow = conn.execute("SELECT version FROM migration_schema").fetchone()
            if mrow and mrow[0] != 1:
                raise ServiceError(ErrorCode.STORAGE_UNAVAILABLE, "跨设备迁移表版本不兼容，原数据保留")
            if not mrow:
                conn.execute("INSERT INTO migration_schema VALUES(1)")
            conn.execute("CREATE TABLE IF NOT EXISTS portable_bundle_imports(owner TEXT NOT NULL REFERENCES identities(owner),digest TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(owner,digest))")
            conn.execute("CREATE TABLE IF NOT EXISTS portable_migration_receipts(owner TEXT NOT NULL REFERENCES identities(owner),request_id TEXT NOT NULL,signature TEXT NOT NULL,result TEXT NOT NULL,PRIMARY KEY(owner,request_id))")
            conn.execute("CREATE TABLE IF NOT EXISTS portable_sync_codes(code_digest TEXT PRIMARY KEY,source_owner TEXT NOT NULL REFERENCES identities(owner),salt BLOB NOT NULL,ciphertext BLOB NOT NULL,mac BLOB NOT NULL,created_at TEXT NOT NULL,expires_at TEXT NOT NULL,consumed_at TEXT NOT NULL DEFAULT '')")

    @staticmethod
    def _draft(conn: sqlite3.Connection, owner: str, draft_id: str) -> dict:
        row = conn.execute("SELECT body FROM travelogue_drafts WHERE owner=? AND id=?", (owner, _identifier(draft_id))).fetchone()
        if not row:
            raise ServiceError(ErrorCode.NOT_FOUND, "找不到此身份的私人游记")
        return json.loads(row[0])

    def travelogues(self, token: str, trip_id: str) -> list[dict]:
        with self._connection() as conn:
            owner = self._owner(conn, token)
            if not self.get_personal_trip(token, trip_id):
                raise ServiceError(ErrorCode.NOT_FOUND, "找不到此身份的行程")
            return [json.loads(r[0]) for r in conn.execute("SELECT body FROM travelogue_drafts WHERE owner=? AND trip_id=? ORDER BY id", (owner, trip_id))]

    def travelogue_shares(self, token: str, trip_id: str, catalog: dict) -> list[dict]:
        with self._connection() as conn:
            owner = self._owner(conn, token)
            return [{**dict(r), "available": bool(r["active"] and public_travelogue_valid(conn, owner, r["id"], catalog))}
                    for r in conn.execute("SELECT s.id,s.active,t.draft_id FROM route_shares s JOIN travelogue_shares t ON s.id=t.share_id WHERE s.owner=? AND s.trip_id=?", (owner, trip_id))]

    def create_travelogue(self, token: str, preview: dict, catalog: dict) -> dict:
        _keys(preview, {"trip_id", "base_revision", "basis_hash", "title", "evidence_ids", "blocks", "text", "warning"},
              {"trip_id", "base_revision", "basis_hash", "title", "evidence_ids", "blocks", "text", "warning"})
        with self.atomic() as conn:
            owner = self._owner(conn, token)
            current = AfterTripService(self, catalog).preview(token, preview["trip_id"], preview["base_revision"], preview["evidence_ids"])
            if current != preview:
                raise ServiceError(ErrorCode.PROPOSAL_STALE, "确认事实或资料已变化，请重新整理游记")
            if conn.execute("SELECT count(*) FROM travelogue_drafts WHERE owner=?", (owner,)).fetchone()[0] >= 100:
                raise ServiceError(ErrorCode.QUOTA_EXCEEDED, "最多保存 100 份私人游记，请先下载整理")
            item = {**deepcopy(preview), "id": uuid.uuid4().hex, "revision": 1, "reflection": "", "created_at": _now(), "updated_at": _now()}
            self._write_draft(conn, owner, item)
            return item

    @staticmethod
    def _write_draft(conn: sqlite3.Connection, owner: str, item: dict) -> None:
        body = _json(item)
        if len(body.encode()) > 32_000:
            raise ServiceError(ErrorCode.QUOTA_EXCEEDED, "私人游记超过 32 KB，请减少所选事实")
        conn.execute("INSERT INTO travelogue_drafts VALUES(?,?,?,?) ON CONFLICT(owner,id) DO UPDATE SET body=excluded.body", (owner, item["id"], item["trip_id"], body))

    def edit_travelogue(self, token: str, draft_id: str, revision: int, *, title: str, reflection: str) -> dict:
        with self.atomic() as conn:
            owner = self._owner(conn, token)
            item = self._draft(conn, owner, draft_id)
            if type(revision) is not int or revision != item["revision"]:
                raise ServiceError(ErrorCode.VERSION_CONFLICT, "游记已更新，请重新载入")
            item.update(title=_text(title, "private title", 120, empty=False), reflection=_text(reflection, "private reflection", 3000),
                        revision=revision + 1, updated_at=_now())
            self._write_draft(conn, owner, item)
            self._revoke_travelogue(conn, owner, draft_id)
            return item

    @staticmethod
    def _revoke_travelogue(conn: sqlite3.Connection, owner: str, draft_id: str) -> None:
        conn.execute("UPDATE route_shares SET active=0 WHERE owner=? AND id IN (SELECT share_id FROM travelogue_shares WHERE owner=? AND draft_id=?)", (owner, owner, draft_id))

    def delete_travelogue(self, token: str, draft_id: str, revision: int) -> None:
        with self.atomic() as conn:
            owner = self._owner(conn, token)
            item = self._draft(conn, owner, draft_id)
            if type(revision) is not int or revision != item["revision"]:
                raise ServiceError(ErrorCode.VERSION_CONFLICT, "游记已更新，请重新载入后删除")
            self._revoke_travelogue(conn, owner, draft_id)
            conn.execute("DELETE FROM travelogue_drafts WHERE owner=? AND id=?", (owner, draft_id))

    def preview_travelogue_share(self, token: str, draft_id: str, revision: int, catalog: dict, *, photo_ids: list[str] | None = None) -> dict:
        with self.atomic() as conn:
            owner = self._owner(conn, token)
            item = self._draft(conn, owner, draft_id)
            if type(revision) is not int or revision != item["revision"]:
                raise ServiceError(ErrorCode.VERSION_CONFLICT, "游记已更新，请重新预览")
            trip = self.get_personal_trip(token, item["trip_id"])
            facts = trip_facts(conn, owner, trip, catalog)
            if facts["basis_hash"] != item["basis_hash"]:
                raise ServiceError(ErrorCode.PROPOSAL_STALE, "原到访或资料已变化，请重新生成游记；旧草稿可私密查看")
            ids = photo_ids or []
            if not isinstance(ids, list) or len(ids) > 4 or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
                raise ServiceError(ErrorCode.INVALID_INPUT, "最多明确选择四张本人照片")
            photos = {p["id"]: p for p in self.photos(token)}
            selected_entries = {b["entry_id"] for b in item["blocks"] if b["entry_id"]}
            for pid in ids:
                p = photos.get(pid)
                if not p or p["entry_id"] not in selected_entries or p["rights"] != "own" or p["scope"] != "share_allowed":
                    raise ServiceError(ErrorCode.ACTION_NOT_AUTHORIZED, "只能公开所选确认记录中明确允许分享的本人照片")
            points = {p["id"]: p for p in catalog["locations"]}
            if any(blocked(points.get(b["location_id"])) for b in item["blocks"]):
                raise ServiceError(ErrorCode.PROPOSAL_STALE, "所选历史地点当前已撤下或不宜访问，私人记录保留，公开副本暂停")
            days = [{"day": i, "stops": [{"location_id": b["location_id"], "name": points[b["location_id"]]["name"],
                    "stay_min": b["stay_min"], "required": False} for b in item["blocks"] if b["date"] == day]}
                    for i, day in enumerate(sorted({b["date"] for b in item["blocks"]}), 1)]
            text = "\n".join(b["clause"] for b in item["blocks"])
            return {"kind": "travelogue", "title": item["title"], "text": _text(text, "public confirmed text", 1200),
                "destination_id": "tokyo", "days": days, "photo_ids": ids,
                "warning": "仅回顾用户明确确认的到访；不自动附带原旅行日期、现场时刻或私人感想，标题按用户核对的内容公开，不保证当前访问或交通。复制后仅为新的计划选择。",
                "photo_checks": {pid: hashlib.sha256(photos[pid]["image"]).hexdigest() for pid in ids},
                "draft_id": item["id"], "draft_revision": item["revision"], "basis_hash": item["basis_hash"]}

    def publish_travelogue(self, token: str, draft_id: str, revision: int, preview: dict, catalog: dict, *, request_id: str) -> dict:
        request_id = _identifier(request_id)
        signature = fingerprint([draft_id, revision, preview])
        with self.atomic() as conn:
            owner = self._owner(conn, token)
            receipt = conn.execute("SELECT signature,result FROM travelogue_receipts WHERE owner=? AND request_id=?", (owner, request_id)).fetchone()
            if receipt:
                if signature != receipt[0]:
                    raise ServiceError(ErrorCode.IDEMPOTENCY_CONFLICT, "同一公开请求不能修改内容")
                return json.loads(receipt[1])
            if (conn.execute("SELECT count(*) FROM route_shares WHERE owner=? AND active=1", (owner,)).fetchone()[0] >= 20
                    or conn.execute("SELECT count(*) FROM travelogue_receipts WHERE owner=?", (owner,)).fetchone()[0] >= 1000):
                raise ServiceError(ErrorCode.QUOTA_EXCEEDED, "分享或收据已达上限，请整理已有分享")
            clean = self.preview_travelogue_share(token, draft_id, revision, catalog, photo_ids=preview.get("photo_ids"))
            if clean != preview:
                raise ServiceError(ErrorCode.PROPOSAL_STALE, "公开内容或照片已变化，请重新预览")
            item = self._draft(conn, owner, draft_id)
            public = {k: clean[k] for k in ("kind", "title", "text", "destination_id", "days", "photo_ids", "warning")}
            sid = secrets.token_urlsafe(24)
            conn.execute("INSERT INTO route_shares VALUES(?,?,?,?,1,?)", (sid, owner, item["trip_id"], _json(public), _now()))
            conn.execute("INSERT INTO travelogue_shares VALUES(?,?,?,?,?)", (sid, owner, draft_id, revision, clean["basis_hash"]))
            result = {"share_id": sid, "draft_id": draft_id, "revision": revision}
            conn.execute("INSERT INTO travelogue_receipts VALUES(?,?,?,?)", (owner, request_id, signature, _json(result)))
            self._metric(conn, owner, "share_published", sid)
            return result

    def export_portable_bundle(self, token: str) -> str:
        from core.migration import export_portable_bundle

        return export_portable_bundle(self, token)

    def import_portable_bundle(
        self,
        token: str,
        raw: str,
        *,
        request_id: str = "",
        catalog: dict | None = None,
        preview: bool = False,
    ) -> dict:
        from core.migration import import_portable_bundle

        return import_portable_bundle(
            self,
            token,
            raw,
            request_id=request_id,
            catalog=catalog,
            preview=preview,
        )

    def create_sync_code(self, token: str, *, ttl_seconds: int = 600) -> dict:
        from core.migration import create_sync_code

        return create_sync_code(self, token, ttl_seconds=ttl_seconds)

    def redeem_sync_code(
        self,
        token: str,
        code: str,
        *,
        request_id: str,
        catalog: dict | None = None,
    ) -> dict:
        from core.migration import redeem_sync_code

        return redeem_sync_code(self, token, code, request_id=request_id, catalog=catalog)


def public_travelogue_valid(conn: sqlite3.Connection, owner: str, share_id: str, catalog: dict) -> bool:
    """Called by the existing public reader; private identifiers never reach output."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='travelogue_shares'").fetchone():
        return False
    binding = conn.execute("SELECT draft_id,revision,basis_hash FROM travelogue_shares WHERE owner=? AND share_id=?", (owner, share_id)).fetchone()
    if not binding:
        return False
    row = conn.execute("SELECT body,trip_id FROM travelogue_drafts WHERE owner=? AND id=?", (owner, binding[0])).fetchone()
    if not row or json.loads(row[0])["revision"] != binding[1]:
        return False
    trip = conn.execute("SELECT body FROM personal_trips WHERE owner=? AND trip_id=?", (owner, row[1])).fetchone()
    return bool(trip and trip_facts(conn, owner, json.loads(trip[0]), catalog)["basis_hash"] == binding[2])
