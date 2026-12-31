CREATE INDEX idx_assistant_completed_request
    ON assistant_conversation_entries(json_extract(entry_json, '$.message.metadata.replay_key'))
    WHERE json_valid(entry_json) AND json_extract(entry_json, '$.message.metadata.replay_key') IS NOT NULL;
