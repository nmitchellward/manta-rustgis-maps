#!/usr/bin/env python
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Noah Mitchell-Ward
"""Clip the HIFLD lines to the lower 48 (see data/SOURCES.md for the method)."""

from pathlib import Path

import geopandas as gpd

DATA = Path(__file__).resolve().parent.parent / "data"
EXCLUDED = {"AK", "HI", "PR", "VI", "GU", "AS", "MP"}


def clip_conus(data: Path = DATA) -> Path:
    lines = gpd.read_file(data / "hifld_transmission_lines" / "hifld_us_transmission_lines.geojson")
    states = gpd.read_file(data / "census_states" / "cb_2023_us_state_20m.shp")
    conus = states[~states["STUSPS"].isin(EXCLUDED)]
    print(len(conus), "states and DC kept")
    area = conus.to_crs(5070).dissolve().buffer(10000).to_crs(4326).iloc[0]
    keep = lines[lines.intersects(area)]
    print("before", len(lines), "after", len(keep))
    out = data / "hifld_transmission_lines_conus.gpkg"
    keep.to_file(out, layer="transmission_lines_conus", driver="GPKG")
    return out


if __name__ == "__main__":
    clip_conus()
