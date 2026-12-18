"""Bounded provider adapters. Credentials, URLs and acceptance are server-owned."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests

from core.service_errors import ErrorCode, ServiceError

TOKYO = ZoneInfo("Asia/Tokyo")
TRANSIT_VERSION = "navitime-tokyo-v1"
TRANSIT_HOST = "navitime-route-totalnavi.p.rapidapi.com"
TRANSIT_DOC = "https://api-sdk.navitime.co.jp/api/specs/api_guide/route_transit.html"
SAMPLE_IDS = {"local_rail", "transfer", "pin_to_pin", "weekend", "last_train", "no_route"}
OFFICIAL_HOSTS = frozenset({"bocchi.rocks", "fng.or.jp", "senrogai.com", "sugajinjya.or.jp",
    "www.city.bunkyo.lg.jp", "www.city.chiyoda.lg.jp", "www.city.chuo.lg.jp",
    "www.city.nerima.tokyo.jp", "www.city.setagaya.lg.jp", "www.city.shibuya.tokyo.jp",
    "www.city.sumida.lg.jp", "www.city.toshima.lg.jp", "www.env.go.jp", "www.jreast.co.jp",
    "www.kotsu.metro.tokyo.jp", "www.loft-prj.co.jp", "www.namiyoke.or.jp",
    "www.nipponbudokan.or.jp", "www.odakyu-life.jp", "www.odakyu.jp",
    "www.tokyo-park.or.jp", "www.tokyo-solamachi.jp", "www.tptc.co.jp", "www.village-v.co.jp"})


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def fresh(value: dict, now: datetime | None = None) -> bool:
    try:
        at = datetime.fromisoformat(value["checked_at"])
        end = datetime.fromisoformat(value["expires_at"])
        current = now or utc_now()
        return at.tzinfo is not None and end.tzinfo is not None and at <= current < end
    except (KeyError, TypeError, ValueError):
        return False


def stamp(now: datetime, seconds: int) -> dict:
    return {"checked_at": now.isoformat(), "expires_at": (now + timedelta(seconds=seconds)).isoformat()}


def read_response(url: str, *, params: dict | None = None, headers: dict | None = None,
                  get: Callable[..., Any] = requests.get, html: bool = False) -> Any:
    """Never retry, follow redirects, log errors/credentials, or read an unbounded body."""
    try:
        with get(url, params=params, headers=headers, timeout=(3, 8),
                 allow_redirects=False, stream=True) as response:
            if response.status_code == 429:
                raise ServiceError(ErrorCode.PROVIDER_RATE_LIMITED, "提供方限流，请稍后手动刷新", retryable=True)
            if response.status_code != 200:
                raise ServiceError(ErrorCode.PROVIDER_UNAVAILABLE, "提供方未返回可用资料；保留未知", retryable=True)
            kind = response.headers.get("Content-Type", "").lower()
            if (html and "text/html" not in kind) or (not html and "json" not in kind):
                raise ValueError("unsupported content")
            chunks, size = [], 0
            for chunk in response.iter_content(8192):
                size += len(chunk)
                if size > 512_000:
                    raise ValueError("response too large")
                chunks.append(chunk)
            body = b"".join(chunks).decode("utf-8")
            return body if html else json.loads(body)
    except ServiceError:
        raise
    except requests.Timeout as exc:
        raise ServiceError(ErrorCode.PROVIDER_TIMEOUT, "查询超时；没有自动重试", retryable=True) from exc
    except requests.RequestException as exc:
        raise ServiceError(ErrorCode.PROVIDER_UNAVAILABLE, "查询暂不可用；请核对外部来源", retryable=True) from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise ServiceError(ErrorCode.PROVIDER_RESPONSE_INVALID, "提供方资料格式无效，不能用来确认行程") from exc


def acceptance(path: str = "", *, now: datetime | None = None) -> dict:
    """Only a deployment review artifact can admit timetable references to evaluation."""
    result = {"accepted": False, "review_id": "", "reason": "东京代表路线尚未完成真实提供方验收"}
    if not path:
        return result
    try:
        raw = Path(path).read_bytes()
        if len(raw) > 32_000:
            return result
        value = json.loads(raw)
        current = now or utc_now()
        reviewed = datetime.fromisoformat(value["reviewed_at"])
        expiry = datetime.fromisoformat(value["expires_at"])
        samples = value["samples"]
        if (value["provider"] != "navitime" or value["policy_version"] != TRANSIT_VERSION
                or value["status"] != "accepted" or not isinstance(value["review_id"], str)
                or not 1 <= len(value["review_id"]) <= 100
                or not reviewed.tzinfo or not expiry.tzinfo or not reviewed <= current < expiry
                or expiry - reviewed > timedelta(days=30)
                or {s["id"] for s in samples} != SAMPLE_IDS
                or len(samples) != len(SAMPLE_IDS)
                or any(s["passed"] is not True or not str(s["evidence"]).strip() for s in samples)):
            return result
        return {"accepted": True, "review_id": value["review_id"], "expires_at": value["expires_at"],
                "reason": "已载入部署方交通验收记录；时刻表参考仍不代表实时运行"}
    except (OSError, ValueError, KeyError, TypeError):
        return result


def number(value: Any, low: float, high: float) -> float:
    if type(value) not in {int, float} or not math.isfinite(value) or not low <= value <= high:
        raise ValueError("invalid numeric fact")
    return value


class NavitimeProvider:
    def __init__(self, *, key: str | None = None, review_path: str | None = None,
                 get: Callable[..., Any] = requests.get, clock: Callable[[], datetime] = utc_now) -> None:
        self.key = key if key is not None else os.getenv("NAVITIME_RAPIDAPI_KEY", "")
        self.review_path = review_path if review_path is not None else os.getenv("ANIMEWAY_TRANSIT_ACCEPTANCE", "")
        self.get, self.clock = get, clock

    def capability(self) -> dict:
        review = acceptance(self.review_path, now=self.clock())
        if not self.key:
            review.update(accepted=False, reason="未配置铁路接口；交通保持未知")
        return {"configured": bool(self.key), "provider": "navitime", "policy_version": TRANSIT_VERSION,
                **review, "source_url": TRANSIT_DOC}

    def query(self, leg: dict) -> dict:
        if not self.key:
            raise ServiceError(ErrorCode.SERVICE_DISABLED, "未配置日本交通提供方；请使用外部地图核查")
        if leg["mode"] != "transit" or leg["departure_min"] is None or not leg["from_coord"] or not leg["to_coord"]:
            raise ServiceError(ErrorCode.INVALID_INPUT, "交通查询需要已确认的两端及日本出发时间")
        try:
            for coord in (leg["from_coord"], leg["to_coord"]):
                if len(coord) != 2:
                    raise ValueError("invalid coordinate pair")
                number(coord[0], 35.4, 35.9)
                number(coord[1], 139.3, 139.95)
            if type(leg["departure_min"]) is not int or not 0 <= leg["departure_min"] < 1440:
                raise ValueError("invalid departure")
        except (ValueError, TypeError) as exc:
            raise ServiceError(ErrorCode.INVALID_INPUT, "需使用东京范围内的有效坐标与出发时间") from exc
        start = datetime.fromisoformat(f"{leg['date']}T00:00:00").replace(tzinfo=TOKYO) + timedelta(minutes=leg["departure_min"])
        params = {"start": ",".join(map(str, leg["from_coord"])), "goal": ",".join(map(str, leg["to_coord"])),
                  "start_time": start.strftime("%Y-%m-%dT%H:%M:%S"), "datum": "wgs84", "coord_unit": "degree",
                  "use_car": "false", "use_share_cycle": "false", "train_data": "timetable", "limit": 1,
                  "unuse": "domestic_flight.ferry.shuttle_bus.highway_bus.local_bus", "lang": "ja"}
        body = read_response(f"https://{TRANSIT_HOST}/route_transit", params=params,
                             headers={"X-RapidAPI-Key": self.key, "X-RapidAPI-Host": TRANSIT_HOST}, get=self.get)
        return self.parse(body, leg, start)

    def parse(self, body: dict, leg: dict, start: datetime) -> dict:
        now, capability = self.clock(), self.capability()
        base = {**leg, "provider": "navitime", "provider_version": TRANSIT_VERSION, "source_url": TRANSIT_DOC,
                "travel_min": None, "move_min": None, "wait_min": None, "walk_m": None,
                "fare_jpy": None, "reference_fare_jpy": None, "fare_status": "unknown",
                "accepted": capability["accepted"], "review_id": capability["review_id"],
                "review_expires_at": capability.get("expires_at", ""), **stamp(now, 300), "exact": False}
        try:
            if not isinstance(body.get("items"), list):
                raise ValueError("missing routes")
            if not body["items"]:
                return {**base, "status": "no_route", "reason": "提供方未找到当前条件下的铁路路线；时间和费用保持未知"}
            route = body["items"][0]
            move = route["summary"]["move"]
            modes = move["move_types"]
            allowed = {"walk", "superexpress_train", "sleeper_ultraexpress", "ultraexpress_train",
                       "express_train", "rapid_train", "semiexpress_train", "local_train"}
            if not isinstance(modes, list) or not modes or not set(modes) <= allowed or not any(m != "walk" for m in modes):
                raise ValueError("mode substitution")
            def local_time(value: str) -> datetime:
                parsed = datetime.fromisoformat(value)
                if parsed.tzinfo is not None and parsed.utcoffset() != timedelta(hours=9):
                    raise ValueError("unexpected timezone")
                return parsed.replace(tzinfo=TOKYO)
            departure = local_time(move["from_time"])
            arrival = local_time(move["to_time"])
            duration = number(move["time"], 1, 1440)
            if not start <= departure < arrival or abs((arrival - departure).total_seconds() / 60 - duration) > 1:
                raise ValueError("inconsistent times")
            for key, coord in (("start", leg["from_coord"]), ("goal", leg["to_coord"])):
                point = route["summary"][key]["coord"]
                if abs(number(point["lat"], 35.4, 35.9) - coord[0]) > .002 or abs(number(point["lon"], 139.3, 139.95) - coord[1]) > .002:
                    raise ValueError("different endpoints")
            reference = move.get("reference_fare", {}).get("lowest_total_ticket")
            if reference is not None:
                number(reference, 0, 100_000)
            return {**base, "status": "provider_reference", "actual_mode": "transit",
                    "travel_min": math.ceil((arrival - start).total_seconds() / 60),
                    "move_min": None, "wait_min": None, "walk_m": None, "fare_jpy": None,
                    "reference_fare_jpy": reference, "fare_status": "unknown",
                    "reason": "铁路时刻表参考（含从请求时刻起等待）；移动与等待未拆分，站内步行和完整费用未知，运行变化请核查"}
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
            raise ServiceError(ErrorCode.PROVIDER_RESPONSE_INVALID, "交通返回未通过时间、端点和方式核对；未使用结果") from exc


class WeatherProvider:
    """Tokyo-area daily model forecast. Does not send a private GPS coordinate."""
    FIELDS = {"temperature_2m_min": (-100, 70, "°C"), "temperature_2m_max": (-100, 70, "°C"),
              "precipitation_probability_max": (0, 100, "%"), "wind_speed_10m_max": (0, 500, "km/h")}

    def __init__(self, *, enabled: bool | None = None, get: Callable[..., Any] = requests.get,
                 clock: Callable[[], datetime] = utc_now) -> None:
        self.enabled = enabled if enabled is not None else os.getenv("ANIMEWAY_WEATHER_ENABLED") == "1"
        self.get, self.clock = get, clock

    def query(self, day: str) -> dict:
        if not self.enabled:
            raise ServiceError(ErrorCode.SERVICE_DISABLED, "天气查询未启用，请打开气象厅官方预报")
        current = self.clock()
        target = date.fromisoformat(day)
        if not 0 <= (target - current.astimezone(TOKYO).date()).days < 14:
            raise ServiceError(ErrorCode.INVALID_INPUT, "天气查询仅支持东京今天起 14 天；其他日期保持未知")
        body = read_response("https://api.open-meteo.com/v1/forecast", params={"latitude": 35.68, "longitude": 139.76,
            "daily": ",".join(self.FIELDS), "timezone": "Asia/Tokyo", "start_date": day, "end_date": day}, get=self.get)
        try:
            if body["timezone"] != "Asia/Tokyo" or body["daily"]["time"] != [day]:
                raise ValueError("wrong date or timezone")
            values = {}
            for name, (low, high, unit) in self.FIELDS.items():
                if body["daily_units"][name] != unit or len(body["daily"][name]) != 1:
                    raise ValueError("invalid units or length")
                raw = body["daily"][name][0]
                values[name] = None if raw is None else number(raw, low, high)
            if values["temperature_2m_min"] is not None and values["temperature_2m_max"] is not None and values["temperature_2m_min"] > values["temperature_2m_max"]:
                raise ValueError("temperature range")
            return {"status": "forecast", "provider": "open_meteo", "date": day, "timezone": "Asia/Tokyo",
                    "area": "东京中心区域；局部天气可能不同", "values": values, **stamp(current, 3600),
                    "source_url": "https://open-meteo.com/en/docs", "attribution": "Weather data by Open-Meteo.com",
                    "reason": "模型预报；不是现场观测或气象厅警报"}
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise ServiceError(ErrorCode.PROVIDER_RESPONSE_INVALID, "天气日期、单位或数值无效；保留未知") from exc


class _PageText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in {"script", "style", "noscript"}:
            self.skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"}:
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data: str) -> None:
        if not self.skip and data.strip():
            self.parts.append(data.strip())


def official_url(point: dict) -> str:
    value = (point.get("access") or {}).get("source_url", "")
    try:
        url = urlsplit(value)
        return value if (url.scheme == "https" and url.hostname in OFFICIAL_HOSTS and not url.username
                         and not url.password and url.port in {None, 443} and not url.fragment) else ""
    except (ValueError, TypeError):
        return ""


def official_query(point: dict, *, get: Callable[..., Any] = requests.get,
                   now: datetime | None = None) -> dict:
    url = official_url(point)
    if not url:
        raise ServiceError(ErrorCode.SERVICE_DISABLED, "该地点没有已准入的官方页面，请人工核查来源")
    body = read_response(url, get=get, html=True)
    parser = _PageText()
    parser.feed(body)
    return {"status": "page_reference", "location_id": point["id"], "source_url": url,
            "text": " ".join(parser.parts)[:1200], **stamp(now or utc_now(), 21600),
            "opening_hours": None, "closure": None,
            "reason": "官方网页摘录供核查；抓取成功不代表当日营业、入内或摄影许可已确认"}
