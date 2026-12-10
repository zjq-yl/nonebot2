-- Apply once to an existing MySQL database before using /delect on a chat
-- that has a conversation_summaries row. The summary content is retained;
-- its deleted message boundary becomes NULL.
ALTER TABLE conversation_summaries
    DROP CHECK ck_summary_boundary,
    ADD CONSTRAINT ck_summary_boundary CHECK (
        (last_private_message_id IS NOT NULL AND last_group_message_id IS NULL)
        OR (last_private_message_id IS NULL AND last_group_message_id IS NOT NULL)
        OR (last_private_message_id IS NULL AND last_group_message_id IS NULL)
    );
