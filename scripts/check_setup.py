#!/usr/bin/env python
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Noah Mitchell-Ward
"""Check that this machine can run the map tools, and say what to fix.

    python scripts/check_setup.py

Checks Python, the packages, rustgis-cli, the downloaded data, Manta's API and Manta's S3 store.
Nothing is changed and no secret is printed. Exit status is 1 when something that is needed is missing.
"""

from __future__ import annotations

import importlib
import importlib.metadata as md
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent.parent
PACKAGES = {"datarecord": "0.1.0a4", "mathspec": "0.5.0a1", "pypsa": None, "geopandas": None,
            "pyogrio": None, "shapely": None, "pandas": None, "requests": None}
failures = 0


def report(ok: bool | None, what: str, fix: str = "") -> None:
    global failures
    mark = {True: "ok  ", False: "FAIL", None: "note"}[ok]
    print(f"[{mark}] {what}")
    if ok is False:
        failures += 1
        if fix:
            print(f"       fix: {fix}")


def tcp(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except OSError:
        return False


def manta_pin(manta_dir: Path) -> str | None:
    f = manta_dir / "playbook-library" / "pixi.toml"
    if f.exists():
        m = re.search(r'datarecord\s*=\s*\{[^}]*version\s*=\s*"==([^"]+)"', f.read_text())
        return m.group(1) if m else None
    return None


def main() -> None:
    v = sys.version_info
    report(v >= (3, 12), f"Python {v.major}.{v.minor}.{v.micro}", "use Python 3.12 or newer")
    for pkg, pin in PACKAGES.items():
        try:
            ver = md.version(pkg)
        except md.PackageNotFoundError:
            report(False, f"package {pkg} is not installed", "pip install -r requirements.txt")
            continue
        report(pin is None or ver == pin, f"{pkg} {ver}" + (f" (needs {pin})" if pin and ver != pin else ""),
               f"pip install {pkg}=={pin}")
    manta_dir = Path(os.environ.get("MANTA_DIR", HERE.parent / "manta"))
    pin = manta_pin(manta_dir)
    if pin:
        try:
            have = md.version("datarecord")
            report(have == pin, f"datarecord matches the version your Manta pins ({pin})",
                   f"your Manta's playbook library pins datarecord=={pin}; install that one (and the mathspec it needs)")
        except md.PackageNotFoundError:
            pass
    else:
        report(None, "no Manta checkout found next to this folder (set MANTA_DIR): cannot compare the datarecord version. "
                     "The record format has to be readable by the datarecord you install, so use the one your Manta pins")

    cli = Path(os.environ.get("RUSTGIS_CLI") or shutil.which("rustgis-cli") or Path.home() / ".local/bin/rustgis-cli")
    if cli.exists():
        r = subprocess.run([str(cli), "commands"], capture_output=True, text=True)
        needed = ("layer.symbolBy", "layer.addDataText", "gpkg.addLayer", "layer.classStyle", "map.zoomToExtent")
        has = r.returncode == 0 and all(c in r.stdout for c in needed)
        report(has, f"rustgis-cli at {cli}" + ("" if has else " (it lacks commands these tools use: too old?)"),
               "install RustGIS 0.11 or newer (these tools were tested with 0.11.0)")
    else:
        report(False, "rustgis-cli not found", "install RustGIS and put rustgis-cli on PATH, or set RUSTGIS_CLI")
    port = int(os.environ.get("RUSTGIS_RELAY_PORT", "8767"))
    report(None, "RustGIS agent connection is " + ("on" if tcp("127.0.0.1", port) else "off")
           + " (only needed to update a map that is open in the app)")

    gpkg = HERE / "data" / "hifld_transmission_lines_conus.gpkg"
    report(gpkg.exists(), "HIFLD lower-48 data present" if gpkg.exists() else "HIFLD lower-48 data missing (only US maps need it)",
           "python scripts/fetch_data.py")

    report(None, "build_from_pypsa.py works on any PyPSA network (pypsa installed above); its optional route, region and plant files are checked when it runs")
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        ex = importlib.import_module("export_run")
    except Exception as e:  # noqa: BLE001
        report(False, f"cannot load export_run.py: {e}", "fix the packages above")
        sys.exit(1 if failures else 0)
    report(ex.STUDY is not None, f"study folder {ex.STUDY}" if ex.STUDY else "no study chosen",
           "set MANTA_STUDY to a folder name under MANTA_STUDIES_DIR (default ../studies)")
    try:
        import requests
        requests.get(ex.API, timeout=5)
        report(True, f"Manta's API answers at {ex.API}")
        try:
            ex.login()
            report(True, f"logged in as {ex.USER}")
        except SystemExit as e:
            report(False, str(e))
    except Exception:  # noqa: BLE001
        report(False, f"Manta's API is not reachable at {ex.API}", "start Manta, or set MANTA_API")
    try:
        env = ex.read_env()
        endpoint = env.get("MANTA_S3_ENDPOINT") or f"http://localhost:{env['S3_PORT']}"
        u = urlparse(endpoint)
        report(tcp(u.hostname, u.port or 80), f"Manta's S3 store answers at {endpoint}",
               "start Manta, or set MANTA_S3_ENDPOINT")
    except SystemExit as e:
        report(False, str(e))
    print("\nEverything needed is in place." if not failures else f"\n{failures} problem(s) to fix.")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
