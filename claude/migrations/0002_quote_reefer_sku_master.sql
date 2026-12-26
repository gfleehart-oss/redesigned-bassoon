-- 0002_quote_reefer_sku_master.sql  (quoting database)
-- Brings Postgres in line with PR #25 (order-PDF read, reefer flag, SKU master).
-- Additive and idempotent: safe to apply twice, no data is rewritten.

-- 1. A quote is dry unless someone marks it reefer. Flag stays a 0/1 smallint.
alter table public.quotes
    add column if not exists reefer smallint not null default 0 check (reefer in (0, 1));

-- 2. SKU master bookkeeping: where each figure came from.
alter table public.skus add column if not exists ship_mode  text;
alter table public.skus add column if not exists source     text;
alter table public.skus add column if not exists source_url text;
alter table public.skus add column if not exists confidence text;
alter table public.skus add column if not exists note       text;

-- 3. A master row may have a blank case size, weight or unit count. A blank
--    stays blank. The pallet engine still rejects an order that uses such a SKU.
--    units_per_case also loses its default of 1 so an omitted count is not
--    guessed as one.
alter table public.skus alter column length_in      drop not null;
alter table public.skus alter column width_in       drop not null;
alter table public.skus alter column height_in      drop not null;
alter table public.skus alter column weight_lb      drop not null;
alter table public.skus alter column units_per_case drop not null;
alter table public.skus alter column units_per_case drop default;
