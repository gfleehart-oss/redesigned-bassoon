-- 0007: items that take a share of a full pallet (nested trays, flat boxes), and the pulp SKUs.
-- Additive only. Counts per pallet and the 97 in full height: Greg 2026-12-14.
alter table public.skus add column if not exists pallet_share integer not null default 0;

insert into public.skus (sku, name, unit_name, length_in, width_in, height_in, weight_lb, units_per_case,
  cases_per_pallet, fragile, stackable, upright_only, orientation, pallet_share, order_by, note, updated_at)
select v.sku, v.name, v.unit_name, 48, 40, v.height_in, v.weight_lb, 1,
  v.per_pallet, 0, 1, 0, 'yaw_only', 1, 'units', v.note,
  to_char(now() at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"')
from (values
  ('INSERT-PULP-1SVP-1', 'Pulp insert, single bottle (folds)', 'insert', 97, 0.217, 1500, 'Weight from Greg 2026-12-14; TX assumed the same'),
  ('INSERT-PULP-3SHP-3', 'Pulp insert, 3 bottle', 'insert', 97, 0.368, 800, 'Weight from Greg 2026-12-14; TX assumed the same'),
  ('INSERT-PULP-3SHP-TX', 'Pulp insert, 3 bottle TX', 'insert', 97, 0.368, 720, 'Weight from Greg 2026-12-14; TX assumed the same'),
  ('BOX-2SHP-1', 'Pulp shipper box, 2 bottle', 'carton', 97, 0.6, 500, 'Box weight estimated from Uline, not weighed'),
  ('BOX-3SHP-3', 'Pulp shipper box, 3 bottle', 'carton', 97, 0.99, 300, 'Box weight estimated from Uline, not weighed'),
  ('BOX-4SHP-1', 'Pulp shipper box, 4 bottle', 'carton', 97, 0.81, 500, 'Box weight estimated from Uline, not weighed'),
  ('BOX-6SHP-3', 'Pulp shipper box, 6 bottle', 'carton', 97, 1.15, 300, 'Box weight estimated from Uline, not weighed'),
  ('BOX-9SHP-3', 'Pulp shipper box, 9 bottle', 'carton', 97, 1.28, 400, 'Box weight estimated from Uline, not weighed'),
  ('BOX-12SHP-3', 'Pulp shipper box, 12 bottle', 'carton', 97, 1.4, 300, 'Box weight estimated from Uline, not weighed')
) as v(sku, name, unit_name, height_in, weight_lb, per_pallet, note)
on conflict (sku) do nothing;
