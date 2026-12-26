-- 0008: needed-by date, rush flag, route picks, and who may veto a route. Additive only.
alter table public.quotes add column if not exists needed_by text;
alter table public.quotes add column if not exists rush integer not null default 0;
alter table public.quotes add column if not exists route_json text;
alter table public.users add column if not exists can_dispatch integer not null default 0;
