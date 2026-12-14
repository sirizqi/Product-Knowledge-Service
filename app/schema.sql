CREATE TABLE IF NOT EXISTS conversations (
    id uuid PRIMARY KEY,
    owner_id text NOT NULL,
    title text NOT NULL,
    opencode_session_id text,
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE conversations ADD COLUMN IF NOT EXISTS owner_role text NOT NULL DEFAULT 'user'
    CHECK (owner_role IN ('user', 'admin'));
ALTER TABLE conversations
    ADD COLUMN IF NOT EXISTS pinned_at timestamptz,
    ADD COLUMN IF NOT EXISTS deleted_at timestamptz;

CREATE TABLE IF NOT EXISTS conversation_harness_sessions (
    id text PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS conversation_harness_sessions_by_conversation
    ON conversation_harness_sessions (conversation_id);
INSERT INTO conversation_harness_sessions (id, conversation_id)
    SELECT opencode_session_id, id FROM conversations WHERE opencode_session_id IS NOT NULL
    ON CONFLICT (id) DO NOTHING;

CREATE INDEX IF NOT EXISTS conversations_owner_created
    ON conversations (owner_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS active_conversations_owner_pinned
    ON conversations (owner_role, owner_id, pinned_at DESC NULLS LAST, created_at DESC, id DESC)
    WHERE deleted_at IS NULL;

CREATE TABLE IF NOT EXISTS turns (
    id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations (id),
    question text NOT NULL,
    answer text,
    sources text[] NOT NULL DEFAULT '{}',
    status text NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'completed', 'failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);

CREATE INDEX IF NOT EXISTS turns_conversation_created
    ON turns (conversation_id, created_at DESC, id DESC);

CREATE UNIQUE INDEX IF NOT EXISTS one_running_turn_per_conversation
    ON turns (conversation_id) WHERE status = 'running';

ALTER TABLE turns
    ADD COLUMN IF NOT EXISTS pinned_at timestamptz,
    ADD COLUMN IF NOT EXISTS deleted_at timestamptz,
    ADD COLUMN IF NOT EXISTS failure_code text,
    ADD COLUMN IF NOT EXISTS retry_at timestamptz,
    ADD COLUMN IF NOT EXISTS model text,
    ADD COLUMN IF NOT EXISTS reply_type text CHECK (
        reply_type IN ('answer', 'clarification', 'unverified', 'greeting', 'out_of_scope')
    );

CREATE TABLE IF NOT EXISTS chat_access_tokens (
    user_id text PRIMARY KEY,
    token_hash bytea UNIQUE
);
ALTER TABLE chat_access_tokens ADD COLUMN IF NOT EXISTS bearer_expires_at timestamptz NOT NULL DEFAULT (now() + interval '7 days');

CREATE TABLE IF NOT EXISTS app_users (
    user_id text PRIMARY KEY,
    name text,
    email text,
    password_hash text,
    deleted_at timestamptz
);

ALTER TABLE app_users
    ADD COLUMN IF NOT EXISTS deleted_at timestamptz,
    ALTER COLUMN name DROP NOT NULL,
    ALTER COLUMN email DROP NOT NULL,
    ALTER COLUMN password_hash DROP NOT NULL,
    DROP CONSTRAINT IF EXISTS app_users_email_key;

CREATE UNIQUE INDEX IF NOT EXISTS app_users_active_email ON app_users (email)
    WHERE deleted_at IS NULL;

CREATE TABLE IF NOT EXISTS user_login_tokens (
    token_hash bytea PRIMARY KEY,
    user_id text NOT NULL REFERENCES app_users (user_id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);
ALTER TABLE user_login_tokens ADD COLUMN IF NOT EXISTS login_method text NOT NULL DEFAULT 'password';

CREATE INDEX IF NOT EXISTS user_login_tokens_by_user ON user_login_tokens (user_id);

CREATE TABLE IF NOT EXISTS admin_login_tokens (
    token_hash bytea PRIMARY KEY,
    expires_at timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS admin_login_tokens_expiry ON admin_login_tokens (expires_at);

CREATE TABLE IF NOT EXISTS activity_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_role text NOT NULL CHECK (actor_role IN ('user', 'admin')),
    user_id text,
    target_user_id text,
    action text NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    conversation_id uuid,
    turn_id uuid,
    model text,
    failure_code text,
    latency_ms integer,
    UNIQUE (conversation_id, turn_id, action)
);

CREATE INDEX IF NOT EXISTS activity_events_recent
    ON activity_events (occurred_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS activity_events_by_user
    ON activity_events (user_id, occurred_at DESC, id DESC) WHERE actor_role = 'user';
CREATE INDEX IF NOT EXISTS activity_events_user_action
    ON activity_events (user_id, action, occurred_at DESC) WHERE actor_role = 'user';

CREATE TABLE IF NOT EXISTS activity_presence (
    actor_role text NOT NULL,
    user_id text NOT NULL,
    last_active_at timestamptz NOT NULL,
    PRIMARY KEY (actor_role, user_id)
);

CREATE TABLE IF NOT EXISTS core_mcp_overrides (
    name text PRIMARY KEY,
    encrypted_config bytea NOT NULL
);
CREATE TABLE IF NOT EXISTS core_mcp_credentials (
    id uuid PRIMARY KEY,
    platform text NOT NULL CHECK (platform IN ('outline', 'azure_devops')),
    fingerprint bytea NOT NULL,
    encrypted_token bytea NOT NULL,
    UNIQUE (platform, fingerprint)
);
ALTER TABLE core_mcp_overrides ADD COLUMN IF NOT EXISTS credential_id uuid REFERENCES core_mcp_credentials(id);
CREATE INDEX IF NOT EXISTS core_mcp_overrides_credential ON core_mcp_overrides (credential_id);

CREATE TABLE IF NOT EXISTS app_branding (
    singleton boolean PRIMARY KEY CHECK (singleton),
    name text NOT NULL,
    icon_url text
);
ALTER TABLE app_branding ADD COLUMN IF NOT EXISTS browser_title text;
ALTER TABLE app_branding ADD COLUMN IF NOT EXISTS favicon_url text;
ALTER TABLE app_branding ADD COLUMN IF NOT EXISTS sidebar_title text;
ALTER TABLE app_branding ADD COLUMN IF NOT EXISTS sidebar_description text;

CREATE TABLE IF NOT EXISTS app_ai_settings (
    singleton boolean PRIMARY KEY CHECK (singleton),
    model_selector text NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_router_profiles (
    provider_id text PRIMARY KEY,
    encrypted_config bytea NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_settings (
    agent_id text PRIMARY KEY,
    instructions text NOT NULL,
    updated_at timestamptz
);
ALTER TABLE agent_settings ADD COLUMN IF NOT EXISTS policy jsonb;

CREATE TABLE IF NOT EXISTS knowledge_documents (
    id uuid PRIMARY KEY,
    title text NOT NULL,
    url text NOT NULL,
    owner text NOT NULL,
    text text NOT NULL,
    updated_on date NOT NULL,
    indexed_at timestamptz NOT NULL DEFAULT statement_timestamp()
);

CREATE TABLE IF NOT EXISTS knowledge_chunks (
    document_id uuid NOT NULL REFERENCES knowledge_documents(id) ON DELETE CASCADE,
    position integer NOT NULL,
    content text NOT NULL,
    embedding real[] NOT NULL,
    PRIMARY KEY (document_id, position)
);

CREATE TABLE IF NOT EXISTS connector_checks (
    name text PRIMARY KEY,
    status text NOT NULL CHECK (status IN ('verified', 'failed')),
    checked_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    detail text
);

CREATE TABLE IF NOT EXISTS connector_platforms (
    id text PRIMARY KEY,
    position integer NOT NULL,
    definition jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_connectors (
    name text PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('builtin', 'mcp')),
    enabled boolean NOT NULL,
    encrypted_config bytea NOT NULL
);
