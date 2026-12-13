"""Advance deterministic role activities through Muse's event lifecycle."""

from __future__ import annotations

from datetime import datetime, timedelta

from ..memory.agent import persist_life_event  # noqa: TID252
from ..memory.muse_life import LifeEvent, MuseLifeClient  # noqa: TID252
from ..memory.persona_memory import BEIJING_TIME  # noqa: TID252
from .life_routine import (
    Activity,
    Meal,
    meals_for,
    personal_plan_records,
    schedule_config,
    sleep_window,
)


def _stages(event: LifeEvent, now: datetime) -> tuple[LifeEvent, ...]:
    start = event.planned_start
    end = event.planned_end
    if start is None or end is None:
        raise ValueError("日程事件需要计划时间")
    stages = [event]
    if now >= start:
        action = "睡觉" if event.kind == "sleep" else event.title
        stages.append(
            event.model_copy(
                update={
                    "state": "ongoing",
                    "actual_start": start,
                    "content": (
                        f"{start:%m月%d日 %H:%M}开始{action}，预计{end:%H:%M}结束。"
                    ),
                }
            )
        )
    if now >= end:
        duration = int((end - start).total_seconds() // 60)
        outcome = (
            f"{end:%m月%d日 %H:%M}醒来，睡了{duration}分钟。"
            if event.kind == "sleep"
            else (
                f"{start:%m月%d日 %H:%M}至{end:%H:%M}"
                f"{event.title}，持续{duration}分钟。"
            )
        )
        stages.append(
            event.model_copy(
                update={
                    "state": "done",
                    "actual_start": start,
                    "actual_end": end,
                    "content": outcome,
                }
            )
        )
    return tuple(stages)


def _meal_event(meal: Meal) -> LifeEvent:
    return LifeEvent(
        title=f"{meal.name}：{meal.dish}",
        content=(
            f"计划{meal.ordered:%H:%M}点餐，{meal.arrived:%H:%M}开始吃"
            f"{meal.dish}，预计{meal.finished:%H:%M}结束。"
        ),
        kind="meal",
        state="planned",
        on_date=meal.arrived.date(),
        planned_start=meal.arrived,
        planned_end=meal.finished,
        source="routine",
        visibility="public",
    )


def _sleep_event(persona_id: str, wake_day: datetime) -> LifeEvent:
    window = sleep_window(persona_id, wake_day.date(), wake_day.tzinfo)
    return LifeEvent(
        title="睡觉",
        content=f"计划{window.start:%m月%d日 %H:%M}睡到{window.end:%m月%d日 %H:%M}。",
        kind="sleep",
        state="planned",
        on_date=window.start.date(),
        planned_start=window.start,
        planned_end=window.end,
        source="routine",
        visibility="public",
    )


def _personal_event(activity: Activity) -> LifeEvent:
    return LifeEvent(
        title=activity.name,
        content=(
            f"计划{activity.start:%m月%d日 %H:%M}至"
            f"{activity.end:%H:%M}做{activity.name}。"
        ),
        kind="other",
        state="planned",
        on_date=activity.start.date(),
        planned_start=activity.start,
        planned_end=activity.end,
        source="autonomous",
        visibility="trusted",
    )


async def sync_personal_event(
    muse: MuseLifeClient,
    persona_id: str,
    event_id: str,
    activity: Activity,
    now: datetime,
) -> None:
    for stage in _stages(_personal_event(activity), now.astimezone(BEIJING_TIME)):
        await persist_life_event(muse, persona_id, event_id, stage)


async def sync_mentioned_meal(
    muse: MuseLifeClient, persona_id: str, sent_at: datetime, text: str
) -> bool:
    """Confirm a meal claim against the bot's dated routine before saving it."""
    local = sent_at.astimezone(BEIJING_TIME)
    now = datetime.now(BEIJING_TIME)
    for number, meal in enumerate(meals_for(persona_id, local), start=1):
        if not meal.dish or meal.dish not in text:
            continue
        event_id = f"meal-{local.date().isoformat()}-{number}"
        for stage in _stages(_meal_event(meal), now):
            await persist_life_event(muse, persona_id, event_id, stage)
        return True
    return False


async def sync_routine_events(
    muse: MuseLifeClient, persona_id: str, now: datetime
) -> None:
    """Reconstruct missed transitions after a restart without changing event IDs."""
    local = now.astimezone(BEIJING_TIME)
    for day in (local.date() - timedelta(days=1), local.date()):
        day_clock = local.replace(year=day.year, month=day.month, day=day.day)
        for number, meal in enumerate(meals_for(persona_id, day_clock), start=1):
            if not meal.dish:
                continue
            event_id = f"meal-{day.isoformat()}-{number}"
            for stage in _stages(_meal_event(meal), local):
                await persist_life_event(muse, persona_id, event_id, stage)
    if schedule_config.life_sleep_enabled:
        for offset in (0, 1):
            wake_day = local + timedelta(days=offset)
            event_id = f"sleep-{wake_day.date().isoformat()}"
            for stage in _stages(_sleep_event(persona_id, wake_day), local):
                await persist_life_event(muse, persona_id, event_id, stage)
    for event_id, activity in personal_plan_records(persona_id, local):
        await sync_personal_event(muse, persona_id, event_id, activity, local)
