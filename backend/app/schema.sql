-- WeCom Notify schema. Idempotent: safe to run on every start.
create extension if not exists pgcrypto;

create table if not exists app_user (
    id            uuid primary key default gen_random_uuid(),
    email         text unique not null,
    password_hash text not null,
    created_at    timestamptz not null default now()
);

create table if not exists user_session (
    token_hash  bytea primary key,                 -- sha256(cookie value)
    user_id     uuid not null references app_user(id) on delete cascade,
    expires_at  timestamptz not null,
    created_at  timestamptz not null default now()
);

create table if not exists tenant (
    id            uuid primary key default gen_random_uuid(),
    owner_user_id uuid not null references app_user(id) on delete cascade,
    name          text not null,
    created_at    timestamptz not null default now()
);

create table if not exists channel (
    id               uuid primary key,
    tenant_id        uuid not null references tenant(id) on delete cascade,
    kind             text not null,                -- wecom_app | wecom_webhook
    name             text not null,
    corpid           text,
    agent_id         text,
    app_name         text,
    secret_cipher    bytea,                        -- AES-256-GCM(nonce|ct|tag), AAD binds channel id
    webhook_cipher   bytea,                        -- webhook URL is a secret too
    key_version      smallint not null default 1,
    allow_userids    text[] not null default '{}', -- visible range read from agent/get
    allow_partyids   text[] not null default '{}',
    allow_tagids     text[] not null default '{}',
    status           text not null default 'active',  -- active | invalid | disabled
    error_code       text,
    last_verified_at timestamptz,
    created_at       timestamptz not null default now(),
    unique (tenant_id, corpid, agent_id)
);

create table if not exists api_key (
    id                  uuid primary key default gen_random_uuid(),
    tenant_id           uuid not null references tenant(id) on delete cascade,
    name                text not null,
    prefix              text not null,
    key_hash            bytea not null unique,     -- sha256(raw key)
    allowed_channel_ids uuid[],                    -- null = all channels
    rate_limit_per_min  int not null default 60,
    expires_at          timestamptz,               -- null = 永不过期
    last_used_at        timestamptz,
    revoked_at          timestamptz,
    created_at          timestamptz not null default now()
);
-- existing databases: add the column without touching data (every key created
-- before this feature had no expiry, so it stays null = 永不过期)
alter table api_key add column if not exists expires_at timestamptz;

create table if not exists message (
    id                 uuid primary key default gen_random_uuid(),
    tenant_id          uuid not null references tenant(id) on delete cascade,
    channel_id         uuid not null references channel(id) on delete cascade,
    api_key_id         uuid references api_key(id) on delete set null,
    idempotency_key    text,
    request_hash       bytea,
    recipients         text[] not null,
    content            text not null,
    byte_len           int not null,
    status             text not null default 'queued',
                       -- queued | sending | sent | partial | failed | dead
    attempt            int not null default 0,
    max_attempt        int not null default 5,
    next_attempt_at    timestamptz not null default now(),
    locked_until       timestamptz,               -- worker lease while status = 'sending'
    wecom_msgid        text,
    invalid_recipients text[] not null default '{}',
    error_code         text,                      -- platform code, e.g. IP_NOT_TRUSTED
    errcode            int,                       -- raw upstream errcode
    errmsg             text,
    created_at         timestamptz not null default now(),
    sent_at            timestamptz,
    unique (tenant_id, idempotency_key)
);

create index if not exists idx_message_queue on message (next_attempt_at) where status = 'queued';
create index if not exists idx_message_lease on message (locked_until) where status = 'sending';
create index if not exists idx_message_tenant_time on message (tenant_id, created_at desc);
create index if not exists idx_message_key_time on message (api_key_id, created_at);
create index if not exists idx_message_channel_time on message (channel_id, created_at);

create table if not exists message_attempt (
    id          bigserial primary key,
    message_id  uuid not null references message(id) on delete cascade,
    attempt_no  int not null,
    errcode     int,
    errmsg      text,
    latency_ms  int,
    created_at  timestamptz not null default now()
);
create index if not exists idx_attempt_message on message_attempt (message_id, id);

-- access_token cache shared by all workers. Key includes a fingerprint of the
-- secret so a wrong secret can never ride on a cached token.
create table if not exists token_cache (
    cache_key    text primary key,
    access_token text not null,
    expires_at   timestamptz not null,
    updated_at   timestamptz not null default now()
);

create table if not exists audit_log (
    id         bigserial primary key,
    tenant_id  uuid not null,
    user_id    uuid,
    action     text not null,
    target_id  uuid,
    created_at timestamptz not null default now()
);
