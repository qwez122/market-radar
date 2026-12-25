create table if not exists radar_store (
  id integer primary key,
  payload jsonb,
  finished_at bigint not null default 0,
  ban_until bigint not null default 0,
  scan_lock_until bigint not null default 0,
  scan_owner text
);

insert into radar_store (id, payload, finished_at, ban_until, scan_lock_until)
values (1, null, 0, 0, 0)
on conflict (id) do nothing;
