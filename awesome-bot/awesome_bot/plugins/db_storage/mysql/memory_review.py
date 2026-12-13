"""Incremental, conversation-scoped inputs and evidence-linked memory review writes."""

from dataclasses import dataclass
from typing import Literal

from awesome_bot.plugins.db_storage.schemas import ConversationScope

from .connection import mysql_pool

MessageType = Literal["private", "group"]


@dataclass(frozen=True)
class ReviewConversation:
    id: int
    self_id: str
    message_type: MessageType
    user_id: str | None
    group_id: str | None
    summary: str
    last_id: int


@dataclass(frozen=True)
class ReviewWrite:
    last_id: int
    summary: str
    observations: list[tuple[str, str, set[int]]]
    profile_summary: str
    identities: list[tuple[str, str]]


async def conversations() -> list[ReviewConversation]:
    rows = await mysql_pool.fetch_all(
        """
        SELECT c.id, c.self_id, c.message_type, c.user_id, c.group_id,
               COALESCE(s.summary, '') AS summary,
               COALESCE(s.last_private_message_id,
                        s.last_group_message_id, 0) AS last_id
        FROM conversations AS c
        LEFT JOIN conversation_summaries AS s ON s.conversation_id = c.id
        ORDER BY c.id
        """
    )
    return [ReviewConversation(**dict(row)) for row in rows]


async def messages(
    conversation: ReviewConversation, after_id: int, limit: int = 60
) -> list[dict]:
    table = (
        "private_messages"
        if conversation.message_type == "private"
        else "group_messages"
    )
    anonymous = "NULL AS anonymous" if table == "private_messages" else "anonymous"
    rows = await mysql_pool.fetch_all(
        f"""
        SELECT id, message_id, user_id, direction, text_content, `time`,
               message, sender, reply_to_message_id, {anonymous}
        FROM {table}
        WHERE conversation_id = :conversation_id AND self_id = :self_id
          AND id > :after_id AND recalled_at IS NULL
        ORDER BY id LIMIT :limit
        """,
        {
            "conversation_id": conversation.id,
            "self_id": conversation.self_id,
            "after_id": after_id,
            "limit": limit,
        },
    )
    return [dict(row) for row in rows]


async def profile(self_id: str, user_id: str) -> str:
    row = await mysql_pool.fetch_one(
        """
        SELECT summary FROM user_profiles
        WHERE self_id = :self_id AND user_id = :user_id
          AND usage_scope = 'private_only'
        """,
        {"self_id": self_id, "user_id": user_id},
    )
    return str(row["summary"]) if row else ""


async def read_summary(scope: ConversationScope) -> str:
    row = await mysql_pool.fetch_one(
        """
        SELECT s.summary FROM conversation_summaries AS s
        JOIN conversations AS c ON c.id = s.conversation_id
        WHERE c.id = :conversation_id AND c.self_id = :self_id
          AND c.message_type = :message_type
        """,
        scope.model_dump(),
    )
    return str(row["summary"]) if row else ""


async def read_group_summary(self_id: str, group_id: str) -> str:
    row = await mysql_pool.fetch_one(
        """
        SELECT s.summary FROM conversations AS c
        JOIN conversation_summaries AS s ON s.conversation_id = c.id
        WHERE c.self_id = :self_id AND c.message_type = 'group'
          AND c.group_id = :group_id
        """,
        {"self_id": self_id, "group_id": group_id},
    )
    return str(row["summary"]) if row else ""


async def purge_summarized_group(conversation: ReviewConversation) -> int:
    """Delete only group rows already covered by a durable summary."""
    if conversation.message_type != "group":
        raise ValueError("只能清理已总结的群聊")
    async with mysql_pool.transaction():
        owner = await mysql_pool.fetch_val(
            """
            SELECT id FROM conversations
            WHERE id = :id AND self_id = :self_id AND message_type = 'group'
              AND group_id = :group_id FOR UPDATE
            """,
            {
                "id": conversation.id,
                "self_id": conversation.self_id,
                "group_id": conversation.group_id,
            },
        )
        if owner is None:
            return 0
        boundary = await mysql_pool.fetch_val(
            """
            SELECT last_group_message_id FROM conversation_summaries
            WHERE conversation_id = :conversation_id AND TRIM(summary) <> ''
            FOR UPDATE
            """,
            {"conversation_id": conversation.id},
        )
        if boundary is None:
            return 0
        values = {"conversation_id": conversation.id, "boundary": int(boundary)}
        count = int(
            await mysql_pool.fetch_val(
                """
                SELECT COUNT(*) FROM group_messages
                WHERE conversation_id = :conversation_id AND id <= :boundary
                """,
                values,
            )
            or 0
        )
        # 摘要继续保留，解除它对原始消息的外键后再删来源关联。
        await mysql_pool.execute(
            """
            UPDATE conversation_summaries SET last_group_message_id = NULL
            WHERE conversation_id = :conversation_id
            """,
            {"conversation_id": conversation.id},
        )
        await mysql_pool.execute(
            """
            DELETE s FROM profile_observation_sources AS s
            JOIN group_messages AS m ON m.id = s.group_message_id
            WHERE m.conversation_id = :conversation_id AND m.id <= :boundary
            """,
            values,
        )
        await mysql_pool.execute(
            """
            DELETE s FROM memory_sources AS s
            JOIN group_messages AS m ON m.id = s.group_message_id
            WHERE m.conversation_id = :conversation_id AND m.id <= :boundary
            """,
            values,
        )
        await mysql_pool.execute(
            """
            DELETE a FROM attachments AS a
            JOIN group_messages AS m ON m.id = a.group_message_id
            WHERE m.conversation_id = :conversation_id AND m.id <= :boundary
            """,
            values,
        )
        await mysql_pool.execute(
            """
            DELETE FROM group_messages
            WHERE conversation_id = :conversation_id AND id <= :boundary
            """,
            values,
        )
    return count


async def remaining_group_message_ids(conversation_id: int) -> set[int]:
    rows = await mysql_pool.fetch_all(
        "SELECT id FROM group_messages WHERE conversation_id = :conversation_id",
        {"conversation_id": conversation_id},
    )
    return {int(row["id"]) for row in rows}


async def save_review(  # noqa: C901 - one transaction validates and writes a review
    conversation: ReviewConversation,
    write: ReviewWrite,
) -> bool:
    """Commit the cursor only with its summary and supported observations."""
    table = (
        "private_messages"
        if conversation.message_type == "private"
        else "group_messages"
    )
    boundary = (
        "last_private_message_id"
        if conversation.message_type == "private"
        else "last_group_message_id"
    )
    async with mysql_pool.transaction():
        owner = await mysql_pool.fetch_val(
            """
            SELECT id FROM conversations WHERE id = :id AND self_id = :self_id
              AND message_type = :message_type FOR UPDATE
            """,
            {
                "id": conversation.id,
                "self_id": conversation.self_id,
                "message_type": conversation.message_type,
            },
        )
        if owner is None:
            return False
        current = await mysql_pool.fetch_val(
            f"SELECT {boundary} FROM conversation_summaries "
            "WHERE conversation_id = :id",
            {"id": conversation.id},
        )
        if current is not None and int(current) >= write.last_id:
            return False
        valid = await mysql_pool.fetch_val(
            f"""
            SELECT id FROM {table} WHERE id = :id
              AND conversation_id = :conversation_id AND recalled_at IS NULL
            """,
            {"id": write.last_id, "conversation_id": conversation.id},
        )
        if valid is None:
            return False
        for user_id, nickname in write.identities:
            await mysql_pool.execute(
                """
                INSERT INTO users (user_id, nickname)
                VALUES (:user_id, :nickname)
                ON DUPLICATE KEY UPDATE nickname = :nickname
                """,
                {"user_id": user_id, "nickname": nickname},
            )
        saved: dict[str, list[int]] = {}
        for user_id, description, source_ids in write.observations:
            if not source_ids:
                continue
            source_names = {
                f"source_{i}": value for i, value in enumerate(sorted(source_ids))
            }
            placeholders = ", ".join(f":{key}" for key in source_names)
            rows = await mysql_pool.fetch_all(
                f"""
                SELECT id FROM {table} WHERE conversation_id = :conversation_id
                  AND user_id = :user_id AND direction = 'incoming'
                  AND recalled_at IS NULL AND id IN ({placeholders})
                """,
                {
                    "conversation_id": conversation.id,
                    "user_id": user_id,
                    **source_names,
                },
            )
            if {int(row["id"]) for row in rows} != source_ids:
                continue
            existing = await mysql_pool.fetch_val(
                """
                SELECT id FROM profile_observations
                WHERE conversation_id = :conversation_id AND user_id = :user_id
                  AND description = :description AND status = 'active'
                LIMIT 1
                """,
                {
                    "conversation_id": conversation.id,
                    "user_id": user_id,
                    "description": description,
                },
            )
            if existing is None:
                await mysql_pool.execute(
                    "INSERT INTO users (user_id) VALUES (:user_id) "
                    "ON DUPLICATE KEY UPDATE user_id = user_id",
                    {"user_id": user_id},
                )
                existing = await mysql_pool.execute(
                    """
                    INSERT INTO profile_observations
                        (conversation_id, user_id, description, usage_scope)
                    VALUES (:conversation_id, :user_id, :description, :usage_scope)
                    """,
                    {
                        "conversation_id": conversation.id,
                        "user_id": user_id,
                        "description": description,
                        "usage_scope": (
                            "private_only"
                            if conversation.message_type == "private"
                            else "source_only"
                        ),
                    },
                )
            source_column = (
                "private_message_id"
                if conversation.message_type == "private"
                else "group_message_id"
            )
            for source_id in source_ids:
                await mysql_pool.execute(
                    f"""
                    INSERT IGNORE INTO profile_observation_sources
                        (observation_id, conversation_id, {source_column})
                    VALUES (:observation_id, :conversation_id, :source_id)
                    """,
                    {
                        "observation_id": existing,
                        "conversation_id": conversation.id,
                        "source_id": source_id,
                    },
                )
            saved.setdefault(user_id, []).append(int(existing))
        if (
            conversation.message_type == "private"
            and conversation.user_id
            and write.profile_summary
            and saved.get(conversation.user_id)
        ):
            await mysql_pool.execute(
                """
                INSERT INTO user_profiles (self_id, user_id, summary, usage_scope)
                VALUES (:self_id, :user_id, :summary, 'private_only')
                ON DUPLICATE KEY UPDATE summary = :summary,
                    revision = revision + 1
                """,
                {
                    "self_id": conversation.self_id,
                    "user_id": conversation.user_id,
                    "summary": write.profile_summary,
                },
            )
            profile_id = await mysql_pool.fetch_val(
                "SELECT id FROM user_profiles "
                "WHERE self_id = :self_id AND user_id = :user_id",
                {"self_id": conversation.self_id, "user_id": conversation.user_id},
            )
            for observation_id in saved[conversation.user_id]:
                await mysql_pool.execute(
                    """
                    INSERT IGNORE INTO user_profile_sources
                        (profile_id, observation_id, user_id)
                    VALUES (:profile_id, :observation_id, :user_id)
                    """,
                    {
                        "profile_id": profile_id,
                        "observation_id": observation_id,
                        "user_id": conversation.user_id,
                    },
                )
        await mysql_pool.execute(
            f"""
            INSERT INTO conversation_summaries
                (conversation_id, summary, {boundary})
            VALUES (:conversation_id, :summary, :last_id)
            ON DUPLICATE KEY UPDATE summary = :summary,
                {boundary} = :last_id, revision = revision + 1
            """,
            {
                "conversation_id": conversation.id,
                "summary": write.summary,
                "last_id": write.last_id,
            },
        )
    return True
