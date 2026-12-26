-- 0006: the can split choice on a quote, and full-height can pallet SKUs. Additive only.
-- Full height (Greg 2026-12-14): 16oz 105-109 in, 265-270 lb; 12oz 103-108 in, 270-285 lb. The top of
-- each range is stored. height_in is 5.5 in under it because the planner adds the pallet back.
alter table public.quotes add column if not exists can_split_json text;

insert into public.skus (sku, name, family, layer_count, units_per_case, length_in, width_in, height_in, weight_lb,
  cases_per_pallet, cases_per_layer, nmfc_class, fragile, stackable, upright_only, orientation,
  pallet_length_in, pallet_width_in, updated_by, updated_at)
select v.sku, v.name, v.family, v.layer_count, v.units, 56, 44, v.height_in, v.weight_lb,
  1, 1, s.nmfc_class, 0, 1, 0, 'yaw_only', 56, 44, s.updated_by,
  to_char(now() at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"')
from (values
  ('CN23SV-16OZ FULL', '16oz can silver: full pallet 16 layers', 'CN23SV-16OZ', 16, 6224, 103.5, 270, 'CN23SV-16OZ'),
  ('CN23BK-16OZ FULL', '16oz can black: full pallet 16 layers', 'CN23BK-16OZ', 16, 6224, 103.5, 270, 'CN23BK-16OZ'),
  ('CN23SV-12OZ FULL20', '12oz can silver: full pallet 20 layers', 'CN23SV-12OZ', 20, 7780, 102.5, 285, 'CN23SV-12OZ 10'),
  ('CN23SV-12OZ FULL21', '12oz can silver: full pallet 21 layers', 'CN23SV-12OZ', 21, 8169, 102.5, 285, 'CN23SV-12OZ 10'),
  ('CN23BK-12OZ FULL20', '12oz can black: full pallet 20 layers', 'CN23BK-12OZ', 20, 7780, 102.5, 285, 'CN23BK-12OZ 10'),
  ('CN23BK-12OZ FULL21', '12oz can black: full pallet 21 layers', 'CN23BK-12OZ', 21, 8169, 102.5, 285, 'CN23BK-12OZ 10'),
  ('CN23WT-12OZ FULL20', '12oz can white: full pallet 20 layers', 'CN23WT-12OZ', 20, 7780, 102.5, 285, 'CN23WT-12OZ 10'),
  ('CN23WT-12OZ FULL21', '12oz can white: full pallet 21 layers', 'CN23WT-12OZ', 21, 8169, 102.5, 285, 'CN23WT-12OZ 10')
) as v(sku, name, family, layer_count, units, height_in, weight_lb, half_sku)
join public.skus s on s.sku = v.half_sku
on conflict (sku) do nothing;
