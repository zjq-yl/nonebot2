"""Remove raw chat records while preserving learned memories and profiles."""

from .connection import mysql_pool

_INVALID_TYPE = "Invalid conversation type"


async def purge_conversation(
    self_id: str, message_type: str, target_id: str
) -> tuple[int, int] | None:
    target_column = "group_id" if message_type == "group" else "user_id"
    message_table = "group_messages" if message_type == "group" else "private_messages"
    if message_type not in {"group", "private"}:
        raise ValueError(_INVALID_TYPE)
    attachment_column = (
        "group_message_id" if message_type == "group" else "private_message_id"
    )
    values = {"self_id": self_id, "message_type": message_type, "target_id": target_id}
    async with mysql_pool.transaction():
        row = await mysql_pool.fetch_one(
            f"SELECT id FROM conversations WHERE self_id=:self_id "
            f"AND message_type=:message_type AND {target_column}=:target_id FOR UPDATE",
            values=values,
        )
        if row is None:
            return None
        conversation_id = int(row["id"])
        scope = {"conversation_id": conversation_id, "self_id": self_id}
        count = int(
            await mysql_pool.fetch_val(
                f"SELECT COUNT(*) FROM {message_table} "
                "WHERE conversation_id=:conversation_id",
                values=scope,
            )
        )

        # Source links contain message IDs and must go; learned content remains.
        await mysql_pool.execute(
            "DELETE FROM profile_observation_sources "
            "WHERE conversation_id=:conversation_id",
            values=scope,
        )
        await mysql_pool.execute(
            "DELETE FROM memory_sources WHERE conversation_id=:conversation_id",
            values=scope,
        )
        await mysql_pool.execute(
            "UPDATE conversation_summaries "
            "SET last_private_message_id=NULL, last_group_message_id=NULL "
            "WHERE conversation_id=:conversation_id",
            values=scope,
        )
        await mysql_pool.execute(
            f"DELETE a FROM attachments a JOIN {message_table} m "
            f"ON a.{attachment_column}=m.id "
            "WHERE m.conversation_id=:conversation_id",
            values=scope,
        )
        await mysql_pool.execute(
            f"DELETE FROM {message_table} WHERE conversation_id=:conversation_id",
            values=scope,
        )
        # Retain the conversation ID so a partial Chroma cleanup can be retried.
    return conversation_id, count
