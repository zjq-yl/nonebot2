"""Typed boundary for Muse's versioned persona events and task skills."""

from datetime import date, datetime
from re import fullmatch
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

EventState = Literal["planned", "ongoing", "done", "cancelled"]
EventSource = Literal["routine", "autonomous", "tool", "admin"]
EventVisibility = Literal["public", "trusted"]


class LifeEvent(BaseModel):
    """The same event representation is used for creation and updates."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=60)
    content: str = Field(min_length=1, max_length=420)
    kind: str = Field(min_length=1, max_length=40)
    state: EventState
    on_date: date
    planned_start: datetime | None = None
    planned_end: datetime | None = None
    actual_start: datetime | None = None
    actual_end: datetime | None = None
    source: EventSource
    visibility: EventVisibility

    @model_validator(mode="after")
    def check_times(self) -> "LifeEvent":
        times = (
            self.planned_start,
            self.planned_end,
            self.actual_start,
            self.actual_end,
        )
        if any(value is not None and value.utcoffset() is None for value in times):
            raise ValueError("事件时间必须包含时区")
        if (
            self.planned_start
            and self.planned_end
            and self.planned_end <= self.planned_start
        ):
            raise ValueError("计划结束时间必须晚于开始时间")
        if (
            self.actual_start
            and self.actual_end
            and self.actual_end <= self.actual_start
        ):
            raise ValueError("实际结束时间必须晚于开始时间")
        if self.state == "planned" and not (self.planned_start and self.planned_end):
            raise ValueError("计划中的事件需要起止时间")
        if self.state == "ongoing" and self.actual_start is None:
            raise ValueError("进行中的事件需要实际开始时间")
        if self.state == "done" and not (self.actual_start and self.actual_end):
            raise ValueError("已完成的事件需要实际起止时间")
        return self


class StoredLifeEvent(BaseModel):
    """Read old Muse events too; legacy records may have no exact times."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    event_id: str
    revision: int = Field(ge=1)
    title: str
    content: str
    kind: str
    state: EventState
    on_date: date
    planned_start: datetime | None = None
    planned_end: datetime | None = None
    actual_start: datetime | None = None
    actual_end: datetime | None = None
    source: EventSource
    visibility: EventVisibility


class LifeEventSearch(BaseModel):
    skill_version: str
    events: list[StoredLifeEvent]


class LifeEventWrite(BaseModel):
    event: StoredLifeEvent
    skill_version: str


class PersonaSkill(BaseModel):
    name: str
    version: str
    content: str


class TaskSkillSummary(BaseModel):
    name: str
    description: str
    version: str


class TaskSkill(TaskSkillSummary):
    content: str


class TaskSkillList(BaseModel):
    skills: list[TaskSkillSummary]


class MuseLifeClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 3.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=self.timeout,
        )

    @staticmethod
    def _path(persona_id: str) -> str:
        if not persona_id.isdecimal():
            raise ValueError("无效账号")
        return f"/v1/personas/xiaoli/{persona_id}"

    async def skill(self, persona_id: str) -> PersonaSkill:
        async with self._http() as http:
            response = await http.get(f"{self._path(persona_id)}/skill")
            response.raise_for_status()
            return PersonaSkill.model_validate(response.json())

    async def search_events(
        self,
        persona_id: str,
        *,
        query: str = "",
        on_date: date | None = None,
        event_id: str | None = None,
        limit: int = 5,
    ) -> LifeEventSearch:
        body = {
            "query": query,
            "on_date": on_date.isoformat() if on_date else None,
            "event_id": event_id,
            "limit": limit,
        }
        async with self._http() as http:
            response = await http.post(
                f"{self._path(persona_id)}/events/search", json=body
            )
            response.raise_for_status()
            return LifeEventSearch.model_validate(response.json())

    async def put_event(
        self,
        persona_id: str,
        event_id: str,
        event: LifeEvent,
        *,
        request_id: str,
        expected_revision: int,
    ) -> LifeEventWrite:
        identifier = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}"
        if not fullmatch(identifier, event_id) or not fullmatch(identifier, request_id):
            raise ValueError(event_id)
        body = {
            "request_id": request_id,
            "expected_revision": expected_revision,
            "event": event.model_dump(mode="json"),
        }
        async with self._http() as http:
            response = await http.put(
                f"{self._path(persona_id)}/events/{event_id}", json=body
            )
            response.raise_for_status()
            return LifeEventWrite.model_validate(response.json())

    async def task_skills(self) -> list[TaskSkillSummary]:
        async with self._http() as http:
            response = await http.get("/v1/task-skills")
            response.raise_for_status()
            return TaskSkillList.model_validate(response.json()).skills

    async def task_skill(self, name: str) -> TaskSkill:
        if not name or "/" in name:
            raise ValueError(name)
        async with self._http() as http:
            response = await http.get(f"/v1/task-skills/{name}")
            response.raise_for_status()
            return TaskSkill.model_validate(response.json())
