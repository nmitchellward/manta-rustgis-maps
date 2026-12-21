# Manta results in RustGIS: map tools

Scripts that turn Manta runs and public GIS data into RustGIS maps, always with the same look.
Each study keeps its own map in its project folder: `<study>/outputs/` when that exists, else the study folder, inside `MANTA_STUDIES_DIR` (default `../studies`). The folder holds `map.rgis`, `view.json`, `run_data/` and `backups/`.

## Make a map
1. Data once: `.venv/bin/python scripts/fetch_data.py` (downloads the HIFLD lines and Census states, clips to the lower 48; see `data/SOURCES.md`).
2. `python scripts/check_setup.py` checks the setup and says what to fix. Python environment: `.venv` in this folder (datarecord 0.1.0a4, mathspec==0.5.0a1, pypsa, geopandas, pyogrio, requests). Recreate it if missing.
3. Build a study's map from scratch: `.venv/bin/python scripts/build_map.py <study> [--replace]`. It builds to a temp file; `--replace` backs up the old `map.rgis` to the study's `backups/` and swaps the new one in. It refuses while the app has that map open.

Each study keeps its newest 5 map backups (`MANTA_KEEP_BACKUPS`, `0` keeps all); after a new backup the tool deletes older `map_<date>-<time>*.rgis` files in that study's `backups/` and nothing else. Name a file differently to keep it for good. A backup made by hand or by a one-off script follows the same naming and counts.
4. Add a finished Manta run: `MANTA_STUDY=<study> .venv/bin/python scripts/export_run.py RUN_UUID --add-to-project` (Manta must be running). Export files go to `run_data/<run>/run.gpkg` in the study's project folder.

## The look (do not change it unless asked)
- Basemap: Esri Dark Gray Canvas (`plugin:basemaps/esri-dark-gray`) over RustGIS's "midnight" backdrop; "midnight" alone does not load the Esri tiles. Every new map gets it; do not change an existing map's basemap unasked.
- HIFLD lower-48 transmission lines only in the US studies (set `us_lines` to false in a study's `view.json` for other regions), coloured and sized by `VOLT_CLASS`.
- Generator colours (`CARRIER_COLORS` in `scripts/export_run.py`): solar #FFD500, wind #2EAD4B, offshore wind #0B5D1E, storage #8E44AD (battery, PHS), nuclear #FF69B4, hydro #008080, run-of-river #2BB3A8, gas #D62728, oil #8B0000, geothermal #FF8C00, coal #000000 (white outline), biomass #8B5A2B (waste and MSW count as biomass), hydrogen #4B0082, other #999999. Wind/offshore/run-of-river rules are tried before hydro/wind.
- Default view per study: `view.json` in the study's project folder (`{"us_lines": true, "extent": [west, south, east, north]}`); without it a study gets the US lines and the lower 48. Studies that are not about the US set `us_lines` to false.
- Draw the model at its own level of detail. A zonal model gets shaded zones, a bus at the middle of each and one straight line per zone pair; a finer model gets its lines' real routes. A shape that does not end at the model's buses is not a route.
- HIFLD stays in US maps but hidden when a model is shown.

## Standing rules
- **An open map is changed only through the live RustGIS connection** (`export_run.py --add-to-project` does this when the app has the study's map open). Never edit a `.rgis` file under the open app: it shows "Changed on disk". Edit the file directly only when the app is closed.
- **One save per update.** RustGIS asks the user to approve every save made through the connection. Make all changes in a batch, then call `project.save` once at the end. Never save mid-batch or repeat a save.
- Never change RustGIS settings (agent access, Full access) and never approve a prompt for the user.
- Check a map with `rustgis-cli render` or a `snapshot` in `render` mode with no `save_path`. Never use `mode "screen"` and never save snapshot files.
- Keep to the project folder. Never search the whole disk and never touch `/Volumes`, network shares, iCloud or external disks.
- Back up before changing a saved map; delete nothing without being asked.
- Keep secrets out of every file and message: the S3 key and secret are read from Manta's `backend/.env` at run time (`MANTA_ENV` overrides the path) and are never printed or copied. Never commit `backend/.env`, backups of it, or private notes.

## What goes to git
`LICENSE` (Apache-2.0), `CLAUDE.md`, `README.md`, `.gitignore`, `data/SOURCES.md`, `scripts/*.py`. Everything else is ignored (see `.gitignore`).

## Maps from any PyPSA network (no Manta)
`MANTA_STUDY=<study> .venv/bin/python scripts/build_from_pypsa.py NETWORK.nc` (or `--preset auto|plain|pypsa-usa|pypsa-eur` or `--config my.toml` with `--resources <folder>`) writes `run_data/<name>/run.gpkg` from any PyPSA network; optional `--lines-routes`, `--regions`, `--plants`, `--bus-map` and `--carrier-map` add real line routes, region shapes, plant points and colour names (see the README table). Then `build_map.py --replace` makes the map with the usual styling and colours. Inputs are only read, never written; for a PyPSA-USA build never write into its folder. Buses need `x` and `y` in degrees.
