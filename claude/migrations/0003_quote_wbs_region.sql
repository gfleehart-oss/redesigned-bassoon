-- 0003_quote_wbs_region.sql  (quoting database)
-- A salesperson's WBS delivery region for one quote. NULL means use the ZIP.
-- Additive and safe to apply twice. Apply before deploying the code that reads it.
alter table public.quotes add column if not exists wbs_region text;
