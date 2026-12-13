"""Shared clock, interval arithmetic, and persona activity timeline."""

import sqlite3
from datetime import datetime, time, timedelta

from openai.types.chat import ChatCompletionFunctionToolParam

from .life_appointments import scheduled_chat_times
from .life_routine import (
    Activity,
    busy_focus_end,
    focus_window,
    meals_for,
    personal_plans,
    schedule_config,
    sleep_window,
)
from .work_schedule import (
    HANDOFF_START,
    LUNCH_END,
    LUNCH_START,
    WORK_END,
    WORK_START,
    personal_project_time,
    weekday_focus,
    work_load,
)

TIME_TOOL_NAME = "get_life_time"
TIME_TOOL: ChatCompletionFunctionToolParam = {
    "type": "function",
    "function": {
        "name": TIME_TOOL_NAME,
        "description": (
            "读取最新北京时间、小黎当天睡眠、三餐、工作、安排与空闲时段；"
            "也可传入两个带时区的 ISO 时间来计算任意活动的时长。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "start_at": {
                    "type": "string",
                    "description": "可选，活动开始时间，带时区的 ISO 8601 格式",
                },
                "end_at": {
                    "type": "string",
                    "description": "可选，活动结束时间，带时区的 ISO 8601 格式",
                },
            },
            "additionalProperties": False,
        },
    },
}


def interval(
    name: str, start: datetime, end: datetime, now: datetime
) -> dict[str, object]:
    duration = int((end - start).total_seconds() // 60)
    elapsed = max(0, min(int((now - start).total_seconds() // 60), duration))
    return {
        "activity": name,
        "starts_at": start.isoformat(timespec="minutes"),
        "ends_at": end.isoformat(timespec="minutes"),
        "duration_minutes": duration,
        "elapsed_minutes": elapsed,
        "remaining_minutes": duration - elapsed,
        "state": "planned" if now < start else "active" if now < end else "done",
    }


def calculate_interval(start_at: str, end_at: str, now: datetime) -> dict[str, object]:
    start = datetime.fromisoformat(start_at)
    end = datetime.fromisoformat(end_at)
    if start.tzinfo is None or end.tzinfo is None or end < start:
        raise ValueError("起止时间必须带时区，结束不能早于开始")
    return interval("传入的时段", start, end, now)


def _meal_timeline(
    persona_id: str, now: datetime
) -> tuple[list[dict[str, object]], dict[str, object] | None]:
    meals: list[dict[str, object]] = []
    active = None
    for meal in meals_for(persona_id, now):
        if not meal.dish:
            meals.append({"meal": meal.name, "state": "not_eating"})
            continue
        if now < meal.ordered:
            state = "planned"
        elif now < meal.arrived:
            state = "waiting"
        elif now < meal.finished:
            state = "eating"
            active = interval(
                f"吃{meal.name}：{meal.dish}", meal.arrived, meal.finished, now
            )
        else:
            state = "done"
        meals.append(
            {
                "meal": meal.name,
                "dish": meal.dish,
                "state": state,
                "ordered_at": meal.ordered.isoformat(timespec="minutes"),
                "expected_at": meal.expected.isoformat(timespec="minutes"),
                "arrived_at": (
                    meal.arrived.isoformat(timespec="minutes")
                    if now >= meal.arrived
                    else None
                ),
                "finished_at": (
                    meal.finished.isoformat(timespec="minutes")
                    if now >= meal.finished
                    else None
                ),
                "planned_eating_minutes": int(
                    (meal.finished - meal.arrived).total_seconds() // 60
                ),
                "minutes_since_finished": (
                    int((now - meal.finished).total_seconds() // 60)
                    if state == "done"
                    else None
                ),
                "estimated_minutes_until_arrival": (
                    max(0, int((meal.arrived - now).total_seconds() // 60))
                    if state == "waiting"
                    else None
                ),
            }
        )
    return meals, active


def _work_interval(now: datetime, *, trusted: bool) -> dict[str, object] | None:
    focus = weekday_focus(now)
    if focus is None or not WORK_START <= now.time() < WORK_END:
        return None
    periods = (
        (WORK_START, LUNCH_START, "上午工作"),
        (LUNCH_START, LUNCH_END, "午休"),
        (LUNCH_END, HANDOFF_START, "下午工作"),
        (HANDOFF_START, WORK_END, "工作交接"),
    )
    for start_time, end_time, label in periods:
        if start_time <= now.time() < end_time:
            name = label
            if label != "午休" and work_load(now) == "空闲":
                name = "工作时间，手头没有公司任务"
            elif label != "午休" and trusted and work_load(now) == "项目工作":
                tasks = (focus.morning, focus.afternoon, f"整理{focus.title}的下一步")
                index = (
                    0
                    if start_time == WORK_START
                    else 1
                    if start_time == LUNCH_END
                    else 2
                )
                name = tasks[index]
            start = datetime.combine(now.date(), start_time, now.tzinfo)
            end = datetime.combine(now.date(), end_time, now.tzinfo)
            return interval(name, start, end, now)
    return None


def _sleep_activity(persona_id: str, now: datetime) -> dict[str, object] | None:
    if not schedule_config.life_sleep_enabled:
        return None
    for wake_day in (now.date(), now.date() + timedelta(days=1)):
        sleep = sleep_window(persona_id, wake_day, now.tzinfo)
        if sleep.start <= now < sleep.end:
            return interval("睡觉", sleep.start, sleep.end, now)
    return None


def _waiting_meal(persona_id: str, now: datetime) -> dict[str, object] | None:
    for meal in meals_for(persona_id, now):
        if meal.ordered <= now < meal.arrived:
            return interval(f"等{meal.name}", meal.ordered, meal.arrived, now)
    return None


def _current_activity(
    persona_id: str,
    now: datetime,
    *,
    trusted: bool,
    plans: tuple[Activity, ...],
    active_meal: dict[str, object] | None,
) -> dict[str, object] | None:
    if current := _sleep_activity(persona_id, now) or active_meal:
        return current
    for plan in plans:
        if plan.start <= now < plan.end:
            return interval(
                plan.name if trusted else "手头有事", plan.start, plan.end, now
            )
    if focus_end := busy_focus_end(persona_id, now):
        return interval(
            "忙手头的事",
            focus_end - timedelta(minutes=schedule_config.life_focus_duration_minutes),
            focus_end,
            now,
        )
    if personal_project_time(now):
        starts = {2: 20, 5: 15}
        start = now.replace(
            hour=starts.get(now.weekday(), 14), minute=0, second=0, microsecond=0
        )
        name = "弄自己的项目" if trusted else "手头有事"
        return interval(name, start, start + timedelta(hours=1), now)
    return _work_interval(now, trusted=trusted) or _waiting_meal(persona_id, now)


def _day_timeline(
    persona_id: str,
    now: datetime,
    *,
    trusted: bool,
    plans: tuple[Activity, ...],
) -> list[dict[str, object]]:
    start = datetime.combine(now.date(), time.min, now.tzinfo)
    end = start + timedelta(days=1)
    boundaries = {start, end}
    activities = [
        *plans,
    ]
    if schedule_config.life_sleep_enabled:
        activities.extend(
            (
                sleep_window(persona_id, now.date(), now.tzinfo),
                sleep_window(persona_id, now.date() + timedelta(days=1), now.tzinfo),
            )
        )
    if focus := focus_window(persona_id, now):
        activities.append(focus)
    for activity in activities:
        boundaries.update(
            (max(start, min(end, activity.start)), max(start, min(end, activity.end)))
        )
    for meal in meals_for(persona_id, now):
        boundaries.update((meal.ordered, meal.arrived, meal.finished))
    for hour, minute in (
        (9, 0),
        (12, 0),
        (13, 0),
        (14, 0),
        (15, 0),
        (17, 30),
        (18, 0),
        (20, 0),
        (21, 0),
    ):
        boundaries.add(start.replace(hour=hour, minute=minute))
    points = sorted(point for point in boundaries if start <= point <= end)
    periods: list[dict[str, object]] = []
    for left, right in zip(points, points[1:]):
        midpoint = left + (right - left) / 2
        _, active_meal = _meal_timeline(persona_id, midpoint)
        current = _current_activity(
            persona_id, midpoint, trusted=trusted, plans=plans, active_meal=active_meal
        )
        name = current["activity"] if current is not None else "空闲时间"
        if periods and periods[-1]["activity"] == name:
            periods[-1]["ends_at"] = right.isoformat(timespec="minutes")
            periods[-1]["duration_minutes"] = int(
                (
                    right - datetime.fromisoformat(str(periods[-1]["starts_at"]))
                ).total_seconds()
                // 60
            )
        else:
            periods.append(
                {
                    "activity": name,
                    "starts_at": left.isoformat(timespec="minutes"),
                    "ends_at": right.isoformat(timespec="minutes"),
                    "duration_minutes": int((right - left).total_seconds() // 60),
                }
            )
    for period in periods:
        period_end = datetime.fromisoformat(str(period["ends_at"]))
        period_start = datetime.fromisoformat(str(period["starts_at"]))
        period["time_position"] = (
            "past"
            if period_end <= now
            else "current"
            if period_start <= now
            else "future"
        )
    return periods


def life_time_snapshot(
    persona_id: str,
    now: datetime,
    *,
    trusted: bool,
    plans: tuple[Activity, ...] = (),
) -> dict[str, object]:
    """Use the same day in every chat without exposing private plan names."""
    visible_plans = plans if trusted else ()
    meals, active_meal = _meal_timeline(persona_id, now)
    current = _current_activity(
        persona_id, now, trusted=trusted, plans=visible_plans, active_meal=active_meal
    )
    return {
        "now": now.isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai",
        "current_activity": current,
        "day_timeline": _day_timeline(
            persona_id, now, trusted=trusted, plans=visible_plans
        ),
        "meals": meals,
        "personal_plans": [
            interval(plan.name, plan.start, plan.end, now) for plan in visible_plans
        ]
        if trusted
        else [],
    }


def current_life_time(
    persona_id: str, now: datetime, *, trusted: bool
) -> dict[str, object]:
    try:
        plans = personal_plans(persona_id, now) if trusted else ()
    except sqlite3.Error:
        plans = ()
    snapshot = life_time_snapshot(persona_id, now, trusted=trusted, plans=plans)
    if trusted:
        try:
            appointments = scheduled_chat_times(int(persona_id), now)
        except (sqlite3.Error, ValueError):
            appointments = ()
        snapshot["scheduled_chats"] = [
            {
                "activity": "约好的聊天",
                "starts_at": when.isoformat(timespec="minutes"),
                "duration_minutes": None,
            }
            for when in appointments
        ]
    return snapshot
