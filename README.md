# manta-rustgis-maps

Turns finished [Manta](https://github.com/manta-plan/manta) runs and public GIS data into [RustGIS](https://github.com/opengeos/RustGIS) maps with a consistent look: a dark Esri basemap, transmission lines coloured by voltage, and one fixed colour per generator type.

> Unofficial helper scripts. They are not part of Manta or RustGIS.

## What it does
- `scripts/fetch_data.py` downloads the public US transmission lines and state boundaries from their original sources and clips the lines to the lower 48. The data is never stored in this repository.
- `scripts/export_run.py` reads a finished Manta run (through the local Manta API and its S3 store), writes `run_data/<run>/run.gpkg` (buses, lines and links with real routes where they exist, generators, storage, regions) and can add those layers, styled, to a study's map. If RustGIS has that map open, the layers are added through RustGIS's agent connection so the map updates live.
- `scripts/build_map.py` builds a study's `map.rgis` from scratch: dark basemap, the US lines for US studies, any exported run layers, and the study's default view (`view.json` in the study's project folder: `{"us_lines": true, "extent": [west, south, east, north]}`; without it, the US lines and the lower 48).

## Layout
This folder sits next to a `studies/` folder and the Manta checkout:

    manta/                      Manta (for backend/.env, used only to read local S3 credentials)
    studies/<study>/            map.rgis, view.json, run_data/, backups/   (not in git)
    <this repo>/                scripts/, data/ (downloaded, not in git)

A study's project folder is `<study>/outputs/` when that folder exists, otherwise the study folder itself. So a study that keeps its inputs and notes beside its generated files works too:

    studies/<study>/            study.yaml, inputs/, NOTES.md, ...
    studies/<study>/outputs/    map.rgis, view.json, run_data/, backups/   (not in git)

`MANTA_STUDIES_DIR` can point at any folder of studies, for example one outside this checkout.

## Works with any PyPSA network (no Manta needed)
    MANTA_STUDY=my-study .venv/bin/python scripts/build_from_pypsa.py NETWORK.nc
    MANTA_STUDY=my-study .venv/bin/python scripts/build_from_pypsa.py --preset auto --resources <folder with the project's files>
    MANTA_STUDY=my-study .venv/bin/python scripts/build_map.py --replace

`build_from_pypsa.py` turns any network pypsa can read (`.nc`, `.h5`, or a CSV folder) into the same map layers an exported Manta run has: buses, lines and links, generators and storage by bus, plant points, regions. The network alone is enough. Extra files make the map more exact, and each is optional:

| Layer | Geometry source, in the order tried | Option |
| --- | --- | --- |
| Buses | the network's `x` and `y` (degrees; required) | |
| Lines | a `geometry` column in the network; else the routes file joined by line id; else joined through bus maps; else joined by the region that contains each end of a route; else a straight line between its buses. A route is drawn only when it joins the line's own two buses (within 5 km) | `--lines-routes FILE`, `--bus-map FILE [FILE]` |
| Regions | `n.shapes` in the network; or the region files, named like the buses | `--regions FILE...` |
| Plants | the network's own generators and storage, placed at their buses (or at their own `geometry`); or a plant list, placed in the region that contains each plant, else at the nearest bus within `--max-km` | `--plants FILE` |

Routes can be a CSV with a WKT column or any vector file GeoPandas reads (GeoPackage, GeoJSON, shapefile). Column names are detected (`latitude`/`lat`, `carrier`/`Fueltype`, `capacity`/`p_nom` ...); when one is not, the script says which columns it found, and you name it with `--routes-id-col`, `--routes-wkt-col`, `--routes-bus0-col`, `--routes-bus1-col`, `--region-name-col`, `--plant-lat-col`, `--plant-lon-col`, `--plant-carrier-col` or `--plant-capacity-col`. Everything is converted to EPSG:4326 (a file with no CRS is assumed to be 4326). A network that was never solved still maps: capacities fall back to the installed ones and buses keep one colour. Plants and lines that share a place are combined, so capacity is kept.

**Presets** (the `presets/` folder) find those files from a project's folder layout, relative to `--resources`: `plain` (the network only), `pypsa-usa` (`resources/<scenario>`: `lines_gis.csv`, regions, busmaps, the plant list), `pypsa-eur` (regions and plant list; untested) and `auto`, which guesses from the folder layout and says what it guessed. For another workflow (PyPSA-Earth, PyPSA-China, your own model) copy `presets/example-config.toml`, put your file patterns in it (patterns may use `{region}`, `{cluster}` and `*`), and pass it with `--config my.toml --resources <folder>`; it is read with a safe TOML parser and never run.

**Carrier colours.** Carrier names are matched, ignoring case, to the colour categories (solar, wind, offshore wind, storage, nuclear, hydro, run-of-river, gas, coal, biomass, hydrogen, other). The script lists every carrier it could not place (drawn gray). Give your model's names with `--carrier-map FILE`, a CSV of `carrier,category` or `carrier,#rrggbb` lines.

## Install
    git clone <this repo> && cd <this repo>
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    .venv/bin/python scripts/check_setup.py        # says what is missing and how to fix it

Needs Python 3.12 or newer (the system Python on macOS, 3.9, is too old) and [RustGIS](https://github.com/opengeos/RustGIS) with `rustgis-cli` (0.11 or newer) on your PATH, or at `RUSTGIS_CLI`. A running local Manta stack is needed only to export runs, not to build a US map.

`datarecord` must be the version your Manta uses to write its records: `requirements.txt` pins the one Manta's playbook library pinned when this was tested, and it needs `mathspec==0.5.0a1`. If your fork pins another version, install that one instead (`check_setup.py` compares them when a Manta checkout sits next to this folder, or at `MANTA_DIR`).

## Quick start
    .venv/bin/python scripts/fetch_data.py
    MANTA_STUDY=my-study .venv/bin/python scripts/build_map.py --replace
    MANTA_STUDY=my-study .venv/bin/python scripts/export_run.py <RUN_UUID> --add-to-project

## Settings (environment variables)
| Variable | Meaning | Default |
| --- | --- | --- |
| `MANTA_STUDY` | study folder name under `MANTA_STUDIES_DIR` | the only folder there, if just one |
| `MANTA_STUDIES_DIR` | folder that holds the study folders; each study's files go in its `outputs/` subfolder when there is one | `../studies` next to this repo |
| `MANTA_KEEP_BACKUPS` | how many map backups each study keeps; older ones are deleted for good after the next backup (`0` keeps all) | `5` |
| `MANTA_API` | Manta API base URL | `http://localhost:8000/v1` |
| `MANTA_USER`, `MANTA_PASSWORD` | Manta API login | Manta's documented local-development account; change both for any other Manta |
| `MANTA_ENV` | path to Manta's `backend/.env` (read for `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_PORT`) | `../manta/backend/.env` |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_PORT` | set these in the environment instead of using `MANTA_ENV` | |
| `MANTA_S3_ENDPOINT` | full S3 URL when Manta's store is not on localhost | `http://localhost:<S3_PORT>` |
| `MANTA_DIR` | Manta checkout, only for the datarecord version check | `../manta` |
| `RUSTGIS_CLI` | path to `rustgis-cli` | found on PATH, else `~/.local/bin/rustgis-cli` |
| `RUSTGIS_RELAY_PORT` | RustGIS agent connection port | `8767` |

## Zonal and nodal maps
The map follows the model's level of detail.

- **Zonal** (every bus has its own region and no line has a route that joins its buses; a plain two-point line from one bus to the other does not count as a route): zones are shaded in different colours and named, each bus sits at the middle of its zone, and each pair of zones gets one straight line. Lines are coloured on a scale from blue (unused) through yellow to red (full), listed in the layer menu in 10% steps; a line the model added capacity to is white. The menu also lists the bus colours (price thirds) and the zones by name; line width (capacity) is not listed. The line keeps the capacity and use of each direction, where "forward" runs from the first zone in its name to the second; its width follows the larger capacity and its colour the busier direction's average use. These lines show what the model connects, not where power lines run.
- **Finer models:** lines follow their real routes where the model has them.
- The HIFLD real-world lines are in the US maps but switched off when a model is shown.

## Styling
- Basemap: Esri Dark Gray Canvas (World Dark Gray Base tiles, `plugin:basemaps/esri-dark-gray`, over RustGIS's plain "midnight" backdrop). The tiles load from Esri when the map is shown.
- Transmission lines: colour and width by the `VOLT_CLASS` field (500 kV and above red, 345 kV amber, 220-287 kV cyan, 100-161 kV blue, DC purple, lower or unknown grey).
- Generators and storage: `CARRIER_COLORS` in `scripts/export_run.py`.

| Type | Colour |
| --- | --- |
| Solar | #FFD500 |
| Wind | #2EAD4B |
| Offshore wind | #0B5D1E |
| Storage (battery, pumped hydro) | #8E44AD |
| Nuclear | #FF69B4 |
| Hydro | #008080 |
| Run-of-river hydro | #2BB3A8 |
| Gas | #D62728 |
| Oil | #8B0000 |
| Geothermal | #FF8C00 |
| Coal | #000000 (white outline) |
| Biomass (also waste, MSW) | #8B5A2B |
| Hydrogen | #4B0082 |
| Other | #999999 |

## Data sources and terms
Nothing is redistributed here; `scripts/fetch_data.py` downloads it. Details and dates are in `data/SOURCES.md`.
- US electric transmission lines: the archived HIFLD copy on ArcGIS Online. It is credited to "U.S. Government" and subject to the Esri terms of use linked from its item page. Check them before redistributing the data or maps made from it.
- US state boundaries: US Census Bureau cartographic boundary files (public domain).
- Basemap tiles: Esri, HERE, Garmin and OpenStreetMap contributors, shown with their attribution on the map; their terms apply.

The downloaded data is not part of this repository (the `.gitignore` leaves it out); `scripts/fetch_data.py` fetches it from the sources above. Check the HIFLD copy's terms (Esri) before redistributing it or a map file that embeds it.

## Security
See `SECURITY.md`. In short: credentials come from your environment or Manta's `.env` and are never printed or written; the tools talk only to your Manta, the two HTTPS data sources and `rustgis-cli`; study names and run ids are checked so they cannot point outside the study folder; the default `manta-admin` login is for a local Manta only (a warning appears if `MANTA_API` is plain http to another machine). `requirements-tested.txt` holds the exact versions that were audited.

## Licence
Apache-2.0 (see `LICENSE`). Copyright 2026 Noah Mitchell-Ward; each script carries an SPDX header.

## Compatibility
Tested on: macOS (Apple silicon, arm64), Python 3.13, RustGIS and `rustgis-cli` 0.11.0, Manta built from commit c50550d on `main` (2026-12-16) plus a few local playbook changes, run with its Docker Compose full-stack setup, datarecord 0.1.0a4, pypsa 1.4.0, one finished example run (Croatia and Slovenia, hourly).

Also tested from a fresh copy of the tracked files with a new virtual environment built from `requirements.txt`: `check_setup.py`, `fetch_data.py --check`, `export_run.py` (plain and `--add-to-project`), `build_map.py` (with `--replace` and its backup) and a `rustgis-cli` render.

Not tested: the full `fetch_data.py` download (only `--check`; the download code pages through the service 2,000 lines at a time), the live update of a map open in the app from a fresh copy, Linux, Windows, Intel Macs, Python versions other than 3.13, any Manta release or fork other than the one above, a Manta that is not on localhost, other `datarecord` versions, other RustGIS versions, and networks that PyPSA-USA or other tools build and Manta runs (only the example run was exported).

## Troubleshooting
Start with `python scripts/check_setup.py`.
- `cannot import ... mathspec`: install `mathspec==0.5.0a1`; a newer release fails to import with `datarecord` 0.1.0a4.
- `Manta's API is not reachable`: start Manta, or set `MANTA_API`.
- `Manta refused the login`: set `MANTA_USER` and `MANTA_PASSWORD`.
- `Manta's S3 settings are missing`: point `MANTA_ENV` at Manta's `backend/.env`, or set `S3_ACCESS_KEY`, `S3_SECRET_KEY` and `S3_PORT`.
- A run exports nothing or `this run has no data_record.store_url`: the run has not finished, or your Manta's API names these fields differently.
- `rustgis-cli ... too old`: install RustGIS 0.11 or newer.
- RustGIS shows "Changed on disk": a map file was edited under the open app. Use the live connection (the script does when the app has the map open and agent connection on), or close the app first.
- Saving through the connection asks you to approve each time; the script saves once per update.
