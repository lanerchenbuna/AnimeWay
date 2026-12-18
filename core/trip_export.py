"""Practical offline and external-tool Trip exports (KML, CSV, RFC 5545 ICS, self-contained HTML).

Architecture & grounding invariants:
- Pure `core/` module: zero `streamlit` or `components/` imports.
- Consumes `core.trip.evaluate()` directly; never fabricates coordinates, transit minutes,
  arrival times, fares, opening hours, or confirmed visit events.
- When preceding transit duration is `unknown` (`arrival_min is None`), exports preserve the
  `unknown` / unverified state instead of inventing clock times or zero durations.
- Withdrawn or access-blocked locations never receive navigable pins or directions links.
"""
from __future__ import annotations

import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import html
from io import StringIO
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from core.place_links import blocked
from core.trip import clock, evaluate
from core.trip_navigation import directions_url

_STATE_LABELS = {
    "draft": "筹备草案",
    "on_trip": "当天使用中",
    "ended": "已结束",
}
_OUTCOME_LABELS = {
    "visit": "已确认到访",
    "skip": "已跳过（未记到访）",
    "closed": "临时关闭（未记到访）",
    "not_visited": "提前结束未到访",
    "pending": "待处理",
}


def _place_map(catalog: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(point["id"]): point for point in catalog.get("locations", [])}


def _place_name(places: dict[str, dict[str, Any]], location_id: str) -> str:
    point = places.get(location_id)
    return str(point["name"]) if point and point.get("name") else f"已失效地点 {location_id}"


def _safe_nav_url(point: dict[str, Any] | None, mode: str) -> str:
    if not point or blocked(point):
        return ""
    nav_mode = mode if mode in {"walk", "transit"} else "transit"
    try:
        return directions_url(point, nav_mode)
    except ValueError:
        return ""


def _xml_text(value: Any) -> str:
    return xml_escape(str(value or ""), {'"': "&quot;", "'": "&apos;"})


def export_trip_kml(archive: dict[str, Any], catalog: dict[str, Any]) -> str:
    """Export a valid OGC KML 2.2 document grouped by Trip day for Google My Maps / Earth."""
    plan = archive["plan"]
    events = archive.get("events", [])
    result = evaluate(plan, catalog, events)
    req = plan["requirements"]
    places = _place_map(catalog)

    skipped_blocked: list[str] = []
    folders_xml: list[str] = []

    for day_idx, (day, check) in enumerate(zip(plan["days"], result["days"]), 1):
        placemarks: list[str] = []
        for stop_idx, row in enumerate(check["rows"], 1):
            loc_id = str(row["location_id"])
            point = places.get(loc_id)
            name = _place_name(places, loc_id)
            if not point or blocked(point):
                skipped_blocked.append(f"{day['date']} #{stop_idx} {name}")
                continue
            stop = row["stop"]
            leg = row.get("leg") or {}
            leg_mode = str(leg.get("mode") or stop.get("leg_mode") or req["mode"])
            leg_label = "步行估算" if leg_mode == "walk" else "公共交通（待核查）"
            leg_reason = str(leg.get("reason") or "以现场交通与时刻表为准")
            outcome = _OUTCOME_LABELS.get(str(row["outcome"]), str(row["outcome"]))
            arr = row.get("arrival_min")
            dep = row.get("departure_min")
            window = (
                f"{clock(arr)}—{clock(dep)}（草案估算）"
                if isinstance(arr, int) and isinstance(dep, int)
                else "抵达与离开时刻待核查"
            )
            access_summary = str((point.get("access") or {}).get("summary") or "访问状态未知，出发前请核对官方说明")
            nav_url = _safe_nav_url(point, leg_mode)

            desc_lines = [
                f"第 {day_idx} 天（{day['date']}）· 第 {stop_idx} 站",
                f"状态：{outcome} · {'必去' if stop['priority'] == 'required' else '可选'} · 建议停留 {stop['stay_min']} 分钟",
                f"预计时段：{window}",
                f"到站交通：{leg_label} — {leg_reason}",
                f"访问说明：{access_summary}",
            ]
            if nav_url:
                desc_lines.append(f"外部导航：{nav_url}")
            description = "\n".join(desc_lines)
            lat = float(point["lat"])
            lon = float(point["lon"])
            placemarks.append(
                "      <Placemark>\n"
                f"        <name>{_xml_text(f'{day_idx}-{stop_idx}. {name}')}</name>\n"
                f"        <description>{_xml_text(description)}</description>\n"
                "        <ExtendedData>\n"
                f'          <Data name="day"><value>{_xml_text(day["date"])}</value></Data>\n'
                f'          <Data name="order"><value>{stop_idx}</value></Data>\n'
                f'          <Data name="location_id"><value>{_xml_text(loc_id)}</value></Data>\n'
                f'          <Data name="stay_min"><value>{int(stop["stay_min"])}</value></Data>\n'
                f'          <Data name="priority"><value>{_xml_text(stop["priority"])}</value></Data>\n'
                f'          <Data name="transport_mode"><value>{_xml_text(leg_mode)}</value></Data>\n'
                f'          <Data name="outcome"><value>{_xml_text(row["outcome"])}</value></Data>\n'
                "        </ExtendedData>\n"
                "        <Point>\n"
                f"          <coordinates>{lon:.6f},{lat:.6f},0</coordinates>\n"
                "        </Point>\n"
                "      </Placemark>"
            )
        folder_body = "\n".join(placemarks)
        folder_title = f"第 {day_idx} 天 · {day['date']}"
        folders_xml.append(
            "    <Folder>\n"
            f"      <name>{_xml_text(folder_title)}</name>\n"
            + (f"{folder_body}\n" if folder_body else "")
            + "    </Folder>"
        )

    doc_notes = [
        f"AnimeWay 个人筹备路书（版本 {archive.get('revision', 1)} · {req['timezone']}）",
        str(result["promise"]),
    ]
    if skipped_blocked:
        doc_notes.append("以下已撤下或不宜访问地点未生成导航坐标点：" + "、".join(skipped_blocked))

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2">\n'
        "  <Document>\n"
        f"    <name>{_xml_text(req['title'])}</name>\n"
        f"    <description>{_xml_text(' | '.join(doc_notes))}</description>\n"
        + ("\n".join(folders_xml) + "\n" if folders_xml else "")
        + "  </Document>\n"
        "</kml>\n"
    )


def export_trip_google_csv(archive: dict[str, Any], catalog: dict[str, Any]) -> str:
    """Export an RFC 4180 CSV table suitable for Google My Maps or spreadsheet import."""
    plan = archive["plan"]
    events = archive.get("events", [])
    result = evaluate(plan, catalog, events)
    req = plan["requirements"]
    places = _place_map(catalog)

    buf = StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(
        [
            "Title",
            "Note",
            "URL",
            "Latitude",
            "Longitude",
            "Day",
            "Order",
            "StayMinutes",
            "Priority",
            "TransportMode",
            "TransportStatus",
            "Outcome",
        ]
    )
    for day, check in zip(plan["days"], result["days"]):
        for stop_idx, row in enumerate(check["rows"], 1):
            loc_id = str(row["location_id"])
            point = places.get(loc_id)
            name = _place_name(places, loc_id)
            stop = row["stop"]
            leg = row.get("leg") or {}
            leg_mode = str(leg.get("mode") or stop.get("leg_mode") or req["mode"])
            leg_status = str(leg.get("status") or "unknown")
            is_blocked = not point or blocked(point)
            if is_blocked:
                note = "地点已撤下或不宜访问，请勿前往并在行程中替换"
                lat_str, lon_str, nav_url = "", "", ""
            else:
                assert point is not None
                access_summary = str((point.get("access") or {}).get("summary") or "访问状态未知")
                leg_reason = str(leg.get("reason") or "交通时间与费用待核查")
                note = f"建议停留 {stop['stay_min']} 分钟 | {access_summary} | {leg_reason}"
                lat_str = f"{float(point['lat']):.6f}"
                lon_str = f"{float(point['lon']):.6f}"
                nav_url = _safe_nav_url(point, leg_mode)
            writer.writerow(
                [
                    f"{day['date']} #{stop_idx} {name}",
                    note,
                    nav_url,
                    lat_str,
                    lon_str,
                    day["date"],
                    stop_idx,
                    stop["stay_min"],
                    stop["priority"],
                    leg_mode,
                    leg_status,
                    row["outcome"],
                ]
            )
    return buf.getvalue()


def _ics_escape(text: str) -> str:
    escaped = (
        str(text)
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )
    return escaped


def _ics_fold(line: str) -> str:
    """Fold content lines at <= 75 UTF-8 octets per RFC 5545 Section 3.1."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts: list[str] = []
    current = bytearray()
    limit = 75
    for ch in line:
        encoded = ch.encode("utf-8")
        if len(current) + len(encoded) > limit:
            parts.append(current.decode("utf-8"))
            current = bytearray(b" " + encoded)
            limit = 75
        else:
            current.extend(encoded)
    if current:
        parts.append(current.decode("utf-8"))
    return "\r\n".join(parts)


def _tokyo_dt_str(day_iso: str, minute_of_day: int) -> str:
    base = date.fromisoformat(day_iso)
    clamped = max(0, min(1439, int(minute_of_day)))
    hh, mm = divmod(clamped, 60)
    return f"{base.strftime('%Y%m%d')}T{hh:02d}{mm:02d}00"


def export_trip_ics(
    archive: dict[str, Any],
    catalog: dict[str, Any],
    *,
    dtstamp_utc: datetime | None = None,
) -> str:
    """Export an RFC 5545 iCalendar (.ics) in Asia/Tokyo without fabricating unknown transit times."""
    plan = archive["plan"]
    events = archive.get("events", [])
    result = evaluate(plan, catalog, events)
    req = plan["requirements"]
    places = _place_map(catalog)
    stamp = (dtstamp_utc or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    trip_uid_seed = str(archive.get("id") or "draft")
    rev = int(archive.get("revision") or 1)

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//AnimeWay//Tokyo Pilgrimage Pilot//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_ics_escape(req['title'])}",
        "X-WR-TIMEZONE:Asia/Tokyo",
        "BEGIN:VTIMEZONE",
        "TZID:Asia/Tokyo",
        "BEGIN:STANDARD",
        "DTSTART:19700101T000000",
        "TZOFFSETFROM:+0900",
        "TZOFFSETTO:+0900",
        "TZNAME:JST",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]

    for day_idx, (day, check) in enumerate(zip(plan["days"], result["days"]), 1):
        day_date = date.fromisoformat(day["date"])
        next_date = day_date + timedelta(days=1)

        # Day-level overview banner (all-day event) with explicit unknown/fare summary
        fare_label = (
            "待核查"
            if check["totals"]["fare_jpy"] is None
            else f"{check['totals']['fare_jpy']} 日元"
        )
        day_uid = hashlib.sha256(f"{trip_uid_seed}:{rev}:{day['date']}:overview".encode()).hexdigest()[:24]
        day_summary = f"[AnimeWay 第{day_idx}天] {req['title']}（{len(check['rows'])} 站）"
        day_desc = (
            f"{result['promise']}\n"
            f"计划时段：{clock(day['start_min'])}—{clock(day['end_min'])} (Asia/Tokyo)\n"
            f"起终点：{day['start']['name']} → {day['end']['name']}\n"
            f"待核查交通段：{check['totals']['unknown_legs']} 段 · 交通费用：{fare_label}"
        )
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:aw-day-{day_uid}@animeway.local",
                f"DTSTAMP:{stamp}",
                f"DTSTART;VALUE=DATE:{day_date.strftime('%Y%m%d')}",
                f"DTEND;VALUE=DATE:{next_date.strftime('%Y%m%d')}",
                f"SUMMARY:{_ics_escape(day_summary)}",
                f"DESCRIPTION:{_ics_escape(day_desc)}",
                "TRANSP:TRANSPARENT",
                "END:VEVENT",
            ]
        )

        for stop_idx, row in enumerate(check["rows"], 1):
            loc_id = str(row["location_id"])
            point = places.get(loc_id)
            name = _place_name(places, loc_id)
            stop = row["stop"]
            leg = row.get("leg") or {}
            leg_mode = str(leg.get("mode") or stop.get("leg_mode") or req["mode"])
            is_blocked = not point or blocked(point)
            stop_uid = hashlib.sha256(
                f"{trip_uid_seed}:{rev}:{day['date']}:{stop_idx}:{loc_id}".encode()
            ).hexdigest()[:24]

            outcome = str(row["outcome"])
            arr = row.get("arrival_min")
            dep = row.get("departure_min")
            actual = row.get("actual_min")

            if is_blocked:
                prefix = "[已撤下/不宜访问·请替换]"
            elif outcome == "visit":
                prefix = "[已确认到访]"
            elif outcome in {"skip", "closed", "not_visited"}:
                prefix = f"[{_OUTCOME_LABELS.get(outcome, outcome)}]"
            elif isinstance(arr, int) and isinstance(dep, int):
                prefix = "[巡礼草案·估算]" if row.get("provisional", True) else "[巡礼草案]"
            else:
                prefix = "[时刻待核查]"

            summary = f"{prefix} {stop_idx}. {name}（停留 {stop['stay_min']} 分）"
            desc_parts = [
                f"站点状态：{_OUTCOME_LABELS.get(outcome, outcome)} · {'必去' if stop['priority'] == 'required' else '可选'}",
                f"建议停留：{stop['stay_min']} 分钟",
            ]
            if leg:
                desc_parts.append(
                    f"到站交通：{'步行估算' if leg_mode == 'walk' else '公共交通'} — {leg.get('reason', '待核查')}"
                )
            if point and not is_blocked:
                access_summary = str((point.get("access") or {}).get("summary") or "访问状态未知")
                desc_parts.append(f"访问说明：{access_summary}")
                nav_url = _safe_nav_url(point, leg_mode)
                if nav_url:
                    desc_parts.append(f"Google Maps 导航：{nav_url}")
            else:
                nav_url = ""
                desc_parts.append("警告：此地点当前已撤下或不宜访问，请勿前往。")

            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:aw-stop-{stop_uid}@animeway.local",
                    f"DTSTAMP:{stamp}",
                ]
            )
            if isinstance(arr, int) and isinstance(dep, int) and dep > arr:
                lines.append(f"DTSTART;TZID=Asia/Tokyo:{_tokyo_dt_str(day['date'], arr)}")
                lines.append(f"DTEND;TZID=Asia/Tokyo:{_tokyo_dt_str(day['date'], dep)}")
            elif outcome == "visit" and isinstance(actual, int):
                end_actual = min(1439, actual + max(15, int(stop["stay_min"])))
                start_actual = min(actual, max(0, end_actual - 15))
                lines.append(f"DTSTART;TZID=Asia/Tokyo:{_tokyo_dt_str(day['date'], start_actual)}")
                lines.append(f"DTEND;TZID=Asia/Tokyo:{_tokyo_dt_str(day['date'], end_actual)}")
            else:
                # Never fabricate clock arrival times when preceding transit is unknown!
                lines.append(f"DTSTART;VALUE=DATE:{day_date.strftime('%Y%m%d')}")
                lines.append(f"DTEND;VALUE=DATE:{next_date.strftime('%Y%m%d')}")
                lines.append("TRANSP:TRANSPARENT")

            desc_text = "\n".join(desc_parts)
            lines.append(f"SUMMARY:{_ics_escape(summary)}")
            lines.append(f"DESCRIPTION:{_ics_escape(desc_text)}")
            if point and not is_blocked:
                lat, lon = float(point["lat"]), float(point["lon"])
                lines.append(f"LOCATION:{_ics_escape(f'{name} ({lat:.6f}, {lon:.6f})')}")
                lines.append(f"GEO:{lat:.6f};{lon:.6f}")
                if nav_url:
                    lines.append(f"URL:{nav_url}")
            lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(_ics_fold(line) for line in lines) + "\r\n"


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def export_trip_html(archive: dict[str, Any], catalog: dict[str, Any]) -> str:
    """Export a 100% self-contained, offline-capable and A4-printable HTML5 guidebook."""
    plan = archive["plan"]
    events = archive.get("events", [])
    result = evaluate(plan, catalog, events)
    req = plan["requirements"]
    places = _place_map(catalog)
    works_by_id = {
        str(a["id"]): str(a.get("cn") or a.get("name") or a["id"])
        for a in catalog.get("anime", [])
    }
    scenes_by_loc: dict[str, list[dict[str, Any]]] = {}
    for scene in catalog.get("scenes", []):
        if not scene.get("upstream_removed"):
            scenes_by_loc.setdefault(str(scene["location_id"]), []).append(scene)

    state_label = _STATE_LABELS.get(str(archive.get("state", "draft")), "筹备草案")
    mode_label = "短途步行为主（直线×1.35估算）" if req["mode"] == "walk" else "公共交通为主（时刻与费用待核查）"
    work_titles = "、".join(works_by_id.get(str(wid), f"作品 {wid}") for wid in req.get("anime_ids", [])) or "东京精选"

    issues_html_items: list[str] = []
    for issue in result.get("issues", []):
        sev = "冲突需处理" if issue.get("severity") == "conflict" else "行前待核查"
        loc_part = f" · {_place_name(places, str(issue['location_id']))}" if issue.get("location_id") else ""
        day_part = str(issue.get("date") or "全行程")
        badge_cls = "badge-conflict" if issue.get("severity") == "conflict" else "badge-warn"
        issues_html_items.append(
            f'<li><span class="badge {badge_cls}">{_esc(sev)}</span> '
            f"<strong>{_esc(day_part)}{_esc(loc_part)}</strong>：{_esc(issue.get('message', ''))}</li>"
        )
    issues_section = (
        '<section class="panel issues-panel"><h2>行前与现场核查清单</h2>'
        f"<ul>{''.join(issues_html_items)}</ul></section>"
        if issues_html_items
        else ""
    )

    days_sections: list[str] = []
    for day_idx, (day, check) in enumerate(zip(plan["days"], result["days"]), 1):
        totals = check["totals"]
        fare_str = "待核查" if totals["fare_jpy"] is None else f"{totals['fare_jpy']} 日元"
        walk_prefix = "步行合计" if totals["walk_complete"] else "已知步行部分"
        finish_str = (
            f"{clock(check['finish_min'])}（草案估算）"
            if totals["unknown_legs"] == 0 and isinstance(check.get("finish_min"), int)
            else "待核查（含未知交通段）"
        )

        stop_cards: list[str] = []
        for stop_idx, row in enumerate(check["rows"], 1):
            loc_id = str(row["location_id"])
            point = places.get(loc_id)
            name = _place_name(places, loc_id)
            stop = row["stop"]
            leg = row.get("leg") or {}
            leg_mode = str(leg.get("mode") or stop.get("leg_mode") or req["mode"])
            is_blocked = not point or blocked(point)
            outcome = str(row["outcome"])
            outcome_text = _OUTCOME_LABELS.get(outcome, outcome)

            arr, dep = row.get("arrival_min"), row.get("departure_min")
            if isinstance(arr, int) and isinstance(dep, int):
                time_badge = f"{clock(arr)}—{clock(dep)}（估算）"
            elif outcome == "visit" and isinstance(row.get("actual_min"), int):
                time_badge = f"用户记录到访 {clock(row['actual_min'])}"
            else:
                time_badge = "抵达/离开时刻待核查"

            checked_attr = " checked" if outcome == "visit" else ""
            meta_badges = (
                f'<span class="badge">{"必去" if stop["priority"] == "required" else "可选"}</span> '
                f'<span class="badge">建议停留 {int(stop["stay_min"])} 分钟</span> '
                f'<span class="badge badge-status">{_esc(outcome_text)}</span>'
            )

            leg_html = ""
            if leg:
                leg_title = "步行估算" if leg_mode == "walk" else "公共交通"
                override_note = "（单段覆盖）" if leg.get("overridden") else ""
                leg_html = (
                    f'<p class="leg"><strong>到站交通 · {_esc(leg_title)}{_esc(override_note)}：</strong>'
                    f'{_esc(leg.get("reason", "待核查"))}</p>'
                )

            if is_blocked:
                place_html = (
                    '<p class="blocked-alert">此地点当前已撤下、关闭或不宜访问，未提供坐标导航，请在行程中替换。</p>'
                )
            else:
                assert point is not None
                lat, lon = float(point["lat"]), float(point["lon"])
                access_summary = str((point.get("access") or {}).get("summary") or "访问状态未知，出发前请查官方信息")
                nav_url = _safe_nav_url(point, leg_mode)
                scenes = scenes_by_loc.get(loc_id, [])
                scene_lines = []
                for sc in scenes[:4]:
                    ep = f"第 {sc['episode']} 话" if sc.get("episode") else "原作场景"
                    title_sc = sc.get("title") or sc.get("summary") or sc["id"]
                    w_name = works_by_id.get(str(sc.get("anime_id", "")), "")
                    prefix_w = f"《{w_name}》" if w_name else ""
                    scene_lines.append(f"{prefix_w}{ep}：{title_sc}")
                scenes_html = (
                    f'<p class="scenes"><strong>关联场景：</strong>{_esc(" / ".join(scene_lines))}</p>'
                    if scene_lines
                    else ""
                )
                extra_tips = " · ".join(
                    part for part in (point.get("entry", ""), point.get("viewpoint", "")) if part
                )
                tips_html = f'<p class="tips">{_esc(extra_tips)}</p>' if extra_tips else ""
                links: list[str] = []
                if nav_url:
                    links.append(
                        f'<a href="{_esc(nav_url)}" target="_blank" rel="noopener noreferrer">Google Maps 导航（需联网）</a>'
                    )
                if point.get("source_url"):
                    links.append(
                        f'<a href="{_esc(point["source_url"])}" target="_blank" rel="noopener noreferrer">来源参考</a>'
                    )
                links_html = f'<p class="links">{" · ".join(links)}</p>' if links else ""
                place_html = (
                    f'<p class="coords">坐标：<code>{lat:.6f}, {lon:.6f}</code></p>'
                    f'<p class="access"><strong>访问说明：</strong>{_esc(access_summary)}</p>'
                    f"{tips_html}{scenes_html}{links_html}"
                )

            stop_cards.append(
                f'<article class="stop-card">'
                f'<div class="stop-head">'
                f'<label class="check-wrap"><input type="checkbox"{checked_attr}> '
                f'<span class="stop-title">{stop_idx}. {_esc(name)}</span></label>'
                f'<span class="time-pill">{_esc(time_badge)}</span>'
                f"</div>"
                f'<div class="badges">{meta_badges}</div>'
                f"{leg_html}{place_html}"
                f"</article>"
            )

        return_leg = check["return_leg"]
        ret_mode = "步行估算" if return_leg["mode"] == "walk" else "公共交通"
        days_sections.append(
            f'<section class="day-section">'
            f'<div class="day-header">'
            f"<h2>第 {day_idx} 天 · {_esc(day['date'])}（{_esc(clock(day['start_min']))}—{_esc(clock(day['end_min']))}）</h2>"
            f'<p class="anchors">起点：{_esc(day["start"]["name"])}（{"已确认" if day["start"]["confirmed"] else "待确认"}）'
            f' → 终点：{_esc(day["end"]["name"])}（{"已确认" if day["end"]["confirmed"] else "待确认"}）</p>'
            f'<p class="day-stats">已知移动/等待 {totals["known_moving_min"] + totals["known_waiting_min"]} 分钟 · '
            f'待核查交通 {totals["unknown_legs"]} 段 · {_esc(walk_prefix)} {totals["walk_m"] / 1000:.1f} km · '
            f"交通费用 {_esc(fare_str)} · 预计结束 {_esc(finish_str)}</p>"
            f"</div>"
            + ("".join(stop_cards) or '<p class="empty-day">当天暂未安排站点。</p>')
            + f'<p class="return-leg"><strong>返回终点（{_esc(ret_mode)}）：</strong>{_esc(return_leg["reason"])}</p>'
            + "</section>"
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(req['title'])} · AnimeWay 离线巡礼路书</title>
<style>
:root {{
  --bg: #f8fafc;
  --surface: #ffffff;
  --border: #cbd5e1;
  --text: #0f172a;
  --muted: #475569;
  --accent: #2563eb;
  --warn-bg: #fffbeb;
  --warn-border: #f59e0b;
  --conflict-bg: #fef2f2;
  --conflict-text: #b91c1c;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #0b1120;
    --surface: #111827;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #60a5fa;
    --warn-bg: #29200a;
    --warn-border: #d97706;
    --conflict-bg: #2c1014;
    --conflict-text: #fca5a5;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  padding: 20px 14px 48px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Sans", "PingFang SC", sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.55;
}}
.container {{ max-width: 820px; margin: 0 auto; }}
.hero, .panel, .day-section {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 18px;
  margin-bottom: 16px;
}}
h1 {{ margin: 0 0 8px; font-size: 1.45rem; }}
h2 {{ margin: 0 0 8px; font-size: 1.15rem; }}
.meta {{ color: var(--muted); font-size: 0.9rem; margin: 4px 0; }}
.promise {{
  margin-top: 12px;
  padding: 10px 12px;
  background: var(--warn-bg);
  border-left: 4px solid var(--warn-border);
  border-radius: 6px;
  font-size: 0.9rem;
}}
.toolbar {{ margin-top: 12px; display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }}
.print-btn {{
  padding: 7px 14px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  cursor: pointer;
  font-size: 0.88rem;
}}
.issues-panel ul {{ margin: 8px 0 0; padding-left: 18px; }}
.issues-panel li {{ margin-bottom: 6px; font-size: 0.9rem; }}
.day-header {{ border-bottom: 1px solid var(--border); padding-bottom: 10px; margin-bottom: 12px; }}
.anchors, .day-stats {{ margin: 4px 0; font-size: 0.88rem; color: var(--muted); }}
.stop-card {{
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px 14px;
  margin-bottom: 10px;
}}
.stop-head {{ display: flex; justify-content: space-between; gap: 10px; flex-wrap: wrap; align-items: baseline; }}
.check-wrap {{ font-weight: 600; font-size: 1.02rem; cursor: pointer; }}
.time-pill {{ font-size: 0.84rem; color: var(--muted); font-variant-numeric: tabular-nums; }}
.badges {{ margin: 6px 0; display: flex; gap: 6px; flex-wrap: wrap; }}
.badge {{
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--border);
  font-size: 0.78rem;
  color: var(--muted);
}}
.badge-warn {{ border-color: var(--warn-border); }}
.badge-conflict {{ background: var(--conflict-bg); color: var(--conflict-text); border-color: var(--conflict-text); }}
.leg, .coords, .access, .scenes, .tips, .links, .return-leg {{ margin: 5px 0; font-size: 0.88rem; }}
.blocked-alert {{
  margin: 8px 0;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--conflict-bg);
  color: var(--conflict-text);
  font-size: 0.88rem;
}}
a {{ color: var(--accent); text-decoration: none; }}
a:hover {{ text-decoration: underline; }}
code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.84rem; }}
@media print {{
  :root {{
    --bg: #ffffff;
    --surface: #ffffff;
    --border: #94a3b8;
    --text: #000000;
    --muted: #334155;
    --warn-bg: #f8fafc;
  }}
  body {{ padding: 0; background: #fff; }}
  .toolbar {{ display: none; }}
  .stop-card, .day-section {{ break-inside: avoid; }}
}}
</style>
</head>
<body>
<main class="container">
  <header class="hero">
    <h1>{_esc(req['title'])}</h1>
    <p class="meta">东京圣地巡礼路书 · 版本 {int(archive.get('revision') or 1)} · {_esc(state_label)} · 时区 {_esc(req['timezone'])}</p>
    <p class="meta">巡礼作品：{_esc(work_titles)} · 默认交通：{_esc(mode_label)}</p>
    <div class="promise">{_esc(result['promise'])}</div>
    <div class="toolbar">
      <button type="button" class="print-btn" onclick="window.print()">打印 / 存为 PDF</button>
      <span class="meta">本页零外部资源，可在飞行模式离线阅读；页面内勾选框仅作纸面/本地临时标记，不会同步回 AnimeWay 到访事实。</span>
    </div>
  </header>
  {issues_section}
  {''.join(days_sections)}
</main>
</body>
</html>
"""
