#!/usr/bin/env python
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Noah Mitchell-Ward
"""Export one finished Manta run to a GeoPackage, and optionally to a RustGIS project.

    .venv/bin/python scripts/export_run.py RUN_UUID [--period 2050] [--add-to-project]
    .venv/bin/python scripts/export_run.py --watch [--interval 60]

Writes run_data/<run_uuid>/run.gpkg (inside the project's folder, so the open app may read it without asking) with the layers buses, lines_links,
generators_by_bus, storage_by_bus and regions (the last only when the network
holds shapes). Everything is in EPSG:4326.

The S3 credentials are read from Manta's backend/.env when the script runs (MANTA_ENV overrides the path).
The API login defaults to Manta's documented local-development account, which is how Manta itself is set up for local use;
set MANTA_USER and MANTA_PASSWORD for any other Manta.
Other settings: MANTA_API (default http://localhost:8000/v1), MANTA_S3_ENDPOINT, RUSTGIS_CLI, RUSTGIS_RELAY_PORT.
They are passed to datarecord and never printed or written anywhere else.
"""

from __future__ import annotations

import argparse
import os
import json
import math
import re
import shutil
import socket
import subprocess
import sys
import time
import warnings
from pathlib import Path
from urllib.parse import urlparse

import geopandas as gpd
import pandas as pd
import requests
from shapely import wkt
from shapely import make_valid, union_all
from shapely.geometry import LineString, Point, Polygon

warnings.filterwarnings("ignore")

HERE = Path(__file__).resolve().parent.parent
STUDIES = Path(os.environ.get("MANTA_STUDIES_DIR") or HERE.parent / "studies")


UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def check_run_id(run_uuid: str) -> str:
    """A run id is a UUID; anything else could reach outside the run's folder or Manta's URL path."""
    if not UUID_RE.fullmatch(run_uuid):
        raise SystemExit(f"{run_uuid!r} is not a run id (a UUID such as 123e4567-e89b-12d3-a456-426614174000)")
    return run_uuid


def check_study_name(name: str) -> str:
    """A study name is one plain folder name, never a path."""
    if not NAME_RE.fullmatch(name) or ".." in name:
        raise SystemExit(f"{name!r} is not a study folder name: use letters, digits, '.', '_' and '-' only")
    return name


def study_dir(name: str) -> Path:
    """The folder that holds a study's map.rgis, view.json, run_data/ and backups/: <study>/outputs when that exists, else the study folder itself."""
    folder = STUDIES / check_study_name(name)
    return folder / "outputs" if (folder / "outputs").is_dir() else folder


def pick_study() -> Path | None:
    """The study's project folder (see study_dir): MANTA_STUDY, or the only study folder when there is just one, else None."""
    name = os.environ.get("MANTA_STUDY")
    if name:
        return study_dir(name)
    found = [d for d in STUDIES.iterdir() if d.is_dir()] if STUDIES.is_dir() else []
    if len(found) == 1:
        return study_dir(found[0].name)
    return None


STUDY = pick_study()
MANTA_ENV = Path(os.environ.get("MANTA_ENV", HERE.parent / "manta" / "backend" / ".env"))
API = os.environ.get("MANTA_API", "http://localhost:8000/v1").rstrip("/")
# Manta's own local-development login, documented in its install guide; override for any other Manta.
USER = os.environ.get("MANTA_USER", "manta-admin")
PASSWORD = os.environ.get("MANTA_PASSWORD", "manta-admin")
RUSTGIS = Path(os.environ.get("RUSTGIS_CLI") or shutil.which("rustgis-cli") or Path.home() / ".local/bin/rustgis-cli")
RELAY_PORT = int(os.environ.get("RUSTGIS_RELAY_PORT", "8767"))
BASE_PROJECT = STUDY / "map.rgis" if STUDY else None
FINISHED = "COMPLETED"
HIFLD_NAME = "HIFLD US Transmission Lines (lower 48)"
REACH_KM = 5.0
MAX_SHADED_ZONES = 40
#: Muted zone fills (r,g,b) for the dark basemap, kept apart from the saturated generator colours.
ZONE_SHADES = ["88,108,170", "96,150,120", "150,110,160", "170,130,90", "80,140,160", "160,95,105", "130,130,140", "140,150,80"]


S3_NAMES = ("S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_PORT")


def read_env() -> dict[str, str]:
    """Manta's S3 settings: the process environment wins over the lines of MANTA_ENV (backend/.env)."""
    env: dict[str, str] = {}
    if MANTA_ENV.exists():
        for line in MANTA_ENV.read_text().splitlines():
            m = re.match(r"\s*([A-Z0-9_]+)\s*=\s*(.*)", line)
            if m:
                env[m[1]] = m[2].strip().strip("\"'")
    for name in (*S3_NAMES, "MANTA_S3_ENDPOINT"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    missing = [n for n in ("S3_ACCESS_KEY", "S3_SECRET_KEY") if n not in env]
    if missing or ("S3_PORT" not in env and "MANTA_S3_ENDPOINT" not in env):
        raise SystemExit(
            f"Manta's S3 settings are missing ({', '.join(missing) or 'S3_PORT or MANTA_S3_ENDPOINT'}). "
            f"Point MANTA_ENV at Manta's backend/.env (now {MANTA_ENV}) or set S3_ACCESS_KEY, S3_SECRET_KEY "
            "and S3_PORT (or MANTA_S3_ENDPOINT) in the environment.")
    return env


def warn_if_plain_http() -> None:
    """The login and results cross the network in clear text when MANTA_API is http and not this machine."""
    u = urlparse(API)
    if u.scheme != "https" and u.hostname not in ("localhost", "127.0.0.1", "::1"):
        print(f"warning: {API} is plain http to another machine: the Manta login and results are not encrypted. "
              "Use https or a tunnel.", file=sys.stderr)


def login() -> dict[str, str]:
    warn_if_plain_http()
    try:
        r = requests.post(f"{API}/auth/login", json={"username": USER, "password": PASSWORD}, timeout=30)
    except requests.ConnectionError:
        raise SystemExit(f"Manta's API is not reachable at {API}: start Manta, or set MANTA_API")
    if r.status_code in (401, 403, 422):
        raise SystemExit(f"Manta refused the login for {USER!r} ({r.status_code}): set MANTA_USER and MANTA_PASSWORD")
    r.raise_for_status()
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def get_run(headers: dict, run_uuid: str) -> dict:
    check_run_id(run_uuid)
    r = requests.get(f"{API}/runs/{run_uuid}", headers=headers, timeout=30)
    if r.status_code == 404:
        raise SystemExit(f"Manta has no run {run_uuid} (404 from {API}/runs/...): check the id and that you are logged in as its owner")
    r.raise_for_status()
    return r.json()


def result_revision(headers: dict, run: dict) -> str | None:
    """The run's result revision: its own field, else the output of the last step that completed (this Manta leaves the field empty for some playbooks)."""
    if run.get("result_revision_uuid"):
        return run["result_revision_uuid"]
    r = requests.get(f"{API}/runs/{run['uuid']}/steps", headers=headers, timeout=30)
    if r.status_code != 200:
        return None
    done = [st for st in r.json().get("steps", []) if st.get("status") == "COMPLETED" and (st.get("output") or {}).get("revision_uuid")]
    return done[-1]["output"]["revision_uuid"] if done else None


def open_record(run: dict):
    """The record at the run's result revision, read only."""
    import datarecord as dr
    from datarecord.tools.pypsa import PyPSA

    env = read_env()
    ws = dr.Workspace(
        credentials=dr.S3Credentials(
            key_id=env["S3_ACCESS_KEY"],
            secret=env["S3_SECRET_KEY"],
            endpoint=env.get("MANTA_S3_ENDPOINT") or "http://localhost:%s" % env["S3_PORT"],
            url_style="path",
        )
    )
    try:
        store_url, revision = run["data_record"]["store_url"], run["result_revision_uuid"]
    except (KeyError, TypeError):
        raise SystemExit("this run has no data_record.store_url or result_revision_uuid: it may not have finished, or this Manta's API differs from the one the tools were tested with")
    store = ws.store(store_url)
    list(store.revisions())
    return store.revision(revision).record, PyPSA


def build_network(run: dict, period: int | None):
    record, PyPSA = open_record(run)
    periods = sorted(int(p) for p in record.dimensions["period"].df()["period"])
    period = period or periods[-1]
    n = PyPSA.build(record.select(period=[period]))
    return n, period, periods


def _point_layer(n, df: pd.DataFrame) -> gpd.GeoDataFrame:
    xy = n.buses.loc[df["bus"], ["x", "y"]]
    return gpd.GeoDataFrame(
        df, geometry=[Point(x, y) for x, y in zip(xy["x"], xy["y"])], crs=4326
    )


def _col(df: pd.DataFrame, name: str, default=None):
    """A column's values, or the default for every row where the network does not have the column."""
    return df[name].values if name in df.columns else [default] * len(df)


def _capacity(df: pd.DataFrame, nom: str) -> pd.Series:
    """The optimised capacity, or the installed one where the network was not solved or the unit is not extendable."""
    installed = df[nom] if nom in df.columns else pd.Series(0.0, index=df.index)
    if f"{nom}_opt" not in df.columns:
        return installed
    opt = df[f"{nom}_opt"]
    extendable = df[f"{nom}_extendable"].astype(bool) if f"{nom}_extendable" in df.columns else pd.Series(False, index=df.index)
    return opt.where(opt.fillna(0) != 0, installed.where(~extendable, opt))


def layer_buses(n) -> gpd.GeoDataFrame:
    b = n.buses
    price = n.buses_t.marginal_price
    w = n.snapshot_weightings.generators
    df = pd.DataFrame(
        {
            "bus": b.index,
            "carrier": _col(b, "carrier", ""),
            "country": _col(b, "country", ""),
            "v_nom": _col(b, "v_nom"),
            "mean_price": price.mean().reindex(b.index).values,
            "peak_price": price.max().reindex(b.index).values,
        }
    )
    shed = n.buses_t["p_shed"] if "p_shed" in n.buses_t.keys() else None
    if shed is not None and len(shed.columns):
        df["shed_mwh"] = (shed.mul(w, axis=0)).sum().reindex(b.index).fillna(0).values
    return _point_layer(n, df)


def _route(table: pd.DataFrame, name: str):
    """The line's real route from its WKT geometry, or None where it has none."""
    text = table["geometry"].get(name) if "geometry" in table.columns else None
    return wkt.loads(text) if isinstance(text, str) and len(text) > 5 else None


def _reaches(route, n, bus0: str, bus1: str) -> bool:
    """Whether the route has an end at each of its two buses (within REACH_KM).

    A zonal model can carry a bundle of lines from a finer grid that stop short of its buses;
    that is not the branch's route.
    """
    parts = getattr(route, "geoms", [route])
    ends = [c for part in parts for c in (part.coords[0], part.coords[-1])]
    for bus in (bus0, bus1):
        x, y = n.buses.at[bus, "x"], n.buses.at[bus, "y"]
        km = min(math.hypot((lon - x) * 111.32 * math.cos(math.radians(y)), (lat - y) * 110.57) for lon, lat in (c[:2] for c in ends))
        if km > REACH_KM:
            return False
    return True


#: How near a two-point line's ends must be to the buses to count as just the connector between them.
CONNECTOR_KM = 0.1


def _km_to_bus(n, bus: str, point) -> float:
    x, y = n.buses.at[bus, "x"], n.buses.at[bus, "y"]
    return math.hypot((point[0] - x) * 111.32 * math.cos(math.radians(y)), (point[1] - y) * 110.57)


def _is_connector(route, n, bus0: str, bus1: str) -> bool:
    """Whether the shape is only a straight line from one bus to the other, which says nothing about a route."""
    parts = getattr(route, "geoms", [route])
    if len(parts) != 1 or len(parts[0].coords) != 2:
        return False
    a, b = parts[0].coords
    return any(_km_to_bus(n, bus0, p) <= CONNECTOR_KM and _km_to_bus(n, bus1, q) <= CONNECTOR_KM for p, q in ((a, b), (b, a)))


def _own_route(n, table: pd.DataFrame, name: str, bus0: str, bus1: str):
    """The branch's real route, or None where it has none, only a stray shape or only a straight connector."""
    route = _route(table, name)
    if route is None or not _reaches(route, n, bus0, bus1) or _is_connector(route, n, bus0, bus1):
        return None
    return route


def zone_areas(n, regions: gpd.GeoDataFrame | None) -> dict | None:
    """Each bus's zone polygon when the model is zonal, else None.

    Zonal means every bus has an area of its own and no branch has a route that joins its buses.
    """
    if regions is None or not len(n.buses):
        return None
    land = regions
    if "type" in land.columns:
        land = land[land["type"] != "offshore"]
    if "kind" in land.columns:
        land = land[land["kind"] != "country"]
    if not set(n.buses.index) <= set(land["name"]):
        return None
    for table in (n.lines, n.links):
        for name, r in table.iterrows():
            if _own_route(n, table, name, r["bus0"], r["bus1"]) is not None:
                return None
    return {bus: union_all([make_valid(g) for g in land[land["name"] == bus].geometry]) for bus in n.buses.index}


def centre_buses(n, zones: dict) -> None:
    """Draw each zone's bus at the middle of its zone rather than wherever the clustering put it."""
    for bus, area in zones.items():
        point = area.centroid if area.contains(area.centroid) else area.representative_point()
        n.buses.loc[bus, ["x", "y"]] = [point.x, point.y]


def _polygons(area) -> list:
    if area.geom_type == "Polygon":
        return [area]
    return [p for part in getattr(area, "geoms", []) for p in _polygons(part)]


def _without_specks(area, smallest: float = 0.02):
    """The area without holes or fragments under `smallest` square degrees, which draw as stray dashes."""
    kept = [Polygon(p.exterior, [r for r in p.interiors if Polygon(r).area >= smallest]) for p in _polygons(area) if p.area >= smallest]
    return union_all(kept) if kept else area


def shade_zones(regions: gpd.GeoDataFrame, zones: dict) -> gpd.GeoDataFrame:
    """A fill colour per zone, different from its neighbours'; offshore parts get a fainter one."""
    shade: dict[str, str] = {}
    for bus in sorted(zones):
        near = zones[bus].buffer(0.05)
        taken = {shade[o] for o in shade if near.intersects(zones[o])}
        used = list(shade.values())
        free = [c for c in ZONE_SHADES if c not in taken] or ZONE_SHADES
        shade[bus] = min(free, key=used.count)
    out = regions.copy()
    out["geometry"] = [_without_specks(make_valid(g)) for g in out.geometry]
    offshore = out["type"].eq("offshore") if "type" in out.columns else pd.Series(False, index=out.index)
    out["shade"] = [f"{shade[name]},{45 if off else 85}" if name in shade else "90,120,160,25" for name, off in zip(out["name"], offshore)]
    return out


def merge_pairs(n, branches: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """One straight bus-to-bus line per zone pair and carrier, keeping each direction's capacity and use."""
    pairs = branches[["bus0", "bus1"]].astype(str)
    branches = branches.assign(a=pairs.min(axis=1), b=pairs.max(axis=1))
    rows = []
    for (a, b, carrier), group in branches.groupby(["a", "b", "carrier"], sort=True):
        forward = group[group["bus0"] == a]
        reverse = group[group["bus0"] != a]
        net = [f if bus0 == a else -f for bus0, f in zip(group["bus0"], group["mean_flow_mw"]) if pd.notna(f)]
        rows.append(
            {
                "component": "/".join(sorted(set(group["component"]))),
                "name": f"{a} - {b}",
                "carrier": carrier,
                "bus0": a,
                "bus1": b,
                "s_nom": group["s_nom"].max(),
                "s_nom_opt": group["s_nom_opt"].max(),
                "added_mw": group["added_mw"].max(),
                "capacity_forward_mw": forward["s_nom_opt"].max(),
                "capacity_reverse_mw": reverse["s_nom_opt"].max(),
                "mean_flow_mw": sum(net) if net else None,
                "mean_abs_flow_mw": group["mean_abs_flow_mw"].sum(min_count=1),
                "max_abs_flow_mw": group["max_abs_flow_mw"].max(),
                "utilisation_forward": forward["utilisation"].max(),
                "utilisation_reverse": reverse["utilisation"].max(),
                "utilisation": group["utilisation"].max(),
                "branches": len(group),
                "geometry_source": "bus-to-bus",
                "geometry": LineString([(n.buses.at[a, "x"], n.buses.at[a, "y"]), (n.buses.at[b, "x"], n.buses.at[b, "y"])]),
            }
        )
    out = gpd.GeoDataFrame(rows, crs=4326)
    for col in out.columns.difference(["component", "name", "carrier", "bus0", "bus1", "geometry_source", "geometry"]):
        out[col] = pd.to_numeric(out[col])
    return out


def layer_lines_links(n) -> gpd.GeoDataFrame:
    """Lines and links. A branch keeps its route when that joins its two buses, else it is a straight line between them."""
    rows = []
    caps = {"Line": _capacity(n.lines, "s_nom"), "Link": _capacity(n.links, "p_nom")}
    for comp, table, flows, cap, cap_opt in (
        ("Line", n.lines, n.lines_t.p0, "s_nom", "s_nom_opt"),
        ("Link", n.links, n.links_t.p0, "p_nom", "p_nom_opt"),
    ):
        for name, r in table.iterrows():
            f = flows[name] if name in flows else None
            opt = caps[comp][name]
            route = _own_route(n, table, name, r["bus0"], r["bus1"])
            rows.append(
                {
                    "component": comp,
                    "name": name,
                    "carrier": r.get("carrier", ""),
                    "bus0": r["bus0"],
                    "bus1": r["bus1"],
                    "s_nom": r[cap],
                    "s_nom_opt": opt,
                    "added_mw": opt - r[cap],
                    "mean_flow_mw": None if f is None else f.mean(),
                    "mean_abs_flow_mw": None if f is None else f.abs().mean(),
                    "max_abs_flow_mw": None if f is None else f.abs().max(),
                    "utilisation": None if f is None or not opt else f.abs().mean() / opt,
                    "geometry_source": "route" if route is not None else "straight",
                    "geometry": route if route is not None else LineString(
                        [
                            (n.buses.at[r["bus0"], "x"], n.buses.at[r["bus0"], "y"]),
                            (n.buses.at[r["bus1"], "x"], n.buses.at[r["bus1"], "y"]),
                        ]
                    ),
                }
            )
    return gpd.GeoDataFrame(rows, crs=4326) if rows else None


def layer_generators(n) -> gpd.GeoDataFrame | None:
    g = n.generators
    if not len(g):
        return None
    w = n.snapshot_weightings.generators
    energy = n.generators_t.p.mul(w, axis=0).sum() / 1000.0
    df = pd.DataFrame(
        {"bus": g["bus"].values, "carrier": _col(g, "carrier", ""),
         "p_nom": g["p_nom"].values, "p_nom_opt": _capacity(g, "p_nom").values,
         "energy_gwh": energy.reindex(g.index).values}
    )
    df = df.groupby(["bus", "carrier"], as_index=False).sum()
    return _point_layer(n, df)


def layer_storage(n) -> gpd.GeoDataFrame | None:
    parts = []
    su = n.storage_units
    if len(su):
        parts.append(pd.DataFrame({"bus": su["bus"].values, "carrier": _col(su, "carrier", ""),
                                   "p_nom_opt": _capacity(su, "p_nom").values, "e_nom_opt": 0.0}))
    st = n.stores
    if len(st):
        parts.append(pd.DataFrame({"bus": st["bus"].values, "carrier": _col(st, "carrier", ""),
                                   "p_nom_opt": 0.0, "e_nom_opt": _capacity(st, "e_nom").values}))
    if not parts:
        return None
    df = pd.concat(parts).groupby(["bus", "carrier"], as_index=False).sum()
    return _point_layer(n, df)


def _sites(n, table: pd.DataFrame, columns: dict[str, pd.Series]) -> gpd.GeoDataFrame:
    """One row per unit with the geometry it has: its own polygon or point, else a point at its bus."""
    rows = []
    cap = _capacity(table, "p_nom")
    for name, r in table.iterrows():
        text = r.get("geometry")
        shape = wkt.loads(text) if isinstance(text, str) and len(text) > 5 else None
        source = "polygon" if shape is not None and shape.geom_type != "Point" else "point"
        if shape is None:
            shape = Point(n.buses.at[r["bus"], "x"], n.buses.at[r["bus"], "y"])
            source = "bus"
        rows.append({"name": name, "bus": r["bus"], "carrier": r.get("carrier", ""),
                     "p_nom_opt": cap[name], **{k: v.get(name) for k, v in columns.items()},
                     "geometry_source": source, "geometry": shape})
    return gpd.GeoDataFrame(rows, crs=4326)


def layer_generator_sites(n) -> gpd.GeoDataFrame:
    energy = n.generators_t.p.mul(n.snapshot_weightings.generators, axis=0).sum() / 1000.0
    return _sites(n, n.generators, {"energy_gwh": energy})


def layer_generator_polygons(n) -> gpd.GeoDataFrame | None:
    if not len(n.generators):
        return None
    sites = layer_generator_sites(n)
    return sites[sites["geometry_source"] == "polygon"]


def layer_generator_points(n) -> gpd.GeoDataFrame | None:
    if not len(n.generators):
        return None
    sites = layer_generator_sites(n)
    return sites[sites["geometry_source"] != "polygon"]


def layer_storage_sites(n) -> gpd.GeoDataFrame | None:
    return _sites(n, n.storage_units, {}) if len(n.storage_units) else None


def layer_regions(n) -> gpd.GeoDataFrame | None:
    shapes = getattr(n, "shapes", None)
    if shapes is None or not len(shapes):
        return None
    out = shapes.rename(columns={"idx": "name", "component": "kind"}).reset_index(drop=True)
    return out.set_crs(4326, allow_override=True) if out.crs is None else out.to_crs(4326)


def export_run(run_uuid: str, out_root: Path, period: int | None = None) -> Path:
    check_run_id(run_uuid)
    headers = login()
    run = get_run(headers, run_uuid)
    run["result_revision_uuid"] = result_revision(headers, run)
    if run["status"] != FINISHED or not run["result_revision_uuid"]:
        raise SystemExit(f"run {run_uuid} is {run['status']}, with no results to export")
    n, period, periods = build_network(run, period)
    return write_layers(n, out_root / run_uuid, run_uuid, period, periods, run["result_revision_uuid"])


def write_layers(n, out: Path, label: str, period, periods, revision: str | None, replace: dict | None = None, extra_meta: dict | None = None) -> Path:
    """Write the map layers of a PyPSA network to out/run.gpkg, with out/meta.json listing them.

    replace maps a layer name to a function of the network that builds that layer instead of the default one.
    """
    out.mkdir(parents=True, exist_ok=True)
    gpkg = out / "run.gpkg"
    gpkg.unlink(missing_ok=True)
    built, missing = [], []
    regions = (replace or {}).get("regions", layer_regions)(n)
    zones = zone_areas(n, regions)
    if zones:
        centre_buses(n, zones)
        if len(zones) <= MAX_SHADED_ZONES:
            regions = shade_zones(regions, zones)
    for name, fn in (
        ("buses", layer_buses),
        ("lines_links", layer_lines_links),
        ("generators_by_bus", layer_generators),
        ("storage_by_bus", layer_storage),
        ("generator_sites", layer_generator_polygons),
        ("generator_points", layer_generator_points),
        ("storage_sites", layer_storage_sites),
        ("regions", None),
    ):
        gdf = regions if name == "regions" else (replace or {}).get(name, fn)(n)
        if name == "lines_links" and zones and gdf is not None and len(gdf):
            gdf = merge_pairs(n, gdf)
        if gdf is None or not len(gdf):
            missing.append(name)
            continue
        gdf.to_file(gpkg, layer=name, driver="GPKG")
        built.append(f"{name} ({len(gdf)})")
        if "geometry_source" in gdf.columns:
            built[-1] += " " + ", ".join(f"{k} {v}" for k, v in gdf["geometry_source"].value_counts().items())
    (out / "meta.json").write_text(
        json.dumps({"run": label, "period": period, "periods_in_record": periods,
                    "revision": revision, "zonal": bool(zones), "layers": built, "not_built": missing, **(extra_meta or {})}, indent=2)
    )
    print(f"{label}: period {period}; wrote {gpkg}: {', '.join(built)}"
          + (f"; not built: {', '.join(missing)}" if missing else ""))
    return gpkg




class Live:
    """The open RustGIS desktop app, driven through its own agent connection (rustgis-cli mcp --attach).

    Commands run in the open project, so the map updates by itself and RustGIS
    shows no "changed on disk" box. The app's "Connected agent access" level applies.
    """

    def __init__(self) -> None:
        self.p = subprocess.Popen([str(RUSTGIS), "mcp", "--attach"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self._id = 0
        self._call("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                  "clientInfo": {"name": "manta-export", "version": "1"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.p.stdin.flush()

    def _call(self, method: str, params: dict) -> dict:
        self._id += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        reply = json.loads(self.p.stdout.readline())
        if "error" in reply:
            raise RuntimeError(f"RustGIS: {reply['error']}")
        return reply["result"]

    def tool(self, name: str, arguments: dict) -> dict:
        result = self._call("tools/call", {"name": name, "arguments": arguments})
        text = "".join(c.get("text", "") for c in result.get("content", []) if c["type"] == "text")
        if result.get("isError"):
            raise RuntimeError(f"RustGIS {name}: {text[:400]}")
        try:
            return json.loads(text)
        except ValueError:
            return {"text": text}

    def command(self, cid: str, params: dict) -> dict:
        return self.tool("run_command", {"command": cid, "params": params})

    def project(self) -> dict:
        return self.tool("list_layers", {})

    def close(self) -> None:
        self.p.terminate()


def live_available() -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", RELAY_PORT)) == 0


def open_live(project: Path) -> Live | None:
    """The live app, when it is running with this project open; else None."""
    if not live_available():
        return None
    live = Live()
    info = live.project()
    if Path(info.get("path") or "").resolve() != project.resolve():
        live.close()
        return None
    return live


def remove_run_layers(live: Live, tag: str) -> None:
    """Take the run's layers out of the open project before the GeoPackage under them is rewritten."""
    prefix = f"Manta {tag} "
    names = [l["name"] for l in live.project()["layers"] if l["name"].startswith(prefix)]
    if names:
        live.command("layer.remove", {"layer": names})


def _quantiles(gpkg: Path, layer: str, column: str) -> tuple[float, float] | None:
    """The two terciles of a column, or None when the column holds no numbers (a network that was never solved)."""
    values = gpd.read_file(gpkg, layer=layer)[column].dropna()
    if values.empty:
        return None
    return float(values.quantile(1 / 3)), float(values.quantile(2 / 3))


CARRIER_COLORS = [
    ("solar", "#FFD500"),
    ("pv", "#FFD500"),
    ("photovoltaic", "#FFD500"),
    ("offwind", "#0B5D1E"),
    ("offshore", "#0B5D1E"),
    ("wind", "#2EAD4B"),
    ("nuclear", "#FF69B4"),
    ("ror", "#2BB3A8"),
    ("hydro", "#008080"),
    ("reservoir", "#008080"),
    ("coal", "#000000"),
    ("lignite", "#000000"),
    ("geothermal", "#FF8C00"),
    ("oil", "#8B0000"),
    ("biomass", "#8B5A2B"),
    ("biogas", "#8B5A2B"),
    ("bioenergy", "#8B5A2B"),
    ("waste", "#8B5A2B"),
    ("msw", "#8B5A2B"),
    ("municipal solid", "#8B5A2B"),
    ("H2", "#4B0082"),
    ("hydrogen", "#4B0082"),
    ("gas", "#D62728"),
    ("CCGT", "#D62728"),
    ("OCGT", "#D62728"),
    ("battery", "#8E44AD"),
    ("PHS", "#8E44AD"),
    ("pumped", "#8E44AD"),
    ("storage", "#8E44AD"),
]
OTHER_COLOR = "#999999"
CATEGORY_COLORS = {
    "solar": "#FFD500", "wind": "#2EAD4B", "offshore wind": "#0B5D1E", "geothermal": "#FF8C00", "oil": "#8B0000", "storage": "#8E44AD", "nuclear": "#FF69B4",
    "hydro": "#008080", "ror": "#2BB3A8", "gas": "#D62728", "coal": "#000000", "biomass": "#8B5A2B",
    "hydrogen": "#4B0082", "other": OTHER_COLOR,
}
CARRIER_OVERRIDES: dict[str, str] = {}


def set_carrier_overrides(mapping: dict[str, str]) -> None:
    """Colours for carrier names the table does not know: name -> colour, from a model's own carrier-map file."""
    CARRIER_OVERRIDES.clear()
    CARRIER_OVERRIDES.update({str(k).lower(): v for k, v in mapping.items()})


def carrier_color(carrier: str) -> str:
    """The colour scheme. The first rule that matches the carrier name wins, else other (grey).

    Order matters: offshore wind is tried before wind, and run-of-river before hydro.
    Pumped hydro storage (PHS) counts as storage, not hydro.
    """
    name = carrier.lower()
    if name in CARRIER_OVERRIDES:
        return CARRIER_OVERRIDES[name]
    for key, colour in CARRIER_COLORS:
        if key == "ror":
            hit = name == "ror" or name.startswith("ror-") or "run-of-river" in name or "run of river" in name
        else:
            hit = key.lower() in name
        if hit:
            return colour
    return OTHER_COLOR


def _rgba(hex_colour: str, alpha: int) -> str:
    h = hex_colour.lstrip("#")
    return "%d,%d,%d,%d" % (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), alpha)


def _sql_text(value: str) -> str:
    """A string literal for RustGIS's expressions, with quotes doubled so a carrier name cannot end it early."""
    return "'" + str(value).replace("'", "''") + "'"


def carrier_fill(carriers, alpha: int = 12) -> str:
    """A CASE expression giving each carrier its colour."""
    by_colour: dict[str, list[str]] = {}
    for c in carriers:
        by_colour.setdefault(carrier_color(c), []).append(c)
    whens = "".join(
        "WHEN \"carrier\" IN (%s) THEN '%s' " % (",".join(_sql_text(c) for c in cs), _rgba(colour, alpha))
        for colour, cs in by_colour.items()
    )
    return f"CASE {whens}ELSE '{_rgba(OTHER_COLOR, alpha)}' END"


def size_commands(gpkg: Path, layer: str, table: str, field: str = "p_nom_opt") -> list[tuple[str, dict]]:
    """Size the points by a field, unless every row has the same value, which RustGIS cannot scale."""
    values = gpd.read_file(gpkg, layer=table)[field].dropna()
    if values.nunique() < 2:
        return []
    return [("layer.sizeBy", {"layer": layer, "field": field})]


def carrier_class_styles(gpkg: Path, layer: str, table: str) -> list[tuple[str, dict]]:
    """Give each carrier of a Unique Values layer its colour."""
    carriers = gpd.read_file(gpkg, layer=table)["carrier"].dropna().unique()
    return [("layer.classStyle", {"layer": layer, "value": c, "label": CARRIER_LABELS.get(c, c), "color": carrier_color(c),
                                  "outline": "#FFFFFF" if carrier_color(c) == "#000000" else "#EEEEEE"})
            for c in carriers]


#: Legend names for carrier codes; a carrier not listed keeps its own name.
CARRIER_LABELS = {
    "CCGT": "Gas, combined cycle", "OCGT": "Gas, combustion turbine", "coal": "Coal", "nuclear": "Nuclear", "oil": "Oil",
    "biomass": "Biomass", "hydro": "Hydro", "ror": "Run-of-river hydro", "onwind": "Onshore wind", "solar": "Solar",
    "offwind_floating": "Offshore wind, floating", "offwind-ac": "Offshore wind, AC", "offwind-dc": "Offshore wind, DC",
    "battery": "Battery", "PHS": "Pumped hydro storage", "geothermal": "Geothermal",
    "offwind-float": "Offshore wind, floating", "solar-hsat": "Solar, tracking", "H2": "Hydrogen",
}


def legend_commands(layer: str, expression: str, present, classes: list[tuple[str, str, str, str]]) -> list[tuple[str, dict]]:
    """Unique Values by an expression, so the layer's legend lists each class by name.

    classes is (value, legend label, colour, outline) in legend order; RustGIS orders classes by value and cannot style a
    value no feature has, so only the values in present are styled.
    """
    cmds = [("layer.symbology", {"layer": layer, "type": "unique", "expression": expression})]
    cmds += [("layer.classStyle", {"layer": layer, "value": value, "label": label, "color": colour, "outline": outline})
             for value, label, colour, outline in classes if value in present]
    return cmds


#: Link colour from unused to fully used, as (share of capacity, r, g, b); chosen to read on the dark basemap.
USE_RAMP = [(0.0, 43, 140, 255), (0.25, 55, 208, 192), (0.5, 255, 225, 77), (0.75, 255, 154, 46), (1.0, 255, 46, 77)]
USE_STEPS = 10


def ramp_colour(share: float) -> str:
    """The colour at this share of capacity, interpolated along USE_RAMP."""
    for (x0, *c0), (x1, *c1) in zip(USE_RAMP, USE_RAMP[1:]):
        if share <= x1:
            t = (share - x0) / (x1 - x0)
            return "#%02x%02x%02x" % tuple(round(u + (v - u) * t) for u, v in zip(c0, c1))
    return "#%02x%02x%02x" % tuple(USE_RAMP[-1][1:])


def line_legend(gpkg: Path, layer: str) -> list[tuple[str, dict]]:
    """Lines on a graduated scale of how much of their capacity they use, width by capacity.

    A line the model added capacity to is drawn white over the scale; a graduated legend cannot list that second rule.
    """
    cmds: list[tuple[str, dict]] = []
    if not gpd.read_file(gpkg, layer="lines_links")["utilisation"].isna().all():
        edges = [round(i / USE_STEPS, 2) for i in range(1, USE_STEPS + 1)]
        cmds.append(("layer.symbology", {"layer": layer, "type": "graduated", "field": "utilisation", "method": "manual", "breaks": edges}))
        for i, high in enumerate(edges):
            low = high - 1 / USE_STEPS
            colour = ramp_colour(low + 0.5 / USE_STEPS)
            cmds.append(("layer.classStyle", {"layer": layer, "index": i, "color": colour, "outline": colour,
                                              "label": f"{low:.0%} to {high:.0%} used"}))
    cmds.append(("layer.symbolBy", {
        "layer": layer,
        "stroke": "CASE WHEN \"added_mw\" > 1 THEN '#ffffff' END",
        "strokeWidth": "CASE WHEN \"s_nom_opt\" > 2000 THEN 3 WHEN \"s_nom_opt\" > 500 THEN 2 ELSE 1 END"}))
    return cmds


def bus_legend(gpkg: Path, layer: str) -> list[tuple[str, dict]]:
    """Buses by which third of the average prices they fall in, with the price bounds in the legend."""
    terciles = _quantiles(gpkg, "buses", "mean_price")
    look = [("layer.symbolBy", {"layer": layer, "size": "7"})]
    if terciles is None:
        return look + [("layer.symbolBy", {"layer": layer, "fill": "'#2ec4b6'", "stroke": "'#0f1419'"})]
    low, high = terciles
    price = gpd.read_file(gpkg, layer="buses")["mean_price"]
    value = pd.Series("3", index=price.index).mask(price > low, "2").mask(price > high, "1")
    expression = f"CASE WHEN \"mean_price\" > {high} THEN '1' WHEN \"mean_price\" > {low} THEN '2' ELSE '3' END"
    classes = [("1", f"Highest third: average price over {high:.2f}/MWh", "#ff5d5d", "#0f1419"),
               ("2", f"Middle third: {low:.2f} to {high:.2f}/MWh", "#ffd166", "#0f1419"),
               ("3", f"Lowest third: up to {low:.2f}/MWh", "#2ec4b6", "#0f1419")]
    return legend_commands(layer, expression, set(value), classes) + look


def zone_legend(gpkg: Path, layer: str) -> list[tuple[str, dict]]:
    """Each zone listed by name in its own shade; offshore parts listed apart, being fainter."""
    table = gpd.read_file(gpkg, layer="regions")
    offshore = table["type"].eq("offshore") if "type" in table.columns else pd.Series(False, index=table.index)
    value = table["name"].astype(str) + offshore.map({True: " offshore", False: ""})
    expression = ("CASE WHEN \"type\" = 'offshore' THEN \"name\" || ' offshore' ELSE \"name\" END"
                  if "type" in table.columns else "\"name\"")
    classes = []
    for v, shade in sorted(dict(zip(value, table["shade"])).items()):
        r, g, b, a = (int(x) for x in shade.split(","))
        classes.append((v, f"Zone {v}", f"#{r:02x}{g:02x}{b:02x}{a:02x}", "#9fb3c8"))
    return legend_commands(layer, expression, set(value), classes) + [("layer.symbolBy", {"layer": layer, "strokeWidth": "0.9"})]


def style_commands(gpkg: Path, names: dict[str, str]) -> list[tuple[str, dict]]:
    """Style the run layers: regions as faint fills, lines by flow or added capacity, buses by price."""
    cmds: list[tuple[str, dict]] = []
    zonal = bool(json.loads((gpkg.parent / "meta.json").read_text()).get("zonal"))
    if "regions" in names:
        columns = gpd.read_file(gpkg, layer="regions", rows=1).columns
        if "shade" in columns:
            cmds += zone_legend(gpkg, names["regions"])
        else:
            fill = "CASE WHEN \"kind\" = 'country' THEN '90,120,160,25' ELSE '90,170,200,45' END" if "kind" in columns else "'90,170,200,45'"
            cmds.append(("layer.symbolBy", {
                "layer": names["regions"], "fill": fill,
                "stroke": "'#9fb3c8'" if zonal else "'#5b7a99'", "strokeWidth": "0.9" if zonal else "0.4"}))
    if zonal and "buses" in names:
        cmds.append(("labels.field", {"layer": names["buses"], "field": "bus"}))
        cmds.append(("labels.style", {"layer": names["buses"], "size": 11, "color": "#e8eef5", "halo": True, "haloColor": "#1b1f26"}))
        cmds.append(("labels.enable", {"layer": names["buses"], "on": True}))
    if "lines_links" in names:
        cmds += line_legend(gpkg, names["lines_links"])
    if "buses" in names:
        cmds += bus_legend(gpkg, names["buses"])
    if "generators_by_bus" in names:
        cmds.append(("layer.symbology", {"layer": names["generators_by_bus"], "type": "unique", "field": "carrier"}))
        cmds += size_commands(gpkg, names["generators_by_bus"], "generators_by_bus")
        cmds += carrier_class_styles(gpkg, names["generators_by_bus"], "generators_by_bus")
    if "generator_sites" in names:
        cmds.append(("layer.symbolBy", {"layer": names["generator_sites"],
                                        "fill": carrier_fill(gpd.read_file(gpkg, layer="generator_sites")["carrier"].dropna().unique()), "stroke": "'#0f1419'", "strokeWidth": "0.3"}))
        cmds.append(("layer.transparency", {"layer": names["generator_sites"], "value": 75}))
    if "generator_points" in names:
        cmds.append(("layer.symbology", {"layer": names["generator_points"], "type": "unique", "field": "carrier"}))
        cmds += size_commands(gpkg, names["generator_points"], "generator_points")
        cmds += carrier_class_styles(gpkg, names["generator_points"], "generator_points")
    if "storage_sites" in names:
        cmds.append(("layer.symbology", {"layer": names["storage_sites"], "type": "unique", "field": "carrier"}))
        cmds += size_commands(gpkg, names["storage_sites"], "storage_sites")
        cmds += carrier_class_styles(gpkg, names["storage_sites"], "storage_sites")
    if "storage_by_bus" in names:
        cmds.append(("layer.symbology", {"layer": names["storage_by_bus"], "type": "unique", "field": "carrier"}))
        cmds += size_commands(gpkg, names["storage_by_bus"], "storage_by_bus")
        cmds += carrier_class_styles(gpkg, names["storage_by_bus"], "storage_by_bus")
    return cmds


def run_layer_commands(gpkg: Path, tag: str = "", inline: bool = False) -> tuple[list[str], dict[str, str], list[tuple[str, dict]]]:
    """The commands that add one run's layers, style them and put them in drawing order.

    With inline the data travels inside the commands (layer.addDataText), so RustGIS reads
    no file; otherwise each layer is read from the GeoPackage (gpkg.addLayer).
    """
    meta = json.loads((gpkg.parent / "meta.json").read_text())
    set_carrier_overrides(meta.get("carrier_colors", {}))
    tables = [e.split(" (")[0] for e in meta["layers"]]
    tag = tag or gpkg.parent.name[:8]
    names = {t: f"Manta {tag} {t}" for t in tables}
    cmds: list[tuple[str, dict]] = []
    for t in tables:
        if inline:
            geojson = gpd.read_file(gpkg, layer=t).to_json(drop_id=True)
            cmds.append(("layer.addDataText", {"fileName": f"{t}.geojson", "text": geojson, "name": names[t]}))
        else:
            cmds.append(("gpkg.addLayer", {"path": str(gpkg), "table": t, "name": names[t]}))
    cmds += style_commands(gpkg, names)
    for t in ("regions", "generator_sites", "lines_links", "buses", "generator_points", "storage_sites", "storage_by_bus", "generators_by_bus"):
        if t in names:
            cmds.append(("layer.move", {"layer": names[t], "to": 0}))
    return tables, names, cmds


BACKUP_NAME = re.compile(r"map_(\d{8}-\d{6})(-[\w-]+)?\.rgis")
KEEP_BACKUPS = 5


def prune_backups(study: Path) -> list[Path]:
    """Delete a study's map backups beyond the newest MANTA_KEEP_BACKUPS (default 5, 0 keeps all).

    Only files in the study's own backups/ with the names this tool writes are counted or deleted, so
    anything else put there stays. A backups/ that is a link to somewhere else is left alone.
    """
    keep = int(os.environ.get("MANTA_KEEP_BACKUPS") or KEEP_BACKUPS)
    folder = study / "backups"
    if keep <= 0 or folder.is_symlink() or not folder.is_dir():
        return []
    found = [(m[1], bool(m[2]), f.name, f) for f in folder.iterdir()
             if (m := BACKUP_NAME.fullmatch(f.name)) and f.is_file() and not f.is_symlink()]
    old = [f for *_, f in sorted(found, reverse=True)[keep:]]
    for f in old:
        f.unlink()
        print("removed old backup", f.name)
    return old


def add_to_project(gpkg: Path, project: Path = BASE_PROJECT, tag: str = "", live: Live | None = None) -> Path:
    """Add the run's layers into the one RustGIS project, in place.

    With the project open in the desktop app, the commands run there and the
    app saves the project, so the map updates in real time with no reload box.
    The data goes inside the commands (layer.addDataText), so RustGIS reads no file. Otherwise the
    project file is edited with rustgis-cli. Either way the project is backed
    up to backups/ first, and layers of the same run are replaced, not
    duplicated. Regions sit lowest of the run layers, then lines, then points.
    """
    tables, names, cmds = run_layer_commands(gpkg, tag, inline=live is not None)
    tag = tag or gpkg.parent.name[:8]
    backups = project.parent / "backups"
    backups.mkdir(exist_ok=True)
    backup = backups / f"{project.stem}_{time.strftime('%Y%m%d-%H%M%S')}.rgis"
    shutil.copy2(project, backup)
    hide_lines = ("layer.visibility", {"layer": HIFLD_NAME, "visible": False})
    if live is not None:
        if any(l["name"] == HIFLD_NAME for l in live.project()["layers"]):
            cmds.append(hide_lines)
        remove_run_layers(live, tag)
        try:
            for cid, params in cmds:
                live.command(cid, params)
            live.command("project.save", {})
        except RuntimeError as e:
            backup.unlink()
            raise SystemExit(f"{e}\nthe open project may be part-changed; undo in RustGIS or restore {backup.name}")
        print(f"added {len(tables)} layers in the open RustGIS app and saved {project} (backup {backup.name})")
        prune_backups(project.parent)
        return project
    existing = json.loads(subprocess.run(
        [str(RUSTGIS), "info", str(project)], check=True, capture_output=True, text=True).stdout)
    present = {l["name"] for l in existing.get("layers", [])}
    cmds = [("layer.remove", {"layer": n}) for n in names.values() if n in present] + cmds
    if HIFLD_NAME in present:
        cmds.append(hide_lines)
    cmd = [str(RUSTGIS), "run", "--project", str(project)]
    for cid, params in cmds:
        cmd += ["--cmd", f"{cid}={json.dumps(params)}"]
    cmd += ["--save", str(project)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        backup.unlink()
        raise SystemExit(f"rustgis-cli failed, project left as it was:\n{r.stderr[-1500:]}")
    print(f"added {len(tables)} layers to {project} (backup {backup.name})")
    prune_backups(project.parent)
    return project


def export_and_add(run_uuid: str, out_root: Path, period: int | None, add: bool) -> None:
    """Export a run and, with add, put its layers into the project; through the open app when it has the project."""
    live = open_live(BASE_PROJECT) if add else None
    try:
        if live is not None:
            remove_run_layers(live, run_uuid[:8])
        gpkg = export_run(run_uuid, out_root, period)
        if add:
            add_to_project(gpkg, live=live)
    finally:
        if live is not None:
            live.close()


def watch(out_root: Path, interval: int, add: bool, period: int | None) -> None:
    seen_file = out_root / ".exported"
    out_root.mkdir(parents=True, exist_ok=True)
    seen = set(seen_file.read_text().split()) if seen_file.exists() else set()
    first = not seen_file.exists()
    print(f"watching every {interval}s; Ctrl+C to stop")
    while True:
        try:
            headers = login()
            projects = requests.get(f"{API}/projects", headers=headers, timeout=30).json()["items"]
            for p in projects:
                runs = requests.get(f"{API}/runs", headers=headers, timeout=30,
                                    params={"project_uuid": p["uuid"], "limit": 100}).json()["items"]
                done = [r["uuid"] for r in runs if r["status"] == FINISHED and r.get("result_revision_uuid")]
                if first:
                    seen.update(done)
                    continue
                for u in done:
                    if u not in seen:
                        export_and_add(u, out_root, period, add)
                        seen.add(u)
            first = False
            seen_file.write_text("\n".join(sorted(seen)))
        except requests.RequestException as e:
            print("Manta not reachable:", type(e).__name__)
        time.sleep(interval)


def main() -> None:
    if STUDY is None:
        raise SystemExit("set MANTA_STUDY to a study folder name under MANTA_STUDIES_DIR (default ../studies)")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_uuid", nargs="?")
    ap.add_argument("--period", type=int, help="investment period to export (default: the last)")
    ap.add_argument("--out", type=Path, default=STUDY / "run_data")
    ap.add_argument("--add-to-project", action="store_true",
                    help="add these layers to the lower-48 RustGIS project, in place (backed up first)")
    ap.add_argument("--watch", action="store_true",
                    help="export each run that finishes from now on (runs finished before are skipped)")
    ap.add_argument("--interval", type=int, default=60)
    a = ap.parse_args()
    if a.watch:
        watch(a.out, a.interval, a.add_to_project, a.period)
    elif a.run_uuid:
        export_and_add(a.run_uuid, a.out, a.period, a.add_to_project)
    else:
        ap.error("give a run uuid or --watch")


if __name__ == "__main__":
    sys.exit(main())
