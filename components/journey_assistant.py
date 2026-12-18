"""Trusted location confirmation, explicit source refresh, and browser outbox UI."""
import hashlib
import sqlite3
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

from core.journey import JourneyService
from core.journey_providers import fresh, official_url
from core.service_errors import service_error
from core.trip import default_event_time, minutes

_mobile = components.declare_component("animeway_journey", path=str(Path(__file__).resolve().parents[1] / "assets" / "journey"))


def _attempt(action):
    try:
        return action()
    except (ValueError, OSError, sqlite3.Error) as exc:
        st.warning(str(service_error(exc)))
        return None


def render_journey_controls(store, token, record, catalog, day_date):
    service = JourneyService(store, catalog)
    prefix = f"awp_journey_{record['id']}_{day_date}"
    body = service.persistence.get(token, record["id"])
    with st.expander("实际起点、天气与官方资料", expanded=False):
        st.caption("实际起点用于剩余安排，30 分钟后或记录新现场事件后失效；不修改住宿或到访事实。")
        captured = st.session_state.get(f"{prefix}_position")
        source = st.radio("实际起点输入", ["手动坐标", "本次设备定位"], horizontal=True, key=f"{prefix}_source")
        lat = st.number_input("实际纬度", value=None, format="%.6f", placeholder="填写现场坐标", key=f"{prefix}_lat")
        lon = st.number_input("实际经度", value=None, format="%.6f", placeholder="填写现场坐标", key=f"{prefix}_lon")
        at = st.text_input("实际出发时间 HH:MM", default_event_time(day_date), key=f"{prefix}_at")
        if captured:
            st.caption(f"本次定位：{captured['lat']:.6f}, {captured['lon']:.6f}；精度约 {captured['accuracy_m']:.0f} 米。")
        confirmed = st.checkbox("我已核对实际位置、行程日期与出发时间", key=f"{prefix}_confirmed")
        if st.button("确认实际起点并重算", key=f"{prefix}_set", disabled=not confirmed or not at
                or (source == "本次设备定位" and not captured) or (source == "手动坐标" and (lat is None or lon is None))):
            coords = {k: captured[k] for k in ("lat", "lon", "accuracy_m", "observed_at")} if source == "本次设备定位" else {"lat": lat, "lon": lon}
            if _attempt(lambda: service.persistence.set_origin(token, record["id"], record["revision"], day_date, minutes(at),
                    source="device" if source == "本次设备定位" else "manual", **coords)):
                st.rerun()
        capability = service.transport.capability()
        st.caption("点击交通查询会将本段已确认的起终点坐标和出发时间发送给 NAVITIME。")
        st.caption(f"铁路接口：{'已配置' if capability['configured'] else '未配置'}；{capability['reason']}。")
        if st.button("查询下一段铁路参考", key=f"{prefix}_transport", disabled=not capability["configured"]):
            value = _attempt(lambda: service.refresh(token, record["id"], day_date, "transport"))
            if value:
                st.rerun()
        body = service.persistence.get(token, record["id"])
        for reference in body["transport"]:
            st.write(f"铁路参考：{reference.get('travel_min') if reference.get('travel_min') is not None else '未知'} 分钟；{reference['reason']}")
            st.caption(f"查询于 {reference['checked_at']}，有效至 {reference['expires_at']}。{'仅供参考，尚未准入' if not capability['accepted'] else ''}")
            if not fresh(reference):
                st.caption("此参考已过期，当前交通保持未知。")
        if st.button("刷新东京区域天气", key=f"{prefix}_weather", disabled=not service.weather.enabled):
            if _attempt(lambda: service.refresh(token, record["id"], day_date, "weather")):
                st.rerun()
        body = service.persistence.get(token, record["id"])
        forecast = body["weather"].get(day_date)
        if forecast:
            if fresh(forecast):
                st.write(forecast["values"])
                st.caption(f"{forecast['attribution']} · {forecast['area']} · 查询于 {forecast['checked_at']}。{forecast['reason']}")
            else:
                st.caption("已缓存天气过期，请刷新；当前天气未知。")
        st.link_button("核查气象厅东京预报与警报", "https://www.jma.go.jp/bosai/#area_type=offices&area_code=130000")
        day = next(d for d in record["plan"]["days"] if d["date"] == day_date)
        points = {p["id"]: p for p in catalog["locations"]}
        ids = [s["location_id"] for s in day["stops"] if s["location_id"] in points]
        if ids:
            selected = st.selectbox("要核查的官方资料", ids, format_func=lambda p: points[p]["name"], key=f"{prefix}_official_id")
            url = official_url(points[selected])
            if url:
                st.link_button("打开已准入官方页面", url)
            if st.button("读取官方页面摘录", key=f"{prefix}_official", disabled=not url):
                if _attempt(lambda: service.refresh(token, record["id"], day_date, "official", location_id=selected)):
                    st.rerun()
            reference = service.official(token, record, selected)
            if reference["reference"]:
                st.text(reference["reference"]["text"])
                st.caption(reference["reference"]["reason"])
        if st.button("清除现场起点与查询缓存", key=f"{prefix}_clear"):
            service.persistence.clear(token, record["id"])
            st.rerun()
    return service.check(token, record)


def render_mobile_outbox(store, token, record, catalog, day_date, checked_day):
    from core.place_links import blocked
    from core.journey_store import JourneyStore
    service = JourneyStore(store)
    prefix = f"awp_mobile_{record['id']}_{day_date}"
    scope = hashlib.sha256(token.encode()).hexdigest()
    current = next((r for r in checked_day["rows"] if r["outcome"] == "pending"), None)
    points = {p["id"]: p for p in catalog["locations"]}
    point = points.get(current["location_id"]) if current else None
    day = next(d for d in record["plan"]["days"] if d["date"] == day_date)
    theme = "dark" if st.session_state.get("aw_theme") == "深色" else "light"
    value = _mobile(scope=scope, trip_id=record["id"], revision=record["revision"], date=day_date,
        location_id=current["location_id"] if current else "", next_name=point["name"] if point else "",
        blocked=blocked(point) if point else True, start_min=day["start_min"],
        latest_min=max((e["at_min"] for e in record["events"] if e["date"] == day_date), default=0),
        default_time=default_event_time(day_date), theme=theme,
        checklist=[f"{points.get(r['location_id'], {}).get('name', r['location_id'])} ({r['outcome']})" for r in checked_day["rows"]],
        ack=st.session_state.get(f"{prefix}_ack"), key=prefix, default=None)
    if not isinstance(value, dict) or value.get("scope") != scope or value.get("trip_id") != record["id"]:
        return
    delivery = value.get("delivery_id")
    if not isinstance(delivery, str) or delivery == st.session_state.get(f"{prefix}_delivery"):
        return
    st.session_state[f"{prefix}_delivery"] = delivery
    if value.get("kind") in {"idle", "cancelled"}:
        return
    if value.get("kind") == "position":
        try:
            if not all(type(value[k]) in {float, int} for k in ("lat", "lon", "accuracy_m")) or not isinstance(value["observed_at"], str):
                raise ValueError("无效设备定位")
            st.session_state[f"awp_journey_{record['id']}_{day_date}_position"] = {k: value[k] for k in ("lat", "lon", "accuracy_m", "observed_at")}
        except (KeyError, ValueError):
            st.warning("设备定位不可用，请手动确认实际坐标")
    elif value.get("kind") == "event" and isinstance(value.get("command"), dict):
        command = value["command"]
        try:
            if command.get("date") != day_date:
                raise ValueError("待同步日期与当前日期不符")
            result = service.event(token, record["id"], command, catalog)
            st.session_state[f"{prefix}_ack"] = {"request_id": result["request_id"], "ok": True}
        except (ValueError, OSError, sqlite3.Error) as exc:
            error = service_error(exc)
            st.session_state[f"{prefix}_ack"] = {"request_id": command.get("request_id"), "ok": False, **error.payload()}
    st.rerun()
