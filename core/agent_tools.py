"""Allowlisted business adapters, usable without Streamlit or a model executor.

Only the trusted caller supplies identity, catalog and action authorization.
Writes reuse the current Trip reducer, ownership checks and revision transaction.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from copy import deepcopy
import sqlite3
from typing import Any, Callable

from pydantic import ValidationError

from core.agent_contracts import (
    Contract, DraftInput, EditInput, EmptyInput, PlaceInput, SearchInput,
    ToolFailure, ToolMetadata, ToolResult, TripInput, TripWriteInput, PlanningInput, TripCandidateInput,
    TripDayInput, TripPlaceInput,
    TravelogueInput, TravelogueSaveInput,
)
from core.place_links import places, trip_eligible
from core.search import SearchService
from core.after_trip import AfterTripService
from core.service_errors import ErrorCode, ServiceError, service_error
from core.trip import candidates, empty_plan, evaluate, new_requirements, propose, validate_plan
from core.trip_ai import preview_operations
from core.trip_store import TripStore


@dataclass(frozen=True)
class ToolContext:
    catalog: dict
    store: TripStore | None = None
    token: str | None = field(default=None, repr=False)
    search: SearchService | None = None
    map_service: Any = None
    authorized_actions: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    arguments: type[Contract]
    handler: Callable[..., Any]
    private: bool = False
    writes: bool = False
    scope: str = "tokyo_trip"


def _store(context: ToolContext) -> TripStore:
    if context.store is None or not context.token or not context.store.has_identity(context.token):
        raise ServiceError(ErrorCode.IDENTITY_REQUIRED, "私人身份尚未就绪")
    return context.store


def _trip(args: TripInput, context: ToolContext) -> dict:
    store = _store(context)
    record = (store.get_personal_draft(context.token, args.trip_id) if args.draft
              else store.get_personal_trip(context.token, args.trip_id))
    if not record:
        raise ServiceError(ErrorCode.NOT_FOUND, "找不到此身份的行程或草案")
    if isinstance(args, TripWriteInput) and record["revision"] != args.revision:
        raise ServiceError(ErrorCode.VERSION_CONFLICT, "行程已变化，请重新读取后操作")
    if args.draft:
        record = {**record, "state": "draft", "events": []}
    return record


def _search_works(args: SearchInput, context: ToolContext) -> Any:
    if context.search is None:
        raise ServiceError(ErrorCode.SERVICE_DISABLED, "公开检索暂不可用")
    return context.search.search_anime(args.query, k=args.limit)


def _search_places(args: SearchInput, context: ToolContext) -> Any:
    if context.search is None:
        raise ServiceError(ErrorCode.SERVICE_DISABLED, "公开检索暂不可用")
    indexed = context.search.search_spots(args.query, k=args.limit)
    mapping = {(str(upstream["anime_id"]), str(upstream["record_id"])): place
               for place in context.catalog["locations"] for upstream in place.get("upstream", [])}
    result = []
    for row in indexed:
        place = mapping.get((str(row.get("anime_id", "")), str(row.get("id", ""))))
        if place:
            result.append({**row, "id": place["id"], "name": place["name"],
                           "lat": place["lat"], "lon": place["lon"], "access": place.get("access", {}),
                           "source_url": place.get("source_url", ""), "source_scope": "tokyo_trip",
                           "planning_eligible": trip_eligible(place, context.catalog)})
        else:
            result.append({**row, "source_scope": "discovery", "planning_eligible": False})
    return result


def _place(args: PlaceInput, context: ToolContext) -> dict:
    if context.map_service is not None:
        detail = context.map_service.get_place(args.location_id)
        if detail:
            return detail
    point = places(context.catalog).get(args.location_id)
    if not point:
        raise ServiceError(ErrorCode.NOT_FOUND, "当前资料中没有此地点")
    return deepcopy({"place": point,
                     "scenes": [s for s in context.catalog.get("scenes", [])
                                if s["location_id"] == args.location_id],
                     "source_refs": [s for s in context.catalog.get("sources", [])
                                     if s["id"] in point.get("source_ids", [])]})


def _scenes(args: PlaceInput, context: ToolContext) -> dict:
    detail = _place(args, context)
    return {"scenes": detail["scenes"], "source_refs": detail.get("source_refs", [])}


def _list_trips(args: EmptyInput, context: ToolContext) -> dict:
    store = _store(context)
    return {"trips": store.list_personal_trips(context.token),
            "drafts": store.list_personal_drafts(context.token)}


def _evaluate(args: TripInput, context: ToolContext) -> dict:
    record = _trip(args, context)
    from core.journey import JourneyService
    check = evaluate(record["plan"], context.catalog, record["events"]) if args.draft else JourneyService(_store(context), context.catalog).check(context.token, record)
    return {"id": record["id"], "revision": record["revision"],
            "evaluation": check}


def _create(args: DraftInput, context: ToolContext) -> dict:
    plan = validate_plan(args.plan)
    selected = {s["location_id"] for d in plan["days"] for s in d["stops"]}
    if not selected <= {p["id"] for p in candidates(plan, context.catalog)}:
        raise ServiceError(ErrorCode.INVALID_INPUT, "新草案只能选择关联作品的当前精选候选地点")
    check = evaluate(plan, context.catalog)
    record = _store(context).create_personal_draft(context.token, plan, args.source)
    return {**record, "evaluation": check}


def _operations(args: EditInput) -> list[dict]:
    return [op.model_dump(exclude_none=True) for op in args.operations]


def _preview(args: EditInput, context: ToolContext) -> dict:
    record = _trip(args, context)
    result = preview_operations(record, {"operations": _operations(args)}, context.catalog)
    if not args.draft:
        from core.journey import JourneyService
        service = JourneyService(_store(context), context.catalog)
        result["evaluation"] = service.check(context.token, record, plan=result["plan"])
        result["journey_basis"] = service.proposal_basis(context.token, record)
    return result


def _journey(args: TripInput, context: ToolContext) -> dict:
    record = _trip(args, context)
    if args.draft:
        raise ServiceError(ErrorCode.INVALID_INPUT, "请先保存并开始当天行程")
    from core.journey import JourneyService
    return JourneyService(_store(context), context.catalog).view(context.token, record)


def _weather(args: TripDayInput, context: ToolContext) -> dict:
    view = _journey(args, context)
    if args.date not in {d["date"] for d in _trip(args, context)["plan"]["days"]}:
        raise ServiceError(ErrorCode.INVALID_INPUT, "天气日期不在当前行程中")
    value = view["weather"].get(args.date)
    return {"revision": view["revision"], "date": args.date,
            "forecast": value if value and value["fresh"] else None,
            "status": "forecast" if value and value["fresh"] else "unknown",
            "source_url": "https://www.jma.go.jp/bosai/forecast/#area_type=offices&area_code=130000",
            "reason": "仅使用当天模式明确刷新的区域模型预报；过期保留未知，请核查气象厅"}


def _official(args: TripPlaceInput, context: ToolContext) -> dict:
    record = _trip(args, context)
    if args.draft:
        raise ServiceError(ErrorCode.INVALID_INPUT, "请先保存行程")
    from core.journey import JourneyService
    return JourneyService(_store(context), context.catalog).official(context.token, record, args.location_id)


def _apply(args: EditInput, context: ToolContext) -> dict:
    preview = _preview(args, context)
    store = _store(context)
    if args.draft:
        record = store.apply_draft_ai_operations(context.token, args.trip_id, args.revision,
                                                _operations(args), context.catalog)
    else:
        record = store.apply_ai_operations(context.token, args.trip_id, args.revision,
                                          _operations(args), context.catalog)
    return {**record, "evaluation": preview["evaluation"]}


def _after_service(args: TripInput, context: ToolContext) -> AfterTripService:
    _trip(args, context)
    if args.draft:
        raise ServiceError(ErrorCode.INVALID_INPUT, "请先保存行程；未保存计划不能作为旅行经历")
    from core.after_trip import AfterTripService
    return AfterTripService(_store(context), context.catalog)


def _history(args: TripInput, context: ToolContext) -> dict:
    result = _after_service(args, context).facts(context.token, args.trip_id)
    result["evidence"] = result["evidence"][:50]
    return result


def _travelogue(args: TravelogueInput, context: ToolContext) -> dict:
    return _after_service(args, context).preview(context.token, args.trip_id, args.revision, args.evidence_ids)


def _media(args: TripInput, context: ToolContext) -> dict:
    return _after_service(args, context).media(context.token, args.trip_id)


def _rediscovery(args: TripInput, context: ToolContext) -> dict:
    result = _after_service(args, context).rediscovery(context.token, args.trip_id)
    result.pop("visited_ids", None)
    return result


def _save_travelogue(args: TravelogueSaveInput, context: ToolContext) -> dict:
    from core.after_trip import AfterTripService
    return AfterTripService(_store(context), context.catalog).store.create_travelogue(context.token, args.preview, context.catalog)


def _save(args: TripWriteInput, context: ToolContext) -> dict:
    if not args.draft:
        raise ServiceError(ErrorCode.INVALID_INPUT, "save_trip 只把未保存草案保存为同 ID 的个人 Trip")
    record = _trip(args, context)
    # Current withdrawals are visible at the save boundary, not silently removed.
    evaluation = evaluate(record["plan"], context.catalog)
    saved = _store(context).commit_personal_draft(context.token, args.trip_id, args.revision)
    return {**saved, "evaluation": evaluation}


def _plan(args: PlanningInput, context: ToolContext) -> dict:
    known = {str(a["id"]) for a in context.catalog["anime"]}
    if not set(args.anime_ids) <= known:
        raise ServiceError(ErrorCode.INVALID_INPUT, "作品不在当前东京精选范围中")
    req = new_requirements(args.start_date, args.day_count, anime_ids=args.anime_ids, title=args.title)
    req.update(pace=args.pace, mode=args.mode, must_ids=args.must_ids,
               excluded_ids=args.excluded_ids, max_walk_m=args.max_walk_m)
    plan = empty_plan(req)
    if args.arrival:
        plan["days"][0].update(start_min=840, day_type="arrival", meal_min=30)
    for day in plan["days"]:
        day["end_min"] = args.end_min
    plan = validate_plan(plan)
    if not set(args.must_ids) <= {p["id"] for p in candidates(plan, context.catalog)}:
        raise ServiceError(ErrorCode.INVALID_INPUT, "必去地点不在当前作品的可用精选候选中，请先核对地点身份和访问状态")
    options = [{**item, "evaluation": evaluate(item["plan"], context.catalog)}
               for item in propose(plan, context.catalog)
               if any(day["stops"] for day in item["plan"]["days"])]
    if not options:
        raise ServiceError(ErrorCode.NOT_FOUND, "没有当前可用的精选地点，请调整作品或排除条件")
    return {"alternatives": options}


def _trip_candidates(args: TripCandidateInput, context: ToolContext) -> dict:
    record = _trip(args, context)
    pool = candidates(record["plan"], context.catalog)
    if args.query:
        pool = [p for p in pool if args.query.casefold() in (p["name"] + " " + " ".join(p.get("aliases", []))).casefold()]
    return {"candidates": [{"id": p["id"], "name": p["name"], "area": p["destination_id"],
                             "access": p.get("access", {}), "source_url": p.get("source_url", "")}
                            for p in pool[:args.limit]], "total": len(pool)}


SPECS = (
    ToolSpec("search_works", "搜索作品资料；结果不保证存在可规划地点", SearchInput, _search_works, scope="discovery"),
    ToolSpec("search_places", "发现来源点位；全库结果不自动成为 Trip 候选", SearchInput, _search_places, scope="discovery"),
    ToolSpec("get_place", "读取地点、访问状态、场景与来源，保留未知值", PlaceInput, _place, scope="discovery"),
    ToolSpec("get_scenes", "读取已有场景关联与来源，不推测集数或机位", PlaceInput, _scenes, scope="discovery"),
    ToolSpec("list_trips", "读取当前身份的个人行程与草案", EmptyInput, _list_trips, private=True),
    ToolSpec("get_trip", "读取当前身份的行程或草案", TripInput, _trip, private=True),
    ToolSpec("evaluate_trip", "按统一规则评估当前行程，未知交通不补零", TripInput, _evaluate, private=True),
    ToolSpec("create_trip_draft", "从有效计划创建精选范围草案", DraftInput, _create, private=True, writes=True),
    ToolSpec("propose_trip_edits", "预览 1—3 项局部修改，不写入行程", EditInput, _preview, private=True),
    ToolSpec("apply_trip_edits", "在授权和版本检查后应用局部修改", EditInput, _apply, private=True, writes=True),
    ToolSpec("save_trip", "明确保存草案，保留同一 Trip ID", TripWriteInput, _save, private=True, writes=True),
    ToolSpec("plan_trip", "用精选候选与规则生成东京 1—3 日方案；不创建住宿坐标或交通事实", PlanningInput, _plan),
    ToolSpec("get_trip_candidates", "查询当前 Trip 的可替换精选候选及其稳定地点 ID", TripCandidateInput, _trip_candidates, private=True),
    ToolSpec("get_journey", "读取当天实际起点状态、剩余评估与已缓存来源；不定位、不联网或记录到访", TripInput, _journey, private=True),
    ToolSpec("get_weather", "读取当前行程指定日期的已刷新天气；过期或未查询保持未知", TripDayInput, _weather, private=True),
    ToolSpec("get_official_info", "读取地点准入的官方链接及新鲜摘录；不推断营业、闭店或入内许可", TripPlaceInput, _official, private=True),
    ToolSpec("get_trip_history", "读取当前行程仍有效的确认到访和日志口径；计划、未来、撤销与删除不进入游记", TripInput, _history, private=True),
    ToolSpec("propose_travelogue", "选择或排序当前确认事实生成私人游记提案；不允许自由编造文字、交通、停留或经历", TravelogueInput, _travelogue, private=True),
    ToolSpec("get_trip_media", "读取确认记录的照片数量和已有场景关联；不发送图片或私人说明，不做图像识别", TripInput, _media, private=True),
    ToolSpec("get_rediscovery", "查询明确兴趣及确认到访关联的未访精选候选，保留访问待核查状态", TripInput, _rediscovery, private=True),
    ToolSpec("save_travelogue", "可信确认后保存完全匹配的事实游记为私密草稿，不发布", TravelogueSaveInput, _save_travelogue, private=True, writes=True),
)


class ToolRegistry:
    def __init__(self) -> None:
        self._specs = {spec.name: spec for spec in SPECS}

    def definitions(self, names: tuple[str, ...] | None = None) -> list[dict]:
        """Function declarations contain no credentials or authorization flags."""
        return [{"type": "function", "function": {"name": s.name, "description": s.description,
                 "parameters": s.arguments.model_json_schema()}} for s in SPECS if names is None or s.name in names]

    def execute(self, name: str, arguments: dict, context: ToolContext) -> ToolResult:
        spec = self._specs.get(name)
        meta = ToolMetadata(scope="discovery" if spec and spec.scope == "discovery" else "tokyo_trip",
                            catalog_version=str(context.catalog.get("version", "")))
        try:
            if spec is None:
                raise ServiceError(ErrorCode.UNKNOWN_TOOL, "工具不在允许列表中")
            args = spec.arguments.model_validate(arguments)
            if spec.private:
                _store(context)
            if spec.writes and name not in context.authorized_actions:
                raise ServiceError(ErrorCode.ACTION_NOT_AUTHORIZED, "本次用户操作尚未授权该写入动作")
            data = spec.handler(args, context)
            if isinstance(data, dict):
                meta.trip_revision = data.get("revision", data.get("base_revision"))
                meta.source_refs = data.get("source_refs", [])
                if data.get("source_url") and not meta.source_refs:
                    meta.source_refs = [{k: data[k] for k in ("source_url", "checked_at", "expires_at", "status") if k in data}]
                check = data.get("evaluation", {})
                meta.unknowns = list(dict.fromkeys(i["code"] for i in check.get("issues", [])
                                                  if i["severity"] != "conflict"))
            return ToolResult(ok=True, data=data, meta=meta)
        except ValidationError:
            error = ServiceError(ErrorCode.INVALID_INPUT, "工具参数不符合契约，不能包含身份、额外字段或无效类型")
        except (ValueError, OSError, sqlite3.Error) as exc:
            error = service_error(exc)
        return ToolResult(ok=False, error=ToolFailure(**error.payload()), meta=meta)
