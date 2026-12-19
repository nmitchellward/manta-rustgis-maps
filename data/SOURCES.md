# Data sources

## US electric transmission lines
- Layer: "U.S. Electric Power Transmission Lines (Archive)", an ArcGIS Online feature layer holding a copy of HIFLD Electric Power Transmission Lines.
- Item page: https://www.arcgis.com/home/item.html?id=d4090758322c4d32a4cd002ffaa0aa12 (owner Federal_User_Community)
- Service: https://services2.arcgis.com/FiaPA4ga0iQKduv3/arcgis/rest/services/US_Electric_Power_Transmission_Lines/FeatureServer/0
- Data last updated: 2024-09-30 (per the item description; service data edit date 2025-08-26). Item marked archived: no longer updated or maintained.
- Pulled: 2026-12-18, all 94,619 features, in 48 pages of 2,000 via the query API, requested in WGS84 (EPSG:4326) as GeoJSON.
- File: data/hifld_transmission_lines/hifld_us_transmission_lines.geojson (171 MB)
- Terms: the item says "U.S. Government" for credits and links the Esri Master License Agreement / terms of use (https://links.esri.com/agol_tou). The original HIFLD data was published as open government data, but check these terms before redistributing the file.
- Fields: ID, TYPE, STATUS, OWNER, VOLTAGE, VOLT_CLASS, SUB_1, SUB_2, INFERRED, SOURCE, SOURCEDATE, and others.

## US state boundaries (used for the lower-48 clip)
- Census Bureau cartographic boundary file, 2023 vintage, states, 1:20,000,000: cb_2023_us_state_20m.zip
- URL: https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_state_20m.zip (186 KB), pulled 2026-12-18, in data/census_states/
- US Census data, public domain.

## Lower-48 transmission lines (derived)
- data/hifld_transmission_lines_conus.gpkg, layer transmission_lines_conus, made by scripts/clip_conus.py.
- Dropped Alaska, Hawaii, Puerto Rico, the Virgin Islands, Guam, American Samoa and the Northern Marianas. Kept 48 states plus DC.
- A line is kept, whole and uncut, if it touches the lower-48 outline buffered by 10 km. The buffer covers the coarse 1:20M coastline and border. Lines that cross into Canada or Mexico stay whole, so their foreign ends remain. Lines wholly outside are dropped.
- Count: 94,619 before, 93,994 after (625 dropped).
