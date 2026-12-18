"""Strict, serializable tool contracts; authentication is never a model argument."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Identifier = Annotated[str, Field(pattern=r"^[\w.:-]{1,200}$")]
Revision = Annotated[int, Field(ge=1, le=1_000_000)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SearchInput(Contract):
    query: Annotated[str, Field(min_length=1, max_length=2000)]
    limit: Annotated[int, Field(ge=1, le=50)] = 20


class PlaceInput(Contract):
    location_id: Identifier


class EmptyInput(Contract):
    pass


class TripInput(Contract):
    trip_id: Identifier
    draft: bool = False


class TripWriteInput(TripInput):
    revision: Revision


class PlanInput(Contract):
    plan: dict[str, Any]


class DraftInput(PlanInput):
    source: Literal["manual", "routebook", "map", "handbook", "backpack"] = "manual"


class EditOperation(Contract):
    kind: Literal["add", "remove", "replace", "stay", "move", "end_time", "meal", "break", "buffer"]
    date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    location_id: Identifier | None = None
    replacement_id: Identifier | None = None
    value: int | None = None
    position: Annotated[int, Field(ge=0, le=9)] | None = None


class EditInput(TripWriteInput):
    operations: Annotated[list[EditOperation], Field(min_length=1, max_length=3)]


class ActiveEditInput(Contract):
    operations: Annotated[list[EditOperation], Field(min_length=1, max_length=3)]


class PlanningInput(Contract):
    start_date: Annotated[str, Field(min_length=1, max_length=10)]
    day_count: Annotated[int, Field(ge=1, le=3)] = 1
    anime_ids: Annotated[list[Identifier], Field(min_length=1, max_length=3)]
    title: Annotated[str, Field(min_length=1, max_length=100)] = "我的东京巡礼"
    pace: Literal["relaxed", "normal"] = "relaxed"
    mode: Literal["walk", "transit"] = "walk"
    must_ids: Annotated[list[Identifier], Field(max_length=30)] = Field(default_factory=list)
    excluded_ids: Annotated[list[Identifier], Field(max_length=100)] = Field(default_factory=list)
    arrival: bool = False
    end_min: Annotated[int, Field(ge=1, le=1439)] = 1080
    max_walk_m: Annotated[int, Field(ge=500, le=20000)] = 6000


class CandidateInput(Contract):
    query: Annotated[str, Field(max_length=2000)] = ""
    limit: Annotated[int, Field(ge=1, le=50)] = 35


class TripCandidateInput(TripInput, CandidateInput):
    pass


class DayInput(Contract):
    date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]


class TripDayInput(TripInput, DayInput):
    pass


class TripPlaceInput(TripInput, PlaceInput):
    pass


class TravelogueSelection(Contract):
    evidence_ids: Annotated[list[Identifier], Field(min_length=1, max_length=30)] | None = None


class TravelogueInput(TripWriteInput, TravelogueSelection):
    pass


class TravelogueSaveInput(Contract):
    preview: dict[str, Any]


class ToolFailure(Contract):
    code: str
    message: str
    retryable: bool = False


class ToolMetadata(Contract):
    contract_version: int = 1
    scope: Literal["discovery", "tokyo_trip"]
    catalog_version: str = ""
    trip_revision: int | None = None
    source_refs: list[dict[str, Any]] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)


class ToolResult(Contract):
    ok: bool
    data: Any = None
    error: ToolFailure | None = None
    meta: ToolMetadata
