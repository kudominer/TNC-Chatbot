-- ============================================================
-- MEMBER INTELLIGENCE — Phase 1 (TNC Chatbot)
-- Chạy file này trong Supabase SQL Editor (1 lần duy nhất).
-- ============================================================

-- 1) Lịch sử ra/vào server, kick/ban, đổi role/nickname (realtime + backfill)
create table if not exists member_events (
    id          bigint generated always as identity primary key,
    dedupe_key  text unique,
    guild_id    text not null,
    user_id     text not null,
    username    text,
    event_type  text not null,
    details     jsonb default '{}'::jsonb,
    created_at  timestamptz not null default now()
);

create index if not exists idx_member_events_type_time on member_events (event_type, created_at desc);
create index if not exists idx_member_events_user      on member_events (user_id, created_at desc);
create index if not exists idx_member_events_guild     on member_events (guild_id, created_at desc);

-- event_type: join | leave | kick | ban | unban | roles_changed | nickname_changed

-- 2) Hồ sơ thành viên tự xây (AI phân tích từ chat history + /remember)
create table if not exists user_profiles (
    user_id       text primary key,
    display_name  text,
    interests     text,
    personality   text,
    notes         text,
    first_seen    timestamptz,
    last_active   timestamptz,
    message_count integer default 0,
    updated_at    timestamptz not null default now()
);

-- 3) Lịch hội thoại riêng giữa bot và từng user (dài hạn, qua các phiên)
create table if not exists user_chat_history (
    id         bigint generated always as identity primary key,
    user_id    text not null,
    channel_id text,
    role       text not null check (role in ('user', 'assistant')),
    content    text not null,
    created_at timestamptz not null default now()
);

create index if not exists idx_uch_user_time on user_chat_history (user_id, created_at desc);

-- 4) Embedding cho knowledge (nếu chưa có pgvector + cột embedding)
create extension if not exists vector;

alter table knowledge add column if not exists embedding vector(768);

-- 5) RPC tìm kiếm semantic knowledge (cosine distance)
create or replace function match_knowledge(query_embedding vector(768), max_rows int default 5)
returns table (id bigint, title text, body text, similarity float)
language sql stable
as $$
    select k.id, k.title, k.body,
           1 - (k.embedding <=> query_embedding) as similarity
    from knowledge k
    where k.embedding is not null
    order by k.embedding <=> query_embedding
    limit least(max_rows, 20);
$$;
