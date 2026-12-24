-- A user's API key or sign-in for each AI provider
CREATE TABLE ai_connections (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    auth_type TEXT NOT NULL CHECK (auth_type IN ('api_key', 'oauth')),
    -- encrypted: the key itself, or the sign-in's tokens as JSON
    credential_encrypted TEXT NOT NULL,
    needs_login BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, provider)
);

INSERT INTO ai_connections (user_id, provider, auth_type, credential_encrypted)
SELECT user_id, 'opencode-go', 'api_key', api_key_encrypted
FROM user_ai_settings WHERE api_key_encrypted IS NOT NULL;

ALTER TABLE user_ai_settings DROP COLUMN api_key_encrypted;
-- NULL means the server default, OpenCode Go
ALTER TABLE user_ai_settings ADD COLUMN classifier_provider TEXT;
ALTER TABLE user_ai_settings ADD COLUMN chat_provider TEXT;
ALTER TABLE user_ai_settings ADD COLUMN second_opinion BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE user_ai_settings ADD COLUMN topics_everywhere BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE ai_usage ADD COLUMN provider TEXT NOT NULL DEFAULT 'opencode-go';
