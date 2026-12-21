#!/usr/bin/env python
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Noah Mitchell-Ward
"""Make map layers from any PyPSA network file, without Manta, using whatever extra geography you have.

    python scripts/build_from_pypsa.py NETWORK.nc [--lines-routes F] [--regions F ...] [--plants F] [--bus-map F ...]
    python scripts/build_from_pypsa.py --preset pypsa-usa --resources <resources/scenario folder> [--region R] [--cluster C]

The network is anything pypsa can read (.nc, .h5, or a folder of CSV files). Everything else is optional:

  --lines-routes FILE  a CSV with a WKT geometry column and a line id (or two bus columns), such as PyPSA-USA's lines_gis.csv
  --regions FILE...    region polygons (GeoJSON, GeoPackage, shapefile ...), named as the network's buses; onshore and offshore both fine
  --plants FILE        a plant list (CSV with latitude and longitude, or a GeoPackage): it supplies generators and storage when
                       the network has none of its own
  --bus-map FILE       a two-column CSV mapping the routes' bus ids onto the network's buses, step by step (give it twice to chain)

A line gets its real route from, in order: a geometry column in the network, the routes file joined by line id, the routes file
joined through the bus maps, or the routes file joined by the regions that contain each end of the route. A line left without
a route is drawn straight between its buses; each line keeps a geometry_source of route or straight. Plants go to the region that
contains them, else the nearest bus within --max-km. The pypsa-usa preset finds PyPSA-USA's files from its standard folder layout.
Column names are detected (override with the --*-col options). Inputs are only read. Writes run_data/<name>/run.gpkg in the
study, which build_map.py then adds to the map.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

import geopandas as gpd
import pandas as pd
from shapely import wkt
from shapely.ops import linemerge

import export_run as x

MAX_FILE_BYTES = 400_000_000
STORAGE_HINTS = ("battery", "phs", "storage", "pumped")
CANDIDATES = {
    "lat": ("latitude", "lat", "y"),
    "lon": ("longitude", "lon", "lng", "long", "x"),
    "carrier": ("carrier", "Fueltype", "fuel_type", "technology", "Technology", "fuel"),
    "capacity": ("p_nom_opt", "p_nom", "capacity_mw", "Capacity", "capacity", "summer_capacity_mw", "nameplate_capacity_mw"),
    "name": ("name", "Name", "plant_name_eia", "plant_name", "id"),
    "region": ("name", "Name", "bus", "id", "region", "index"),
    "wkt": ("WKT_geometry", "wkt", "geometry", "WKT"),
    "route_id": ("name", "id", "line", "Line", "line_id", "idx"),
    "route_bus0": ("bus0", "from_bus", "bus_0"),
    "route_bus1": ("bus1", "to_bus", "bus_1"),
}


def safe_file(path: Path, what: str) -> Path:
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f"{what} not found: {path}")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise SystemExit(f"{what} is over {MAX_FILE_BYTES // 1_000_000} MB: refusing to read {path.name}")
    return path


def pick(columns, kind: str, override: str | None, what: str) -> str:
    if override:
        if override not in columns:
            raise SystemExit(f"{what}: no column {override!r}; it has {', '.join(map(str, columns))}")
        return override
    for c in CANDIDATES[kind]:
        if c in columns:
            return c
    raise SystemExit(f"{what}: cannot tell which column is the {kind}; it has {', '.join(map(str, columns))}. Name it with the matching --*-col option")


def read_regions(files: list[Path], name_col: str | None) -> gpd.GeoDataFrame:
    parts = []
    for f in files:
        gdf = gpd.read_file(safe_file(f, "regions file"))
        gdf = gdf.set_crs(4326) if gdf.crs is None else gdf.to_crs(4326)
        col = pick(gdf.columns, "region", name_col, f.name)
        gdf = gdf.rename(columns={col: "name"})[["name", "geometry"]]
        gdf["kind"] = "offshore" if "offshore" in f.name.lower() else "onshore"
        gdf["name"] = gdf["name"].astype(str)
        parts.append(gdf)
    return gpd.GeoDataFrame(pd.concat(parts, ignore_index=True), crs=4326)


def clustered_regions(files: list[Path], buses, name_col: str | None) -> list[Path]:
    """The preset's region files, or their clustered siblings (`<name>_<n>.geojson`) when those are the ones that name every bus.

    PyPSA-USA keeps a zonal network's shapes beside the base-clustering ones, with the zone count added.
    """
    wanted = set(map(str, buses))
    def covers(group: list[Path]) -> bool:
        return bool(group) and wanted <= set(read_regions(group, name_col)["name"])
    if covers(files):
        return files
    suffixes = sorted({f.stem[len(files[0].stem):] for f in files[0].parent.glob(f"{files[0].stem}_*{files[0].suffix}")})
    for suffix in suffixes:
        group = [c for c in (f.with_name(f"{f.stem}{suffix}{f.suffix}") for f in files) if c.is_file() and c.resolve().parent == files[0].parent]
        if covers(group):
            print(f"regions: using {', '.join(c.name for c in group)}, which name the network's buses")
            return group
    return files


def read_routes(f: Path, a: argparse.Namespace) -> pd.DataFrame:
    f = safe_file(f, "routes file")
    if f.suffix.lower() in (".gpkg", ".geojson", ".json", ".shp"):
        g = gpd.read_file(f)
        g = g.set_crs(4326) if g.crs is None else g.to_crs(4326)
        raw = pd.DataFrame(g.drop(columns="geometry"))
        raw["_geom"] = list(g.geometry)
        return raw[[geom is not None for geom in raw["_geom"]]].copy()
    raw = pd.read_csv(f, low_memory=False)
    col = pick(raw.columns, "wkt", a.routes_wkt_col, f.name)
    raw = raw[raw[col].notna()].copy()
    raw["_geom"] = [wkt.loads(t) for t in raw[col]]
    return raw


def regional_end(point, regions: gpd.GeoDataFrame):
    hit = regions[regions.contains(point)]
    return hit["name"].iloc[0] if len(hit) else None


def route_lookup(n, routes: pd.DataFrame, a: argparse.Namespace, regions: gpd.GeoDataFrame | None) -> tuple[dict, str]:
    """Route for each line name of the network, and how it was found."""
    idc = a.routes_id_col or next((c for c in CANDIDATES["route_id"] if c in routes.columns), None)
    names = set(map(str, n.lines.index))
    if idc:
        by_id = {str(k): g for k, g in zip(routes[idc], routes["_geom"])}
        if len(names & set(by_id)) > 0.5 * max(len(names), 1):
            return {k: by_id[k] for k in names if k in by_id}, "the routes file, joined by line id"
    b0 = a.routes_bus0_col or next((c for c in CANDIDATES["route_bus0"] if c in routes.columns), None)
    b1 = a.routes_bus1_col or next((c for c in CANDIDATES["route_bus1"] if c in routes.columns), None)
    ends: list[tuple] = []
    how = ""
    if a.bus_map and b0 and b1:
        maps = []
        for f in a.bus_map:
            m = pd.read_csv(safe_file(f, "bus map"), low_memory=False)
            maps.append(dict(zip(m.iloc[:, 0].astype(str), m.iloc[:, 1].astype(str))))
        def go(v):
            v = str(v)
            for m in maps:
                v = m.get(v)
                if v is None:
                    return None
            return v
        ends = [(go(r[b0]), go(r[b1]), r["_geom"]) for _, r in routes.iterrows()]
        how = "the routes file, joined through the bus maps"
    elif regions is not None:
        ends = []
        for _, r in routes.iterrows():
            g = r["_geom"]
            first = g if g.geom_type == "LineString" else g.geoms[0]
            last = g if g.geom_type == "LineString" else g.geoms[-1]
            ends.append((regional_end(gpd.points_from_xy([first.coords[0][0]], [first.coords[0][1]])[0], regions),
                         regional_end(gpd.points_from_xy([last.coords[-1][0]], [last.coords[-1][1]])[0], regions), g))
        how = "the routes file, joined by the region that contains each end of a route"
    if not ends:
        return {}, "no usable join between the routes file and the network: lines drawn straight (give --bus-map or --regions, or --routes-id-col)"
    groups: dict[frozenset, list] = {}
    for e0, e1, g in ends:
        if e0 and e1 and e0 != e1:
            groups.setdefault(frozenset((e0, e1)), []).append(g)
    out = {}
    for name, r in n.lines.iterrows():
        key = frozenset((str(r["bus0"]), str(r["bus1"])))
        if key in groups:
            out[str(name)] = linemerge(groups[key]) if len(groups[key]) > 1 else groups[key][0]
    return out, how + " (the routes of every base line between the same two buses are combined)"


def add_routes(n, routes: pd.DataFrame, a: argparse.Namespace, regions) -> None:
    """Put the routes file's shapes on the lines that have none; the export keeps those that join their buses."""
    found, how = route_lookup(n, routes, a, regions)
    print(f"line routes: {how}")
    have = n.lines["geometry"] if "geometry" in n.lines.columns else pd.Series("", index=n.lines.index)
    n.lines["geometry"] = [g if isinstance(g, str) and len(g) > 5 else (found[str(i)].wkt if str(i) in found else "") for i, g in have.items()]


def plant_frames(n, a: argparse.Namespace, regions: gpd.GeoDataFrame | None):
    f = safe_file(a.plants, "plant list")
    d = gpd.read_file(f) if f.suffix.lower() in (".gpkg", ".geojson", ".shp") else pd.read_csv(f, low_memory=False)
    cols = d.columns
    ccol = pick(cols, "carrier", a.plant_carrier_col, f.name)
    pcol = pick(cols, "capacity", a.plant_capacity_col, f.name)
    ncol = next((c for c in CANDIDATES["name"] if c in cols), None)
    if isinstance(d, gpd.GeoDataFrame):
        pts = d.set_crs(4326) if d.crs is None else d.to_crs(4326)
        pts = pts.assign(geometry=pts.geometry.representative_point())
    else:
        la, lo = pick(cols, "lat", a.plant_lat_col, f.name), pick(cols, "lon", a.plant_lon_col, f.name)
        d = d.dropna(subset=[la, lo])
        pts = gpd.GeoDataFrame(d, geometry=gpd.points_from_xy(d[lo], d[la]), crs=4326)
    total = len(pts)
    pts = pts.dropna(subset=[ccol])
    pts = pts.assign(carrier=pts[ccol].astype(str), p_nom_opt=pd.to_numeric(pts[pcol], errors="coerce").fillna(0.0),
                     name=pts[ncol].astype(str) if ncol else pts.index.astype(str))
    pts = pts[["name", "carrier", "p_nom_opt", "geometry"]]
    if regions is not None:
        j = gpd.sjoin(pts, regions[["name", "geometry"]].rename(columns={"name": "bus"}), predicate="intersects", how="inner")
        j = j[~j.index.duplicated()].drop(columns="index_right")
    else:
        buses = gpd.GeoDataFrame({"bus": n.buses.index}, geometry=gpd.points_from_xy(n.buses["x"], n.buses["y"]), crs=4326)
        crs = pts.estimate_utm_crs()
        j = gpd.sjoin_nearest(pts.to_crs(crs), buses.to_crs(crs), max_distance=a.max_km * 1000, how="inner")
        j = j[~j.index.duplicated()].drop(columns="index_right").to_crs(4326)
    j = j[j["bus"].isin(n.buses.index)].copy()
    j["_xy"] = j.geometry.x.round(6).astype(str) + "," + j.geometry.y.round(6).astype(str)
    j = (j.groupby(["name", "carrier", "bus", "_xy"], as_index=False)
          .agg(p_nom_opt=("p_nom_opt", "sum"), geometry=("geometry", "first")).drop(columns="_xy"))
    j = gpd.GeoDataFrame(j, geometry="geometry", crs=4326)
    j["geometry_source"] = "point"
    storage = j["carrier"].str.lower().apply(lambda c: any(h in c for h in STORAGE_HINTS))
    return j[~storage].reset_index(drop=True), j[storage].reset_index(drop=True), total


def by_bus(n, sites: gpd.GeoDataFrame):
    df = sites.groupby(["bus", "carrier"], as_index=False)["p_nom_opt"].sum()
    df["p_nom"] = df["p_nom_opt"]
    return x._point_layer(n, df)


PRESET_DIR = Path(__file__).resolve().parent.parent / "presets"
COLUMN_OPTIONS = {"routes_id": "routes_id_col", "routes_wkt": "routes_wkt_col", "routes_bus0": "routes_bus0_col",
                  "routes_bus1": "routes_bus1_col", "region_name": "region_name_col", "plant_lat": "plant_lat_col",
                  "plant_lon": "plant_lon_col", "plant_carrier": "plant_carrier_col", "plant_capacity": "plant_capacity_col"}


def load_preset(name: str | None, config: Path | None) -> dict:
    if config:
        path = safe_file(config, "config file")
    else:
        x.check_study_name(name)
        path = PRESET_DIR / f"{name}.toml"
        if not path.is_file():
            raise SystemExit(f"no preset {name!r}: choose one of {', '.join(sorted(p.stem for p in PRESET_DIR.glob('*.toml')))}")
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def guess_preset(res: Path) -> str:
    """Guess the project from the folder layout: PyPSA-USA has geospatial/<region>/lines_gis.csv, PyPSA-Eur regions_onshore_base_s_*."""
    if (res / "geospatial").is_dir() and any((res / "geospatial").glob("*/lines_gis.csv")):
        return "pypsa-usa"
    if any(res.glob("regions_onshore_*base_s_*.geojson")) or any(res.glob("regions_onshore_elec_s_*.geojson")):
        return "pypsa-eur"
    return "plain"


def contained(res: Path, pattern: str) -> Path | None:
    """First match of a pattern under res, that cannot lead outside the folder except through a leading ../ the preset wrote."""
    hits = sorted(res.glob(pattern)) if any(c in pattern for c in "*?[") else ([res / pattern] if (res / pattern).exists() else [])
    return hits[0].resolve() if hits else None


def apply_preset(a: argparse.Namespace) -> None:
    """Fill in the file and column options a preset or config describes, where the command line gave none."""
    if not a.resources:
        raise SystemExit("--preset and --config need --resources <folder>")
    res = a.resources.expanduser().resolve()
    if not res.is_dir():
        raise SystemExit(f"{res} is not a folder")
    name = a.preset
    if name == "auto":
        name = guess_preset(res)
        print(f"preset auto: this looks like {name}")
    conf = load_preset(name, a.config)
    region = a.region
    if not region and conf.get("region_from"):
        found = sorted(d.name for d in (res / conf["region_from"]).parent.iterdir() if d.is_dir()) if (res / conf["region_from"]).parent.is_dir() else []
        region = found[0] if found else None
    if region:
        x.check_study_name(region)
    cluster = a.cluster
    if not cluster and conf.get("cluster_from"):
        rx = re.compile(conf["cluster_from"].replace("{region}", re.escape(region or "")))
        for f in sorted(p.relative_to(res).as_posix() for p in res.rglob("*") if p.is_file()):
            m = rx.search(f)
            if m:
                cluster = m.group(1)
                break
    if cluster:
        x.check_study_name(cluster)
    def fill(pattern: str) -> str:
        return pattern.replace("{region}", region or "").replace("{cluster}", cluster or "")
    files = conf.get("files", {})
    if not a.network and files.get("network"):
        a.network = next((c for c in (contained(res, fill(p)) for p in files["network"]) if c), None)
    if not a.lines_routes and files.get("lines_routes"):
        a.lines_routes = next((c for c in (contained(res, fill(p)) for p in files["lines_routes"]) if c), None)
    if not a.regions and files.get("regions"):
        a.regions = [c for c in (contained(res, fill(p)) for p in files["regions"]) if c] or None
    if not a.bus_map and files.get("bus_map"):
        found = [contained(res, fill(p)) for p in files["bus_map"]]
        a.bus_map = found if all(found) else None
    if not a.plants and files.get("plants"):
        a.plants = next((c for c in (contained(res, fill(p)) for p in files["plants"]) if c), None)
    for key, attr in COLUMN_OPTIONS.items():
        if conf.get("columns", {}).get(key) and not getattr(a, attr):
            setattr(a, attr, conf["columns"][key])
    print("preset files:", {k: (v.name if isinstance(v, Path) else [p.name for p in v] if v else None)
                            for k, v in (("network", a.network), ("lines_routes", a.lines_routes), ("regions", a.regions), ("bus_map", a.bus_map), ("plants", a.plants))})


def read_carrier_map(f: Path) -> dict[str, str]:
    """carrier,category rows (or carrier,#hex): a category is one of the colour scheme's names, such as solar or offshore wind."""
    out = {}
    for line in safe_file(f, "carrier map").read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        carrier, _, cat = line.partition(",")
        cat = cat.strip()
        if cat.startswith("#"):
            out[carrier.strip()] = cat
        elif cat.lower() in x.CATEGORY_COLORS:
            out[carrier.strip()] = x.CATEGORY_COLORS[cat.lower()]
        else:
            raise SystemExit(f"carrier map: {cat!r} is not a colour category ({', '.join(x.CATEGORY_COLORS)}) or a #rrggbb colour")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("network", nargs="?", type=Path, help="a PyPSA network file (.nc, .h5) or CSV folder")
    ap.add_argument("--preset", help="find the other files from a known project's folder layout: auto, plain, pypsa-usa, pypsa-eur (see presets/)")
    ap.add_argument("--config", type=Path, help="a TOML file describing your own workflow's files, like presets/example-config.toml")
    ap.add_argument("--resources", type=Path, help="with a preset or config: the folder the file patterns are relative to")
    ap.add_argument("--region", help="with a preset: the region folder (default: the first one)")
    ap.add_argument("--cluster", help="with a preset: the clustering label, such as s20 (default: from the files)")
    ap.add_argument("--carrier-map", type=Path, help="CSV of carrier,category (or carrier,#hex) for carrier names the colour scheme does not know")
    ap.add_argument("--lines-routes", type=Path, help="CSV of line routes (WKT geometry column)")
    ap.add_argument("--regions", type=Path, nargs="+", help="region polygon files")
    ap.add_argument("--plants", type=Path, help="plant list (CSV with latitude and longitude, or GeoPackage)")
    ap.add_argument("--bus-map", type=Path, nargs="+", help="two-column CSV(s) mapping the routes' bus ids to the network's buses, in order")
    ap.add_argument("--max-km", type=float, default=100.0, help="without regions, the farthest a plant may be from a bus (default 100)")
    for opt in ("routes-id-col", "routes-wkt-col", "routes-bus0-col", "routes-bus1-col", "region-name-col", "plant-lat-col", "plant-lon-col", "plant-carrier-col", "plant-capacity-col"):
        ap.add_argument(f"--{opt}", help="column name, when it is not detected")
    ap.add_argument("--name", help="folder name under the study's run_data (default: the network file's name)")
    ap.add_argument("--out", type=Path, help="run_data folder (default: the study's)")
    a = ap.parse_args()
    regions_given = bool(a.regions)
    if a.preset or a.config:
        apply_preset(a)
    if not a.network:
        raise SystemExit("give a network file, or a preset or config with --resources that finds one")
    if x.STUDY is None and a.out is None:
        raise SystemExit("set MANTA_STUDY to a study folder name under MANTA_STUDIES_DIR, or give --out")
    import pypsa
    netfile = Path(a.network).expanduser().resolve()
    if not netfile.exists():
        raise SystemExit(f"network not found: {netfile}")
    if netfile.is_file() and netfile.stat().st_size > MAX_FILE_BYTES:
        raise SystemExit(f"{netfile.name} is over {MAX_FILE_BYTES // 1_000_000} MB: refusing to read it")
    try:
        n = pypsa.Network(str(netfile))
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"pypsa could not read {netfile.name} as a network ({type(e).__name__}: {str(e)[:120]}). "
                         "It must be a PyPSA .nc or .h5 file, or a folder of PyPSA CSV files")
    if len(n.buses) == 0:
        raise SystemExit(f"{netfile.name} holds no buses: nothing to map")
    carrier_colors = read_carrier_map(a.carrier_map) if a.carrier_map else {}
    x.set_carrier_overrides(carrier_colors)
    xy = n.buses[["x", "y"]] if {"x", "y"} <= set(n.buses.columns) else None
    if xy is None or xy.isna().any(axis=None) or len(n.buses) == 0 or (len(n.buses) > 1 and not (xy.nunique() > 1).any()):
        raise SystemExit(f"{netfile.name}: the buses have no usable coordinates (x and y missing, empty or all the same), so there is nothing to map. "
                         "Add x (longitude) and y (latitude) to n.buses and save the network again")
    if not xy["x"].between(-180, 180).all() or not xy["y"].between(-90, 90).all():
        raise SystemExit(f"{netfile.name}: bus coordinates are outside longitude -180..180 and latitude -90..90: they must be degrees (EPSG:4326)")
    if a.regions and not regions_given:
        a.regions = clustered_regions(a.regions, n.buses.index, a.region_name_col)
    regions = read_regions(a.regions, a.region_name_col) if a.regions else None
    if regions is not None:
        matched = regions["name"].isin(n.buses.index).sum()
        print(f"regions: {len(regions)} read, {matched} named as a bus of the network")
        if not matched:
            print("warning: no region is named like a bus, so regions cannot join routes or plants; check --region-name-col")
            regions_for_join = None
        else:
            regions_for_join = regions
    else:
        regions_for_join = None
    routes = read_routes(a.lines_routes, a) if a.lines_routes else None
    if routes is not None:
        add_routes(n, routes, a, regions_for_join)
    replace = {}
    if regions is not None:
        replace["regions"] = lambda n_: regions
    notes = []
    seen_carriers: set[str] = set()
    for table in (n.generators, n.storage_units, n.stores, n.links):
        if len(table) and "carrier" in table.columns:
            seen_carriers |= set(table["carrier"].dropna().astype(str))
    if not len(n.generators) and a.plants:
        gens, stor, total = plant_frames(n, a, regions_for_join)
        replace.update({"generators_by_bus": lambda n_: by_bus(n_, gens) if len(gens) else None,
                        "generator_points": lambda n_: gens, "generator_sites": lambda n_: None,
                        "storage_by_bus": lambda n_: by_bus(n_, stor) if len(stor) else None,
                        "storage_sites": lambda n_: stor if len(stor) else None})
        notes.append(f"plants: {len(gens)} generators and {len(stor)} storage units placed, from {total} in the list")
        seen_carriers = set(gens["carrier"]) | set(stor["carrier"])
    elif not len(n.generators):
        notes.append("the network has no generators and no plant list was given: no plants drawn")
    name = a.name or netfile.stem
    x.check_study_name(name)
    out_root = a.out or x.STUDY / "run_data"
    periods = [int(p) for p in n.investment_periods] if len(n.investment_periods) else []
    x.write_layers(n, out_root / name, name, periods[0] if periods else None, periods, None, replace,
                   {"carrier_colors": carrier_colors, "source": "pypsa network file"})
    print(f"network {netfile.name}: {len(n.buses)} buses, {len(n.lines)} lines, {len(n.generators)} generators in the file")
    for line in notes:
        print(line)
    unmapped = sorted(c for c in seen_carriers if c and x.carrier_color(c) == x.OTHER_COLOR)
    print("carriers drawn gray (no colour category; map them with --carrier-map): " + (", ".join(unmapped) or "none"))


if __name__ == "__main__":
    sys.exit(main())
