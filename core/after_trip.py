"""Confirmed Trip evidence, private travelogues and minimal model projections."""
from __future__ import annotations

from copy import deepcopy
import json
import sqlite3

from core.agent_store import catalog_fingerprint, fingerprint
from core.journal import recommendations, today
from core.place_links import blocked, trip_eligible
from core.service_errors import ErrorCode, ServiceError
from core.trip_store import TripStore


def trip_facts(conn: sqlite3.Connection, owner: str, trip: dict, catalog: dict) -> dict:
    """Journal revocations/deletions override archived event confirmation for prose."""
    dates = {d["date"] for d in trip["plan"]["days"]}
    points = {p["id"]: p for p in catalog["locations"]}
    entries = [json.loads(r[0]) for r in conn.execute("SELECT body FROM journal_entries WHERE owner=?", (owner,))]
    relevant = [e for e in entries if e["trip_id"] == trip["id"] and e["date"] in dates and e["date"] <= today().isoformat()]
    canonical = {(e["date"], e["location_id"]): e for e in sorted(relevant, key=lambda e: (e["updated_at"], e["revision"], e["id"]))}
    deleted = {r[0] for r in conn.execute("SELECT source_key FROM journal_tombstones WHERE owner=?", (owner,)) if r[0].startswith(trip["id"] + ":")}
    visits = {(e["date"], e["location_id"]): e for e in trip["events"] if e["kind"] == "visit" and e["date"] <= today().isoformat()}
    evidence, suppressed = [], 0
    for day, location in sorted(set(visits) | set(canonical)):
        entry, event = canonical.get((day, location)), visits.get((day, location))
        source_key = f"{trip['id']}:{day}:{location}"
        if (entry and not entry["confirmed"]) or (not entry and source_key in deleted):
            suppressed += 1
            continue
        point = points.get(location, {})
        name = point.get("name", "原地点 " + location)
        at_min = event["at_min"] if event else None
        stay_min = entry["stay_min"] if entry else None
        clause = f"我确认到访了{name}。"
        if stay_min is not None:
            clause += f"我记录的实际停留时间为 {stay_min} 分钟。"
        evidence.append({"id": "fact:" + fingerprint([trip["id"], day, location])[:32],
            "location_id": location, "name": name, "date": day, "at_min": at_min, "stay_min": stay_min,
            "entry_id": entry["id"] if entry else "", "source": "confirmed_journal" if entry else "explicit_visit_event",
            "clause": clause, "source_url": point.get("source_url", ""), "current_access_blocked": blocked(point or None)})
    evidence.sort(key=lambda e: (e["date"], e["at_min"] if e["at_min"] is not None else 1440, e["id"]))
    basis = fingerprint({"trip_revision": trip["revision"], "events": trip["events"], "state": trip["state"],
        "entries": [{k: e[k] for k in ("id", "revision", "date", "location_id", "confirmed", "stay_min")} for e in sorted(relevant, key=lambda e: e["id"])],
        "deleted": sorted(deleted), "catalog": catalog_fingerprint(catalog), "facts": evidence})
    counts = {kind: sum(e["kind"] == kind and e["date"] <= today().isoformat() for e in trip["events"]) for kind in ("visit", "skip", "closed")}
    planned = sum(len(d["stops"]) for d in trip["plan"]["days"])
    return {"trip_id": trip["id"], "revision": trip["revision"], "state": trip["state"], "basis_hash": basis,
        "evidence": evidence, "counts": {**counts, "confirmed": len(evidence), "suppressed": suppressed, "planned": planned},
        "summary": f"当前确认到访 {len(evidence)} 个地点；现场日志记录跳过 {counts['skip']} 站、临时关闭 {counts['closed']} 站。计划站点 {planned} 个，计划不作为经历。",
        "warning": "到访依据用户明确确认；未来日期、撤销或删除的足迹不进入游记。计划停留与交通不作为实际经历。"}


class AfterTripService:
    def __init__(self, store: TripStore, catalog: dict) -> None:
        from core.travelogue_store import TravelogueStore
        self.store = store if isinstance(store, TravelogueStore) else TravelogueStore(store.path)
        self.catalog = catalog

    def facts(self, token: str, trip_id: str) -> dict:
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            trip = self.store.get_personal_trip(token, trip_id)
            if not trip:
                raise ServiceError(ErrorCode.NOT_FOUND, "找不到此身份的已保存行程")
            return trip_facts(conn, owner, trip, self.catalog)

    def preview(self, token: str, trip_id: str, revision: int, evidence_ids: list[str] | None = None) -> dict:
        facts = self.facts(token, trip_id)
        if type(revision) is not int or facts["revision"] != revision:
            raise ServiceError(ErrorCode.VERSION_CONFLICT, "行程已变化，请重新读取确认到访")
        available = {e["id"]: e for e in facts["evidence"]}
        ids = list(available)[:30] if evidence_ids is None else evidence_ids
        if not ids:
            raise ServiceError(ErrorCode.INVALID_INPUT, "没有仍有效的已确认到访，不能把计划整理成游记")
        if (not isinstance(ids, list) or len(ids) > 30 or any(not isinstance(i, str) or i not in available for i in ids)
                or len(set(ids)) != len(ids)):
            raise ServiceError(ErrorCode.INVALID_INPUT, "游记只能选择当前确认事实，不能添加经历或重复事实")
        trip = self.store.get_personal_trip(token, trip_id)
        blocks = [deepcopy(available[i]) for i in ids]
        return {"trip_id": trip_id, "base_revision": revision, "basis_hash": facts["basis_hash"],
                "title": trip["plan"]["requirements"]["title"] + " · 巡礼记录", "evidence_ids": ids, "blocks": blocks,
                "text": "\n\n".join(f"{b['date']}：{b['clause']}" for b in blocks),
                "warning": "草稿只整理已确认事实，不推测天气、费用、交通、停留或照片拍摄经历；采用后保持私密。"}

    def media(self, token: str, trip_id: str) -> dict:
        facts = self.facts(token, trip_id)
        photos = self.store.photos(token)
        result = []
        for fact in facts["evidence"][:30]:
            attached = [p for p in photos if fact["entry_id"] and p["entry_id"] == fact["entry_id"]]
            scenes = [s for s in self.catalog.get("scenes", []) if s["location_id"] == fact["location_id"] and not s.get("upstream_removed")]
            valid_ids = {s["id"] for s in scenes}
            result.append({"location_id": fact["location_id"], "name": fact["name"], "entry_id": fact["entry_id"],
                "photo_count": len(attached), "paired_scene_ids": sorted({p["scene_id"] for p in attached if p["scene_id"] in valid_ids}),
                "pairing_review_count": sum(bool(p["scene_id"]) and p["scene_id"] not in valid_ids for p in attached),
                "scene_candidates": [{k: s[k] for k in ("id", "title", "source_url") if k in s} for s in scenes],
                "reason": "已有来源关联与用户手动配对，不执行照片识别，不上传照片或私人说明到模型"})
        return {"revision": facts["revision"], "locations": result}

    def rediscovery(self, token: str, trip_id: str) -> dict:
        facts = self.facts(token, trip_id)
        with self.store.atomic() as conn:
            owner = self.store._owner(conn, token)
            entries = self.store.entries(token)
            # Include other Trips' event confirmations without importing or resurrecting revoked records.
            histories = [trip_facts(conn, owner, t, self.catalog) for t in self.store.list_personal_trips(token)]
            visited = entries + [{"location_id": e["location_id"], "confirmed": True} for h in histories for e in h["evidence"]]
            preferences, wishlist = self.store.preferences(token), self.store.list_wishlist(token)
            basis_hash = fingerprint([sorted(h["basis_hash"] for h in histories), preferences,
                                      sorted(e["location_id"] for e in entries if e["confirmed"]), wishlist])
        catalog = {**self.catalog, "destinations": self.catalog.get("destinations", [])}
        candidates = recommendations(catalog, preferences, wishlist, visited, limit=50)
        return {"revision": facts["revision"], "basis_hash": basis_hash,
            "visited_ids": sorted({e["location_id"] for e in visited if e["confirmed"]}), "candidates": [{"location_id": r["location"]["id"],
            "name": r["location"]["name"], "anime_ids": r["location"]["anime_ids"], "reason": r["reason"],
            "access": r["location"].get("access", {})} for r in candidates if trip_eligible(r["location"], self.catalog)][:8],
            "warning": "来自已确认到访及明确兴趣，未去过的候选不自动成为新计划或到访。"}
