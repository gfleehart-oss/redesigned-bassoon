-- 0005: hand-corrected pallets, price versions, and who may change a price. Additive only.
-- can_price is granted here or with scripts/price_admin.py. No app screen sets it.
alter table public.users add column if not exists can_price integer not null default 0;
alter table public.quotes add column if not exists pallet_edits_json text;
alter table public.quotes add column if not exists versions_json text;
