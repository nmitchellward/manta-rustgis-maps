#!/usr/bin/env python
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Noah Mitchell-Ward
"""Download the public GIS data the maps use, then clip it to the lower 48.

    .venv/bin/python scripts/fetch_data.py            # fetch what is missing
    .venv/bin/python scripts/fetch_data.py --force    # fetch again
    .venv/bin/python scripts/fetch_data.py --check    # only ask the service how many lines it holds

Sources, dates and terms are in data/SOURCES.md. The files are large, so they stay out of git.
"""

from __future__ import annotations

import argparse
import json
import zipfile
from pathlib import Path

import requests

from clip_conus import clip_conus

DATA = Path(__file__).resolve().parent.parent / "data"
HIFLD_SERVICE = "https://services2.arcgis.com/FiaPA4ga0iQKduv3/arcgis/rest/services/US_Electric_Power_Transmission_Lines/FeatureServer/0"
CENSUS_URL = "https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_state_20m.zip"
PAGE = 2000
TIMEOUT = 120
MAX_ZIP_BYTES = 50_000_000
MAX_UNZIPPED_BYTES = 200_000_000
EXPECTED_SHAPEFILE_PARTS = {".shp", ".shx", ".dbf", ".prj", ".cpg"}


for _url in (HIFLD_SERVICE, CENSUS_URL):
    assert _url.startswith("https://"), "data sources must be https"


def hifld_count() -> int:
    r = requests.get(f"{HIFLD_SERVICE}/query", params={"where": "1=1", "returnCountOnly": "true", "f": "json"}, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()["count"]


def fetch_hifld(force: bool) -> Path:
    out = DATA / "hifld_transmission_lines" / "hifld_us_transmission_lines.geojson"
    if out.exists() and not force:
        print("HIFLD lines already there:", out)
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    total = hifld_count()
    features: list[dict] = []
    for offset in range(0, total, PAGE):
        r = requests.get(f"{HIFLD_SERVICE}/query", params={
            "where": "1=1", "outFields": "*", "outSR": 4326, "f": "geojson",
            "orderByFields": "OBJECTID", "resultOffset": offset, "resultRecordCount": PAGE}, timeout=TIMEOUT)
        r.raise_for_status()
        features += r.json()["features"]
        print(f"  {len(features)} of {total} lines")
    if len(features) != total:
        raise SystemExit(f"the service reported {total} lines but {len(features)} came back; nothing written")
    out.write_text(json.dumps({"type": "FeatureCollection", "features": features}))
    return out


def fetch_census(force: bool) -> Path:
    folder = DATA / "census_states"
    shp = folder / "cb_2023_us_state_20m.shp"
    if shp.exists() and not force:
        print("Census states already there:", shp)
        return shp
    folder.mkdir(parents=True, exist_ok=True)
    zip_path = folder / "cb_2023_us_state_20m.zip"
    r = requests.get(CENSUS_URL, timeout=TIMEOUT, stream=True)
    r.raise_for_status()
    body = b""
    for chunk in r.iter_content(1 << 20):
        body += chunk
        if len(body) > MAX_ZIP_BYTES:
            raise SystemExit(f"the Census download is over {MAX_ZIP_BYTES // 1_000_000} MB: not saved")
    zip_path.write_bytes(body)
    with zipfile.ZipFile(zip_path) as z:
        wanted = [i for i in z.infolist() if Path(i.filename).name == i.filename and Path(i.filename).suffix in EXPECTED_SHAPEFILE_PARTS]
        if sum(i.file_size for i in wanted) > MAX_UNZIPPED_BYTES:
            raise SystemExit("the Census zip unpacks to far more than expected: not extracted")
        for info in wanted:
            target = (folder / info.filename).resolve()
            if folder.resolve() not in target.parents:
                raise SystemExit(f"unsafe name in the Census zip: {info.filename!r}")
            target.write_bytes(z.read(info))
    return shp


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="download again even when the files exist")
    ap.add_argument("--check", action="store_true", help="only ask the service for its line count")
    a = ap.parse_args()
    if a.check:
        print("HIFLD service holds", hifld_count(), "lines (the 2026-12-18 pull had 94,619)")
        return
    fetch_hifld(a.force)
    fetch_census(a.force)
    clip_conus(DATA)


if __name__ == "__main__":
    main()
