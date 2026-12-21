#!/usr/bin/env python
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Noah Mitchell-Ward
"""Build a study's RustGIS map from scratch, always with the same look.

    .venv/bin/python scripts/build_map.py my-study              # to a temp file
    .venv/bin/python scripts/build_map.py my-study --replace    # then swap it in as the study's map.rgis

The map has the Esri Dark Gray Canvas basemap (World Dark Gray Base tiles over RustGIS's "midnight"), the HIFLD lower-48
lines styled by voltage class for the US studies only, any run layers found in run_data/<run>/run.gpkg
styled with the generator colours in export_run.py, and the study's default view (view.json in the study's project folder, see study_view).

The map is written to a temp file next to its destination. --replace backs up an existing map.rgis to the
study's backups/ and swaps the new one in, and refuses while the app has that map open: use the live
connection to change an open map.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import export_run as x

SHARED = Path(__file__).resolve().parent.parent
STUDIES = x.STUDIES
#: RustGIS's "midnight" is only the plain dark backdrop; the Esri Dark Gray Canvas tiles over it are a layer of their own.
BASEMAP = "midnight"
TILES = "plugin:basemaps/esri-dark-gray"
HIFLD_GPKG = SHARED / "data" / "hifld_transmission_lines_conus.gpkg"
HIFLD_TABLE = "transmission_lines_conus"
HIFLD_NAME = x.HIFLD_NAME
VOLT_STROKE = (
    "CASE WHEN \"VOLT_CLASS\" IN ('735 AND ABOVE','500') THEN '#ff4d4d' WHEN \"VOLT_CLASS\" = '345' THEN '#ffb000' "
    "WHEN \"VOLT_CLASS\" = '220-287' THEN '#4dd2ff' WHEN \"VOLT_CLASS\" = '100-161' THEN '#3a7ca5' "
    "WHEN \"VOLT_CLASS\" = 'DC' THEN '#d36bff' ELSE '#4a5560' END")
VOLT_WIDTH = (
    "CASE WHEN \"VOLT_CLASS\" IN ('735 AND ABOVE','500') THEN 2.4 WHEN \"VOLT_CLASS\" IN ('345','DC') THEN 1.8 "
    "WHEN \"VOLT_CLASS\" = '220-287' THEN 1.2 WHEN \"VOLT_CLASS\" = '100-161' THEN 0.6 ELSE 0.3 END")

LOWER_48 = [-126.0, 23.5, -66.0, 50.0]


def study_view(study: Path) -> tuple[bool, list[float]]:
    """Whether to show the US lines and the default view, from the study's view.json.

    view.json looks like {"us_lines": true, "extent": [west, south, east, north]}. Without it the
    study gets the US lines and the lower 48.
    """
    f = study / "view.json"
    cfg = json.loads(f.read_text()) if f.exists() else {}
    extent = cfg.get("extent", LOWER_48)
    ok = isinstance(extent, list) and len(extent) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in extent)
    if not ok or not (-180 <= extent[0] < extent[2] <= 180 and -90 <= extent[1] < extent[3] <= 90):
        raise SystemExit(f"{f}: extent must be [west, south, east, north] in degrees, west < east and south < north")
    return bool(cfg.get("us_lines", True)), [float(v) for v in extent]


def map_commands(study: Path, us_lines: bool, extent: list[float]) -> list[tuple[str, dict]]:
    cmds: list[tuple[str, dict]] = [("project.new", {}), ("map.basemap", {"name": BASEMAP}), (TILES, {})]
    if us_lines:
        if not HIFLD_GPKG.exists():
            raise SystemExit(f"{HIFLD_GPKG} is missing: run scripts/fetch_data.py first")
        cmds.append(("gpkg.addLayer", {"path": str(HIFLD_GPKG), "table": HIFLD_TABLE, "name": HIFLD_NAME}))
        cmds.append(("layer.symbolBy", {"layer": HIFLD_NAME, "stroke": VOLT_STROKE, "strokeWidth": VOLT_WIDTH}))
    runs = [g for g in sorted((study / "run_data").glob("*/run.gpkg")) if (g.parent / "meta.json").exists()]
    for gpkg in runs:
        cmds += x.run_layer_commands(gpkg)[2]
    if us_lines and runs:
        cmds.append(("layer.visibility", {"layer": HIFLD_NAME, "visible": False}))
    cmds.append(("map.zoomToExtent", {"extent": extent}))
    return cmds


def build(study_name: str, us_lines: bool | None, extent: list[float] | None, out: Path | None, replace: bool) -> Path:
    study = x.study_dir(study_name)
    if not study.is_dir():
        raise SystemExit(f"{study} does not exist")
    default_us, default_extent = study_view(study)
    us_lines = default_us if us_lines is None else us_lines
    extent = extent or default_extent
    target = study / "map.rgis"
    temp = out or study / ".map.building.rgis"
    if temp.exists():
        raise SystemExit(f"{temp} already exists; remove it or pick another --out")
    cmd = [str(x.RUSTGIS), "run"]
    for cid, params in map_commands(study, us_lines, extent):
        cmd += ["--cmd", f"{cid}={json.dumps(params)}"]
    cmd += ["--save", str(temp)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode or not temp.exists():
        raise SystemExit(f"rustgis-cli failed:\n{r.stderr[-1500:]}")
    print(f"built {temp} ({temp.stat().st_size // 1_000_000} MB)")
    if not replace:
        print("not swapped in; add --replace to make it the study's map.rgis")
        return temp
    if x.open_live(target) is not None:
        temp.unlink()
        raise SystemExit(f"{target} is open in RustGIS: change the open map through the live connection instead")
    if target.exists():
        backups = study / "backups"
        backups.mkdir(exist_ok=True)
        backup = backups / f"map_{time.strftime('%Y%m%d-%H%M%S')}-pre-rebuild.rgis"
        shutil.copy2(target, backup)
        print("backed up the old map to", backup)
    os.replace(temp, target)
    print("wrote", target)
    x.prune_backups(study)
    return target


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("study", nargs="?", default=os.environ.get("MANTA_STUDY"), help="study folder name under MANTA_STUDIES_DIR (or set MANTA_STUDY)")
    ap.add_argument("--out", type=Path, help="write here instead of next to the study's map.rgis")
    ap.add_argument("--replace", action="store_true", help="swap the new map in as the study's map.rgis (the old one is backed up)")
    ap.add_argument("--extent", type=float, nargs=4, metavar=("W", "S", "E", "N"), help="the view, in degrees")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--us-lines", dest="us_lines", action="store_true", default=None, help="add the HIFLD lines")
    g.add_argument("--no-us-lines", dest="us_lines", action="store_false", help="leave the HIFLD lines out")
    a = ap.parse_args()
    if not a.study:
        raise SystemExit("give a study folder name or set MANTA_STUDY")
    build(a.study, a.us_lines, a.extent, a.out, a.replace)


if __name__ == "__main__":
    sys.exit(main())
