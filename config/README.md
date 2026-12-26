# Config files

`zip_centroids.csv.gz` is US ZIP centroid geography used for mileage. It is reference data, not a customer list.

`wbs_rates.json` and `va_zip_region.csv` are an example house-truck rate file and a Virginia ZIP region table. They are not the product default. A new company supplies its own origin, rates, and catalog. House-truck pricing runs only when `COMPANY_PROFILE=wbs` and `WBS_RATES_FILE` points at that company's rate file.

Do not treat `wbs_rates.json` as rates for every company.
