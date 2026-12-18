"""Remainder assistance: no model/GPS arrival inference and no network in SQL."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from core.agent_store import catalog_fingerprint, fingerprint
from core.journey_providers import NavitimeProvider, WeatherProvider, fresh, official_query, official_url, utc_now
from core.journey_store import JourneyStore
from core.service_errors import ErrorCode, ServiceError
from core.trip import TOKYO, evaluate
from core.trip_store import TripStore

LEG_KEYS = ("mode", "date", "departure_min", "from_id", "to_id", "from_coord", "to_coord",
            "from_source_version", "to_source_version", "policy_version")


def evidenced_leg(leg: dict, journey: dict | None) -> dict:
    if not journey or leg["mode"] != "transit":
        return leg
    now = datetime.fromisoformat(journey["now"]) if journey.get("now") else utc_now()
    for value in journey.get("transport", []):
        if any(value.get(k) != leg.get(k) for k in LEG_KEYS):
            continue
        try:
            valid = (value.get("accepted") and fresh(value, now)
                     and now < datetime.fromisoformat(value["review_expires_at"]))
        except (KeyError, ValueError, TypeError):
            valid = False
        if not valid:
            return {**leg, "reason": "已有交通参考过期、提供方未准入或验收失效；请刷新或核查外部地图"}
        return {**value, "usable": value.get("status") == "provider_reference"}
    return leg


class JourneyService:
    def __init__(self, store: TripStore, catalog: dict, *, persistence: JourneyStore | None = None,
                 transport: NavitimeProvider | None = None, weather: WeatherProvider | None = None) -> None:
        self.store, self.catalog = store, catalog
        self.persistence = persistence or JourneyStore(store)
        self.transport, self.weather = transport or NavitimeProvider(), weather or WeatherProvider()

    def context(self, token: str, record: dict) -> dict:
        body = self.persistence.active(token, record)
        capability = self.transport.capability()
        facts_hash = catalog_fingerprint(self.catalog)
        body["transport"] = [v for v in body["transport"] if v.get("catalog_hash") == facts_hash
                             and capability["accepted"] and v.get("review_id") == capability["review_id"]]
        body["now"] = self.persistence.clock().isoformat()
        return body

    def check(self, token: str, record: dict, *, plan: dict | None = None) -> dict:
        context = self.context(token, record)
        return evaluate(plan or record["plan"], self.catalog, record["events"], journey=context)

    def view(self, token: str, record: dict) -> dict:
        context = self.context(token, record)
        now = self.persistence.clock()
        facts = {"weather": {k: {**v, "fresh": fresh(v, now)} for k, v in context["weather"].items()},
                 "official": {k: self.official(token, record, k) for k in context["official"]}}
        facts["weather"] = {k: v if v["fresh"] else {"status": "unknown", "fresh": False, "date": k,
                           "reason": "旧预报已过期，请刷新"} for k, v in facts["weather"].items()}
        # Neither precise GPS nor lodging is sent to the LLM.
        return {"revision": record["revision"], "context_version": context["version"],
                "actual_origin": {k: context["origin"][k] for k in ("source", "date", "at_min", "checked_at", "expires_at")} if context["origin"] else None,
                "transport_capability": self.transport.capability(), **facts,
                "evaluation": self.check(token, record)}

    def proposal_basis(self, token: str, record: dict) -> dict:
        """Bind preview to active facts without persisting a continuously changing clock."""
        context = self.context(token, record)
        now = self.persistence.clock()
        return {"version": context["version"], "origin": fingerprint(context["origin"]),
                "fresh_weather": sorted(k for k, v in context["weather"].items() if fresh(v, now)),
                "fresh_official": sorted(k for k, v in context["official"].items() if fresh(v, now)),
                "fresh_transport": [fingerprint(v) for v in context["transport"] if fresh(v, now)],
                "date": now.astimezone(TOKYO).date().isoformat()}

    def refresh(self, token: str, trip_id: str, day_date: str, kind: str, *, location_id: str = "") -> dict:
        record = self.persistence.trip(token, trip_id)
        body = self.persistence.get(token, trip_id)
        day = next((d for d in record["plan"]["days"] if d["date"] == day_date), None)
        if not day:
            raise ServiceError(ErrorCode.INVALID_INPUT, "日期不在当前行程中")
        # All queries happen after reads have closed their transactions.
        if kind == "transport":
            check = next(d for d in self.check(token, record)["days"] if d["date"] == day_date)
            if check["ended"]:
                raise ServiceError(ErrorCode.INVALID_INPUT, "当天已经结束")
            pending = next((r for r in check["rows"] if r["outcome"] == "pending"), None)
            leg = pending["leg"] if pending else check["return_leg"]
            if not self.transport.capability()["configured"]:
                raise ServiceError(ErrorCode.SERVICE_DISABLED, "未配置日本交通提供方，请使用外部地图")
            if leg["mode"] != "transit" or leg["departure_min"] is None or not leg["from_coord"] or not leg["to_coord"]:
                raise ServiceError(ErrorCode.INVALID_INPUT, "请先确认实际起点、时间和该段铁路方式")
            body = self.persistence.reserve_query(token, trip_id, kind)
            value = {**self.transport.query(leg), "catalog_hash": catalog_fingerprint(self.catalog)}
        elif kind == "weather":
            if not self.weather.enabled:
                raise ServiceError(ErrorCode.SERVICE_DISABLED, "天气查询未启用，请打开气象厅")
            body = self.persistence.reserve_query(token, trip_id, kind, day_date)
            value = self.weather.query(day_date)
        elif kind == "official":
            point = next((p for p in self.catalog["locations"] if p["id"] == location_id), None)
            selected = {s["location_id"] for d in record["plan"]["days"] for s in d["stops"]}
            if not point or location_id not in selected:
                raise ServiceError(ErrorCode.NOT_FOUND, "地点不在当前行程中")
            if not official_url(point):
                raise ServiceError(ErrorCode.SERVICE_DISABLED, "该地点没有准入官方页面")
            body = self.persistence.reserve_query(token, trip_id, kind, location_id)
            value = official_query(point, now=self.persistence.clock())
        else:
            raise ServiceError(ErrorCode.INVALID_INPUT, "不支持的现场查询")
        self.persistence.cache(token, trip_id, record["revision"], body["version"], kind, value,
                               location_id if kind == "official" else day_date)
        return value

    def official(self, token: str, record: dict, location_id: str) -> dict[str, Any]:
        point = next((p for p in self.catalog["locations"] if p["id"] == location_id), None)
        if not point:
            raise ServiceError(ErrorCode.NOT_FOUND, "地点不在当前资料中")
        value = self.persistence.get(token, record["id"])["official"].get(location_id)
        current_url = official_url(point)
        is_fresh = bool(value and value["source_url"] == current_url and fresh(value, self.persistence.clock()))
        return {"location_id": location_id, "source_url": current_url, "status": "cached_reference" if is_fresh else "unknown",
                "reference": value if is_fresh else None, "opening_hours": None, "closure": None,
                "reason": "请在当天模式明确刷新官方页面后核查；摘录不改变访问准入"}
