"""Concrete role activities whose phase follows the Beijing clock."""

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from functools import lru_cache
from pathlib import Path
from random import Random

from nonebot import get_driver, get_plugin_config
from pydantic import BaseModel, ConfigDict, Field

from .work_schedule import personal_project_time

_DAYS_PER_WEEK = 7
_FOCUS_STARTS = range(9 * 60, 19 * 60 + 1)
_MENUS = ("番茄牛腩饭", "鸡丝凉面", "菌菇鸡肉饭", "馄饨", "青菜鸡蛋面", "照烧鸡腿饭")
_BREAKFASTS = ("豆浆和包子", "鸡蛋三明治", "馄饨", "小米粥和鸡蛋", "饭团和牛奶")
_PLANS = Path(__file__).resolve().parents[4] / "data" / "xiaoli-life-plans.sqlite3"


class LifeScheduleConfig(BaseModel):
    life_sleep_enabled: bool = True
    life_breakfast_time: time = time(9)
    life_lunch_time: time = time(12)
    life_dinner_time: time = time(18)
    life_meal_window_minutes: int = Field(default=35, ge=0, le=120)
    life_meal_duration_minutes: int = Field(default=30, ge=10, le=90)
    life_meal_duration_variation_minutes: int = Field(default=10, ge=0, le=30)
    life_sleep_time: time = time(0)
    life_wake_time: time = time(7)
    life_sleep_window_minutes: int = Field(default=25, ge=0, le=90)
    life_focus_days_per_week: int = Field(default=3, ge=0, le=7)
    life_focus_duration_minutes: int = Field(default=120, ge=0, le=240)


try:
    get_driver()
except ValueError:
    # Isolated tests can import the pure scheduling functions before NoneBot starts.
    schedule_config = LifeScheduleConfig()
else:
    schedule_config = get_plugin_config(LifeScheduleConfig)


class PersonalPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    activity: str = Field(min_length=1, max_length=38)
    starts_at: datetime
    duration_minutes: int = Field(ge=15, le=120)


@dataclass(frozen=True)
class Activity:
    name: str
    start: datetime
    end: datetime


def _open_plans() -> sqlite3.Connection:
    _PLANS.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(_PLANS)
    db.execute("""CREATE TABLE IF NOT EXISTS plans (
        persona TEXT, day TEXT, name TEXT, start TEXT, end TEXT, request_id TEXT,
        PRIMARY KEY (persona, day)
    )""")
    return db


def personal_plans(persona_id: str, now: datetime) -> tuple[Activity, ...]:
    with closing(_open_plans()) as db:
        return tuple(
            Activity(name, datetime.fromisoformat(start), datetime.fromisoformat(end))
            for name, start, end in db.execute(
                "SELECT name, start, end FROM plans "
                "WHERE persona=? AND day BETWEEN ? AND ?",
                (
                    persona_id,
                    now.date().isoformat(),
                    (now.date() + timedelta(days=1)).isoformat(),
                ),
            )
        )


def personal_plan_records(
    persona_id: str, now: datetime
) -> tuple[tuple[str, Activity], ...]:
    """Return stable plan IDs for replaying Muse writes after a restart."""
    with closing(_open_plans()) as db:
        return tuple(
            (
                request_id,
                Activity(
                    name, datetime.fromisoformat(start), datetime.fromisoformat(end)
                ),
            )
            for request_id, name, start, end in db.execute(
                "SELECT request_id, name, start, end FROM plans "
                "WHERE persona=? AND day BETWEEN ? AND ?",
                (
                    persona_id,
                    (now.date() - timedelta(days=1)).isoformat(),
                    (now.date() + timedelta(days=1)).isoformat(),
                ),
            )
        )


def find_personal_plan(persona_id: str, request_id: str) -> Activity | None:
    with closing(_open_plans()) as db:
        row = db.execute(
            "SELECT name, start, end FROM plans WHERE persona=? AND request_id=?",
            (persona_id, request_id),
        ).fetchone()
    return (
        Activity(row[0], datetime.fromisoformat(row[1]), datetime.fromisoformat(row[2]))
        if row
        else None
    )


def reserve_personal_plan(
    persona_id: str,
    now: datetime,
    proposal: PersonalPlan,
    request_id: str,
    reserved_times: tuple[datetime, ...],
) -> Activity | None:
    """检查角色日程和已确认的约聊，以请求 ID 保存可重试的本地安排。"""
    start = proposal.starts_at
    if start.tzinfo is None:
        start = start.replace(tzinfo=now.tzinfo)
    start = start.astimezone(now.tzinfo).replace(second=0, microsecond=0)
    end = start + timedelta(minutes=proposal.duration_minutes)
    if not (
        now < start
        and now.date() <= start.date() <= now.date() + timedelta(days=1)
        and start.date() == end.date()
        and time(7) <= start.time() < end.time() <= time(23)
    ):
        return None
    if any(
        busy_reason(persona_id, start + timedelta(minutes=i))
        for i in range(proposal.duration_minutes)
    ):
        return None
    if any(start <= when < end for when in reserved_times):
        return None
    # 可能已有同一请求的落库记录，读取实际保存的时间和活动名称。
    with closing(_open_plans()) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO plans VALUES (?, ?, ?, ?, ?, ?)",
            (
                persona_id,
                start.date().isoformat(),
                proposal.activity,
                start.isoformat(),
                end.isoformat(),
                request_id,
            ),
        )
        row = db.execute(
            "SELECT name, start, end FROM plans WHERE persona=? AND day=? "
            "AND request_id=?",
            (persona_id, start.date().isoformat(), request_id),
        ).fetchone()
    return (
        Activity(row[0], datetime.fromisoformat(row[1]), datetime.fromisoformat(row[2]))
        if row
        else None
    )


@dataclass(frozen=True)
class Meal:
    name: str
    dish: str
    ordered: datetime
    expected: datetime
    arrived: datetime
    finished: datetime

    def status(self, now: datetime) -> str:
        if not self.dish:
            return f"今天{self.name}没什么胃口，决定先不吃。"
        if now < self.ordered:
            return (
                f"今天{self.name}已经决定吃{self.dish}，打算{self.ordered:%H:%M}点餐。"
            )
        if now < self.arrived:
            late = (
                "预计时间已过，外卖还在路上" if now >= self.expected else "正在等外卖"
            )
            return f"{self.name}{self.ordered:%H:%M}点的{self.dish}，{late}。"
        if now < self.finished:
            return f"{self.name}的{self.dish}{self.arrived:%H:%M}到了，正在吃。"
        return f"{self.name}吃的{self.dish}，大约{self.finished:%H:%M}吃完。"


def _daily_rng(persona_id: str, day: date, kind: str) -> Random:
    digest = hashlib.sha256(f"{persona_id}:{day.isoformat()}:{kind}".encode()).digest()
    return Random(int.from_bytes(digest))


def meals_for(persona_id: str, now: datetime) -> tuple[Meal, ...]:
    """Rebuild the same three meals for a persona day after any restart."""
    settings = schedule_config
    meals = []
    centers = (
        ("早饭", settings.life_breakfast_time, _BREAKFASTS),
        ("午饭", settings.life_lunch_time, _MENUS),
        ("晚饭", settings.life_dinner_time, _MENUS),
    )
    for name, center_time, menu in centers:
        rng = _daily_rng(persona_id, now.date(), name)
        center = datetime.combine(now.date(), center_time, now.tzinfo)
        arrived = center + timedelta(
            minutes=rng.randint(
                -settings.life_meal_window_minutes, settings.life_meal_window_minutes
            )
        )
        lead = rng.randint(20, 45)
        ordered = arrived - timedelta(minutes=lead)
        expected = ordered + timedelta(minutes=30)
        duration = max(
            10,
            settings.life_meal_duration_minutes
            + rng.randint(
                -settings.life_meal_duration_variation_minutes,
                settings.life_meal_duration_variation_minutes,
            ),
        )
        finished = arrived + timedelta(minutes=duration)
        meals.append(Meal(name, rng.choice(menu), ordered, expected, arrived, finished))
    return tuple(meals)


def sleep_window(persona_id: str, wake_day: date, zone: tzinfo | None) -> Activity:
    """One nightly interval, keyed by the date on which Xiaoli wakes."""
    settings = schedule_config
    rng = _daily_rng(persona_id, wake_day, "睡觉")
    start = datetime.combine(wake_day, settings.life_sleep_time, zone)
    end = datetime.combine(wake_day, settings.life_wake_time, zone)
    if start >= end:
        start -= timedelta(days=1)
    jitter = settings.life_sleep_window_minutes
    start += timedelta(minutes=rng.randint(-jitter, jitter))
    end += timedelta(minutes=rng.randint(-jitter, jitter))
    return Activity("睡觉", start, end)


def sleeping_until(persona_id: str, now: datetime) -> datetime | None:
    if not schedule_config.life_sleep_enabled:
        return None
    for day in (now.date(), now.date() + timedelta(days=1)):
        window = sleep_window(persona_id, day, now.tzinfo)
        if window.start <= now < window.end:
            return window.end
    return None


@lru_cache(maxsize=128)
def _weekly_focus_starts(persona_id: str, monday: date) -> dict[int, timedelta]:
    rng = Random(f"{persona_id}:{monday.isoformat()}")
    days = rng.sample(range(_DAYS_PER_WEEK), schedule_config.life_focus_days_per_week)
    return {day: timedelta(minutes=rng.choice(_FOCUS_STARTS)) for day in days}


def busy_focus_end(persona_id: str, now: datetime) -> datetime | None:
    window = focus_window(persona_id, now)
    return (
        window.end if window is not None and window.start <= now < window.end else None
    )


def focus_window(persona_id: str, now: datetime) -> Activity | None:
    weekday = now.weekday()
    monday = now.date() - timedelta(days=weekday)
    offset = _weekly_focus_starts(persona_id, monday).get(weekday)
    if offset is None:
        return None
    start = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo) + offset
    return Activity(
        "忙手头的事",
        start,
        start + timedelta(minutes=schedule_config.life_focus_duration_minutes),
    )


def busy_reason(
    persona_id: str, now: datetime, plans: tuple[Activity, ...] = ()
) -> str:
    if sleeping_until(persona_id, now):
        return "在睡觉"
    if busy_focus_end(persona_id, now):
        return "在忙手头的事"
    if any(
        meal.dish and meal.arrived <= now < meal.finished
        for meal in meals_for(persona_id, now)
    ):
        return "在吃饭"
    if personal_project_time(now):
        return "在弄自己的项目"
    for plan in plans:
        if plan.start <= now < plan.end:
            return f"在{plan.name}"
    return ""


def next_free_time(
    persona_id: str, now: datetime, plans: tuple[Activity, ...] = ()
) -> datetime:
    candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    while busy_reason(persona_id, candidate, plans):
        candidate += timedelta(minutes=1)
    return candidate


def meal_context(persona_id: str, now: datetime) -> str:
    return "".join(meal.status(now) for meal in meals_for(persona_id, now))
