-- 0004: how a SKU is ordered. Additive only; existing rows keep their current reading.
alter table public.skus add column if not exists order_by text;
alter table public.skus add column if not exists unit_name text;
alter table public.skus add column if not exists pack_type text;
alter table public.skus add column if not exists min_order_qty integer;
alter table public.skus add column if not exists order_multiple integer;
alter table public.skus add column if not exists partial_pack_ok integer not null default 0;
