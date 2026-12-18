"""Private journey context and atomic, destination-bound mobile event receipts."""
from __future__ import annotations

from datetime import datetime
import json
import sqlite3
import uuid
from typing import Callable

from core.agent_store import fingerprint
from core.journey_providers import fresh, stamp, utc_now
from core.private_store import _identifier, _json
from core.service_errors import ErrorCode, ServiceError
from core.trip import TOKYO, validate_anchor, validate_event_time
from core.trip_store import TripStore


class JourneyStore:
    def __init__(self, store: TripStore, *, clock: Callable[[], datetime] = utc_now) -> None:
        self.store, self.clock = store, clock
        if not getattr(store, "_journey_schema_ready", False):
            with store.atomic() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS journey_contexts(owner TEXT NOT NULL, trip_id TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(owner,trip_id), FOREIGN KEY(owner,trip_id) REFERENCES personal_trips(owner,trip_id) ON DELETE CASCADE)")
                conn.execute("CREATE TABLE IF NOT EXISTS journey_receipts(owner TEXT NOT NULL, trip_id TEXT NOT NULL, request_id TEXT NOT NULL, signature TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(owner,trip_id,request_id), FOREIGN KEY(owner,trip_id) REFERENCES personal_trips(owner,trip_id) ON DELETE CASCADE)")
                conn.execute("CREATE TABLE IF NOT EXISTS journey_queries(owner TEXT NOT NULL REFERENCES identities(owner), trip_id TEXT NOT NULL, kind TEXT NOT NULL, at TEXT NOT NULL, day TEXT NOT NULL)")
            store._journey_schema_ready = True  # type: ignore[attr-defined]

    def trip(self, token: str, trip_id: str) -> dict:
        record = self.store.get_personal_trip(token, trip_id)
        if not record:
            raise ServiceError(ErrorCode.NOT_FOUND, "找不到此身份的已保存行程")
        return record

    def get(self, token: str, trip_id: str) -> dict:
        self.trip(token, trip_id)
        with self.store._connection() as conn:
            owner = self.store._owner(conn, token)
            row = conn.execute("SELECT body FROM journey_contexts WHERE owner=? AND trip_id=?", (owner, trip_id)).fetchone()
            return json.loads(row[0]) if row else {"version": "", "origin": None, "transport": [], "weather": {}, "official": {}}

    def _put(self, conn: sqlite3.Connection, owner: str, trip_id: str, body: dict) -> dict:
        body["version"] = uuid.uuid4().hex
        value = _json(body)
        if len(value.encode()) > 64_000:
            raise ServiceError(ErrorCode.QUOTA_EXCEEDED, "现场资料缓存过大，请清除后重试")
        conn.execute("INSERT OR REPLACE INTO journey_contexts VALUES(?,?,?)", (owner, trip_id, value))
        return body

    def reserve_query(self, token: str, trip_id: str, kind: str, key: str = "") -> dict:
        now = self.clock()
        with self.store.atomic() as conn:
            self.trip(token, trip_id)
            owner = self.store._owner(conn, token)
            day = now.astimezone(TOKYO).date().isoformat()
            conn.execute("DELETE FROM journey_queries WHERE day < ?", (day,))
            recent = conn.execute("SELECT at FROM journey_queries WHERE owner=? AND trip_id=? AND kind=? ORDER BY at DESC LIMIT 1", (owner, trip_id, kind)).fetchone()
            if recent and (now - datetime.fromisoformat(recent[0])).total_seconds() < 30:
                raise ServiceError(ErrorCode.PROVIDER_RATE_LIMITED, "同类资料 30 秒内只能查询一次", retryable=True)
            if (conn.execute("SELECT count(*) FROM journey_queries WHERE day=?", (day,)).fetchone()[0] >= 200
                    or conn.execute("SELECT count(*) FROM journey_queries WHERE owner=? AND day=?", (owner, day)).fetchone()[0] >= 20):
                raise ServiceError(ErrorCode.QUOTA_EXCEEDED, "现场查询当日额度已达上限；请使用外部官方链接")
            conn.execute("INSERT INTO journey_queries VALUES(?,?,?,?,?)", (owner, trip_id, kind, now.isoformat(), day))
            body = self.get(token, trip_id)
            # A failed refresh must not leave a previous value masquerading as current.
            if kind == "transport":
                body[kind] = []
            else:
                body[kind].pop(key, None)
            return self._put(conn, owner, trip_id, body)

    def set_origin(self, token: str, trip_id: str, revision: int, day_date: str, at_min: int,
                   *, lat: float, lon: float, source: str = "manual", accuracy_m: float | None = None,
                   observed_at: str = "") -> dict:
        anchor = validate_anchor({"name": "实际出发点", "lat": lat, "lon": lon, "confirmed": True})
        if source not in {"manual", "device"}:
            raise ServiceError(ErrorCode.INVALID_INPUT, "实际起点只能由用户输入或设备确认")
        now = self.clock()
        if now.tzinfo is None:
            raise ValueError("需要明确时区")
        if source == "device":
            try:
                observed = datetime.fromisoformat(observed_at)
                if (not observed.tzinfo or not 0 <= (now - observed).total_seconds() <= 120
                        or accuracy_m is None or type(accuracy_m) not in {int, float} or not 0 < accuracy_m <= 200
                        or day_date != now.astimezone(TOKYO).date().isoformat()):
                    raise ValueError("定位过期或精度不足，请手动确认坐标")
            except (ValueError, TypeError) as exc:
                raise ServiceError(ErrorCode.INVALID_INPUT, "定位过期、日期不符或精度超过 200 米；请手动确认") from exc
        with self.store.atomic() as conn:
            record = self.trip(token, trip_id)
            if record["revision"] != revision:
                raise ServiceError(ErrorCode.VERSION_CONFLICT, "行程已更新，请重新载入实际起点")
            day = next((d for d in record["plan"]["days"] if d["date"] == day_date), None)
            if record["state"] != "on_trip" or not day or any(e["date"] == day_date and e["kind"] == "end_day" for e in record["events"]):
                raise ServiceError(ErrorCode.INVALID_INPUT, "请先开始尚未结束的当天行程")
            validate_event_time(day, at_min, latest_min=max((e["at_min"] for e in record["events"] if e["date"] == day_date), default=0))
            body = self.get(token, trip_id)
            body["origin"] = {"id": "actual_origin", "name": anchor["name"], "lat": anchor["lat"], "lon": anchor["lon"],
                "source": source, "accuracy_m": accuracy_m, "date": day_date, "at_min": at_min,
                "events_hash": fingerprint(record["events"]), **stamp(now, 1800)}
            body["transport"] = []
            return self._put(conn, self.store._owner(conn, token), trip_id, body)

    def clear(self, token: str, trip_id: str) -> None:
        with self.store.atomic() as conn:
            self.trip(token, trip_id)
            owner = self.store._owner(conn, token)
            conn.execute("DELETE FROM journey_contexts WHERE owner=? AND trip_id=?", (owner, trip_id))

    def cache(self, token: str, trip_id: str, revision: int, base_version: str, kind: str, value: dict,
              key: str = "") -> dict:
        """Fetch before this transaction; reject replies for superseded origins/plans."""
        with self.store.atomic() as conn:
            record, body = self.trip(token, trip_id), self.get(token, trip_id)
            if record["revision"] != revision or body["version"] != base_version:
                raise ServiceError(ErrorCode.VERSION_CONFLICT, "行程或现场起点已变化，请重新查询；旧返回未覆盖资料")
            if kind == "transport":
                body[kind] = [value]  # Explicit next leg only; no speculative paid route fan-out.
            elif kind in {"weather", "official"}:
                if key not in body[kind] and len(body[kind]) >= 10:
                    raise ServiceError(ErrorCode.QUOTA_EXCEEDED, "现场来源缓存已达上限，请清除后刷新")
                body[kind][key] = value
            else:
                raise ValueError("未知现场资料类型")
            return self._put(conn, self.store._owner(conn, token), trip_id, body)

    def event(self, token: str, trip_id: str, command: dict, catalog: dict) -> dict:
        required = {"request_id", "revision", "date", "kind", "at_min", "location_id"}
        if not isinstance(command, dict) or set(command) != required:
            raise ServiceError(ErrorCode.INVALID_INPUT, "现场记录参数无效")
        request_id = _identifier(command["request_id"])
        if (not isinstance(command["kind"], str) or command["kind"] not in {"visit", "skip", "closed", "delay", "end_day", "end_trip"}
                or not isinstance(command["date"], str) or len(command["date"]) != 10
                or not isinstance(command["location_id"], str) or len(command["location_id"]) > 200
                or type(command["revision"]) is not int or command["revision"] < 1
                or type(command["at_min"]) is not int or not 0 <= command["at_min"] < 1440):
            raise ServiceError(ErrorCode.INVALID_INPUT, "未知现场动作")
        signature = fingerprint(command)
        with self.store.atomic() as conn:
            record = self.trip(token, trip_id)
            owner = self.store._owner(conn, token)
            receipt = conn.execute("SELECT signature,result FROM journey_receipts WHERE owner=? AND trip_id=? AND request_id=?", (owner, trip_id, request_id)).fetchone()
            if receipt:
                if receipt[0] != signature:
                    raise ServiceError(ErrorCode.IDEMPOTENCY_CONFLICT, "同一现场请求不能改成另一动作")
                return json.loads(receipt[1])
            if type(command["revision"]) is not int or record["revision"] != command["revision"]:
                raise ServiceError(ErrorCode.VERSION_CONFLICT, "行程已变化；待同步记录未写入，请核对后重新记录")
            day = next((d for d in record["plan"]["days"] if d["date"] == command["date"]), None)
            if not day:
                raise ServiceError(ErrorCode.INVALID_INPUT, "现场日期不在行程中")
            handled = {e["location_id"] for e in record["events"] if e["date"] == command["date"] and e["kind"] in {"visit", "skip", "closed"}}
            pending = next((s["location_id"] for s in day["stops"] if s["location_id"] not in handled), "")
            expected = pending if command["kind"] in {"visit", "skip", "closed"} else ""
            if command["location_id"] != expected or (not pending and command["kind"] in {"visit", "skip", "closed"}):
                raise ServiceError(ErrorCode.VERSION_CONFLICT, "待同步记录的站点已变化；不会改记下一站")
            if conn.execute("SELECT count(*) FROM journey_receipts WHERE owner=? AND trip_id=?", (owner, trip_id)).fetchone()[0] >= 600:
                raise ServiceError(ErrorCode.QUOTA_EXCEEDED, "现场幂等记录已达上限")
            saved = self.store.record_personal_event(token, trip_id, record["revision"], command["date"], command["kind"], command["at_min"], catalog)
            result = {"request_id": request_id, "trip_id": trip_id, "revision": saved["revision"], "event": saved["events"][-1]}
            conn.execute("INSERT INTO journey_receipts VALUES(?,?,?,?,?)", (owner, trip_id, request_id, signature, _json(result)))
            return result

    def active(self, token: str, record: dict) -> dict:
        body = self.get(token, record["id"])
        origin = body["origin"]
        if origin and (not fresh(origin, self.clock()) or origin["events_hash"] != fingerprint(record["events"]) or record["state"] != "on_trip"):
            body["origin"] = None
        return body
