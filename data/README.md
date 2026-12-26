# SKU data files

These files are a Wine & Beer Supply example catalog. They are not a starter catalog for a new company. A new company imports its own SKUs on `/skus`. Import is all-or-nothing.

## sku_catalog_cans_16oz.csv

One row per 16oz can SKU. The "case" is the half-pallet unit cans ship on, not a carton, because that is the only
size and weight confirmed for cans: 389 cans per layer x 8 layers = 3,112 cans, 56 x 44 x 64 in, 300 lb gross
(frame and slip sheets included), freight class 250. Order quantities are cans. Every 3,112 cans is one of these pallets (56 x 44 x 64 in, 300 lb, class 250,
8 layers). A quantity short of a full pallet is flagged and left unpacked: the planner does not guess a
height or weight for it, and it does not put that remainder on a 48 x 40 pallet.

Sources: Greg Fleehart (layer counts, 300 lb gross), the New Quote Sheet 2026 tab (56x44x64, class 250).
The 300 lb is a standard quote weight, not a scale weight.

Not included yet: 12oz cans. A full pallet is 21 layers x 389 = 8,169 cans, split onsite into half pallets of
10 layers (3,890 cans) or 11 layers (4,279 cans). One SKU row cannot hold both, so the 12oz cans wait for a decision.

## sku_dimensions.csv

Research file, not an import. One row per named product SKU already in this repo. The only ones are the three
16oz cans above. Their 56 x 44 x 64 in and 300 lb figures are copied from `sku_catalog_cans_16oz.csv` and labeled
`published`. The can product page for each SKU confirms 3,112 cans, 8 layers. Storefront gram
weights were left unused: the same 158757 g is copied across unrelated cans, the black variant is 465839 g, and
the Canpack variant is 17 g.

`source` is `published` or `estimated`. An estimated row must have a `note` saying how the number was made.
A field stays blank when no published figure exists and no estimate can be justified. Test and harness names
(`CAN24`, `GRAIN`, `ALE`, and the rest) are scenario placeholders, not product SKUs, so they are not in this file.
The public store lists more can SKUs than this repo names; those were not added.
