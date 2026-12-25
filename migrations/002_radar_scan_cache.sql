alter table radar_store add column if not exists scan_heartbeat bigint not null default 0;

create table if not exists radar_cache (
  cache_key text primary key,
  payload jsonb not null,
  ts bigint not null
);
