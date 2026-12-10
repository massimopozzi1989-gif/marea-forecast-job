#!/usr/bin/env python3
"""Builds Marea's hourly forecasts and upserts them into Supabase.

One row per weather cell (the app's 0.1-degree GridCell), covering the next
168 hours:
  * wind, gusts, air temperature, weather code: DWD ICON-EU (0-120 h),
    ECMWF IFS open data for the remaining hours (wind, temperature only);
  * significant wave height, mean wave period, sea surface temperature:
    Copernicus Marine Mediterranean forecast (needs a free account).

All three sources allow commercial use with attribution (DWD GeoNutzV,
ECMWF CC BY 4.0, Copernicus Marine licence), so the app no longer depends
on a per-device weather API.

Usage:
  python marea_forecast_job.py --dry-run out.json          # no upload
  python marea_forecast_job.py                              # upload

Environment:
  SUPABASE_URL, SUPABASE_ANON_KEY       read the beach list
  SUPABASE_SERVICE_ROLE_KEY             write forecast_cells (not needed for --dry-run)
  COPERNICUSMARINE_SERVICE_USERNAME / _PASSWORD   waves and sea temperature
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
from contextlib import closing
import datetime as dt
import json
import math
import os
import pathlib
import sys
import tempfile
import time

import eccodes
import numpy as np
import requests

HOURS = 168
CELL_SIZE = 0.1
HERE = pathlib.Path(__file__).resolve().parent
# Beaches bundled in the app but not in Supabase: next to this script in the
# job's own repository, or in the Xcode project when run from the app folder.
SUPPLEMENTAL_CANDIDATES = [
    HERE / "supplemental_beaches.json",
    HERE.parents[1] / "Xcode/AppSpiagge/Resources/Assets.xcassets/SupplementalBeaches.dataset/beaches.json",
]
USER_AGENT = "MareaForecastJob/1.0 (https://github.com/massimopozzi1989-gif/marea-privacy/issues)"

ICON_BASE = "https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p"
ICON_VARS = ["u_10m", "v_10m", "vmax_10m", "t_2m", "ww"]
ICON_STEPS = list(range(0, 79)) + list(range(81, 121, 3))

# Italy and its seas, with margin for the nearest-sea search.
BBOX = dict(minimum_longitude=6.0, maximum_longitude=19.5, minimum_latitude=35.0, maximum_latitude=47.5)
WAVE_DATASET = "cmems_mod_med_wav_anfc_4.2km_PT1H-i"
SST_DATASET = "cmems_mod_med_phy-temp_anfc_4.2km-2D_PT1H-m"
SEA_SEARCH_CELLS = 3  # ~12 km at 1/24 degree: coves often fall on land cells


def log(*parts):
    print(dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S"), *parts, flush=True)


# ---------------------------------------------------------------------------
# Cells: the same 0.1-degree grid as BeachListViewModel.GridCell
# ---------------------------------------------------------------------------

def swift_round(value: float) -> int:
    """Swift's .rounded(): half away from zero (Python's round is half-even)."""
    return int(math.copysign(math.floor(abs(value) + 0.5), value))


def cell_id(lat: float, lon: float) -> str:
    return f"{swift_round(lat / CELL_SIZE)}_{swift_round(lon / CELL_SIZE)}"


def valid_beach(row: dict) -> bool:
    lat, lon = row.get("latitude"), row.get("longitude")
    return isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and -90 <= lat <= 90 and -180 <= lon <= 180


def fetch_server_beaches(url: str, key: str) -> list[dict]:
    rows, offset = [], 0
    headers = {"apikey": key, "Authorization": f"Bearer {key}", "User-Agent": USER_AGENT}
    while True:
        r = requests.get(f"{url}/rest/v1/beaches", headers=headers, timeout=60, params={
            "select": "id,latitude,longitude", "order": "id.asc", "limit": "1000", "offset": str(offset)})
        r.raise_for_status()
        page = r.json()
        if not page:
            return rows
        rows += page
        offset += len(page)


def build_cells(beaches: list[dict]) -> dict[str, tuple[float, float]]:
    """cell_id -> extraction point (the first beach of the cell, by id)."""
    cells: dict[str, tuple[float, float]] = {}
    for row in sorted((b for b in beaches if valid_beach(b)), key=lambda b: str(b.get("id"))):
        cells.setdefault(cell_id(row["latitude"], row["longitude"]), (row["latitude"], row["longitude"]))
    return cells


# ---------------------------------------------------------------------------
# GRIB helpers (regular lat-lon grids: ICON-EU and ECMWF 0.25)
# ---------------------------------------------------------------------------

def grid_indices(handle, points: np.ndarray) -> np.ndarray:
    """Flat value index of the grid point nearest to each (lat, lon); -1 outside."""
    ni, nj = eccodes.codes_get(handle, "Ni"), eccodes.codes_get(handle, "Nj")
    lat0 = eccodes.codes_get(handle, "latitudeOfFirstGridPointInDegrees")
    lon0 = eccodes.codes_get(handle, "longitudeOfFirstGridPointInDegrees")
    di = eccodes.codes_get(handle, "iDirectionIncrementInDegrees")
    dj = eccodes.codes_get(handle, "jDirectionIncrementInDegrees")
    south_to_north = eccodes.codes_get(handle, "jScansPositively") == 1
    lat, lon = points[:, 0], points[:, 1]
    i = np.rint(np.mod(lon - lon0, 360.0) / di).astype(int)
    j = np.rint(((lat - lat0) if south_to_north else (lat0 - lat)) / dj).astype(int)
    inside = (i >= 0) & (i < ni) & (j >= 0) & (j < nj)
    return np.where(inside, j * ni + i, -1)


def read_messages(data: bytes):
    """Yields (valid_time, shortName, values, handle) for every GRIB message."""
    with tempfile.NamedTemporaryFile(suffix=".grib2") as tmp:
        tmp.write(data)
        tmp.flush()
        with open(tmp.name, "rb") as f:
            while (h := eccodes.codes_grib_new_from_file(f)) is not None:
                try:
                    vd, vt = eccodes.codes_get(h, "validityDate"), eccodes.codes_get(h, "validityTime")
                    valid = dt.datetime.strptime(f"{vd}{vt:04d}", "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
                    values = eccodes.codes_get_values(h)
                    missing = eccodes.codes_get(h, "missingValue")
                    values = np.where(values == missing, np.nan, values)
                    yield valid, eccodes.codes_get(h, "shortName"), values, h
                finally:
                    eccodes.codes_release(h)


def get(url: str, attempts: int = 4) -> bytes | None:
    for attempt in range(attempts):
        try:
            r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=120)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.content
        except requests.RequestException:
            if attempt == attempts - 1:
                raise
            time.sleep(5 * (attempt + 1))
    return None


# ---------------------------------------------------------------------------
# Series container
# ---------------------------------------------------------------------------

class Series:
    FIELDS = ["wind_kmh", "wind_dir", "gust_kmh", "weather_code", "air_temp", "wave_m", "wave_period_s", "sea_temp"]

    def __init__(self, n_cells: int, start: dt.datetime):
        self.start = start
        self.data = {f: np.full((n_cells, HOURS), np.nan) for f in self.FIELDS}

    def hour(self, valid: dt.datetime) -> int | None:
        h = int(round((valid - self.start).total_seconds() / 3600))
        return h if 0 <= h < HOURS else None

    def put(self, field: str, hour: int, values: np.ndarray, only_missing: bool = False):
        column = self.data[field][:, hour]
        if only_missing:
            np.copyto(column, values, where=np.isnan(column))
        else:
            column[:] = values


def sample(values: np.ndarray, idx: np.ndarray) -> np.ndarray:
    out = np.full(idx.shape, np.nan)
    ok = idx >= 0
    out[ok] = values[idx[ok]]
    return out


def put_wind(series: Series, hour: int, u: np.ndarray, v: np.ndarray, only_missing: bool = False):
    speed = np.hypot(u, v) * 3.6
    direction = np.mod(np.degrees(np.arctan2(-u, -v)), 360.0)  # meteorological: where it blows FROM
    series.put("wind_kmh", hour, speed, only_missing)
    series.put("wind_dir", hour, direction, only_missing)


# ---------------------------------------------------------------------------
# DWD ICON-EU
# ---------------------------------------------------------------------------

def icon_url(run: dt.datetime, field: str, step: int) -> str:
    return f"{ICON_BASE}/{field.upper()}/r/{run:%Y-%m-%dT%H}%3A00/s/PT{step:03d}H00M.grib2"


def latest_icon_run(now: dt.datetime) -> dt.datetime:
    """Newest main run whose 120 h wind components are both available."""
    base = now.replace(minute=0, second=0, microsecond=0, hour=now.hour - now.hour % 6)
    for back in range(0, 5):
        run = base - dt.timedelta(hours=6 * back)
        if all(
            requests.head(
                icon_url(run, field, 120), headers={"User-Agent": USER_AGENT}, timeout=30,
            ).status_code == 200
            for field in ("u_10m", "v_10m")
        ):
            return run
    raise RuntimeError("No complete ICON-EU run found")


def unit_vectors(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """Map angular coordinates in radians to the unit sphere."""
    return np.column_stack((np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)))


def icon_grid_indices(lat: np.ndarray, lon: np.ndarray, points: np.ndarray) -> np.ndarray:
    """Match beaches to native ICON-EU cell centers by great-circle distance."""
    if not lat.size or lat.size != lon.size or not (np.isfinite(lat).all() and np.isfinite(lon).all()):
        raise RuntimeError("Invalid ICON-EU grid coordinates")
    # Europe extends beyond 1.57° latitude, while any latitude in radians is at most π/2.
    if np.max(np.abs(lat)) > np.pi / 2:
        lat, lon = np.deg2rad(lat), np.deg2rad(lon)
    target_lat, target_lon = np.deg2rad(points).T
    lon = (lon + np.pi) % (2 * np.pi) - np.pi
    target_lon = (target_lon + np.pi) % (2 * np.pi) - np.pi
    # Trim the European grid around the Italian beaches before computing distances.
    margin = np.deg2rad(2.0)
    nearby = np.flatnonzero(
        (lat >= target_lat.min() - margin) & (lat <= target_lat.max() + margin)
        & (lon >= target_lon.min() - margin) & (lon <= target_lon.max() + margin)
    )
    if not nearby.size:
        raise RuntimeError("ICON-EU grid does not cover the forecast area")
    grid = unit_vectors(lat[nearby], lon[nearby])
    targets = unit_vectors(target_lat, target_lon)
    minimum_similarity = np.cos(20 / 6371)  # reject points over 20 km from a cell center
    indices = np.full(len(points), -1, dtype=int)
    for start in range(0, len(points), 16):
        similarities = targets[start:start + 16] @ grid.T
        nearest = similarities.argmax(axis=1)
        closest = similarities[np.arange(len(nearest)), nearest]
        indices[start:start + len(nearest)] = np.where(closest >= minimum_similarity, nearby[nearest], -1)
    return indices


def load_icon(series: Series, points: np.ndarray) -> str:
    run = latest_icon_run(dt.datetime.now(dt.timezone.utc))
    stamp = run.strftime("%Y%m%d%H")
    log(f"ICON-EU run {stamp}: {len(ICON_STEPS)} steps x {len(ICON_VARS)} variables")

    coordinates = []
    for field in ("CLAT", "CLON"):
        data = get(icon_url(run, field, 0))
        if not data:
            raise RuntimeError(f"ICON-EU grid field {field} is missing for run {stamp}")
        with closing(read_messages(data)) as messages:
            message = next(messages, None)
            if message is None:
                raise RuntimeError(f"ICON-EU grid field {field} is empty for run {stamp}")
            _, _, values, _ = message
            coordinates.append(values)
    lat, lon = coordinates
    idx = icon_grid_indices(lat, lon, points)
    log(f"ICON-EU grid: {lat.size} native cells, {np.count_nonzero(idx >= 0)}/{len(idx)} forecast cells matched")

    def fetch(var: str, step: int):
        return var, step, get(icon_url(run, var, step))

    by_step: dict[int, dict[str, np.ndarray]] = {}
    valid_by_step: dict[int, dt.datetime] = {}
    # Threads only download; decoding stays on this thread. as_completed keeps
    # at most a few decompressed fields (~4 MB each) waiting in memory.
    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(fetch, v, s) for s in ICON_STEPS for v in ICON_VARS]
        for future in cf.as_completed(futures):
            var, step, data = future.result()
            if data is None:
                continue
            for valid, _, values, _ in read_messages(data):
                if values.size != lat.size:
                    raise RuntimeError(f"ICON-EU {var} +{step}h does not match the coordinate grid")
                by_step.setdefault(step, {})[var] = sample(values, idx)
                valid_by_step[step] = valid

    for step, fields in by_step.items():
        hour = series.hour(valid_by_step[step])
        if hour is None:
            continue
        if "u_10m" in fields and "v_10m" in fields:
            put_wind(series, hour, fields["u_10m"], fields["v_10m"])
        if "vmax_10m" in fields:
            series.put("gust_kmh", hour, fields["vmax_10m"] * 3.6)
        if "t_2m" in fields:
            series.put("air_temp", hour, fields["t_2m"] - 273.15)
        if "ww" in fields:
            series.put("weather_code", hour, fields["ww"])
    return f"DWD ICON-EU {stamp}"


# ---------------------------------------------------------------------------
# ECMWF IFS open data (fills the hours ICON-EU does not cover)
# ---------------------------------------------------------------------------

ECMWF_MIRRORS = ["https://storage.googleapis.com/ecmwf-open-data", "https://data.ecmwf.int/forecasts"]
ECMWF_PARAMS = {"10u", "10v", "2t"}


def ecmwf_url(base: str, run: dt.datetime, step: int, ext: str) -> str:
    return f"{base}/{run:%Y%m%d}/{run:%H}z/ifs/0p25/oper/{run:%Y%m%d%H}0000-{step}h-oper-fc.{ext}"


def ecmwf_get(run: dt.datetime, step: int, ext: str, byte_range: tuple[int, int] | None = None) -> bytes | None:
    """First mirror that answers; a few short retries, never an endless loop."""
    headers = {"User-Agent": USER_AGENT}
    if byte_range:
        headers["Range"] = f"bytes={byte_range[0]}-{byte_range[0] + byte_range[1] - 1}"
    for attempt in range(3):
        for base in ECMWF_MIRRORS:
            try:
                r = requests.get(ecmwf_url(base, run, step, ext), headers=headers, timeout=60)
                if r.status_code in (200, 206):
                    return r.content
                if r.status_code == 404:
                    continue
            except requests.RequestException:
                continue
        time.sleep(10 * (attempt + 1))
    return None


def load_ecmwf(series: Series, points: np.ndarray) -> str:
    """IFS 0.25 open data for the hours ICON-EU leaves empty (days 6-7)."""
    end = series.start + dt.timedelta(hours=HOURS - 1)
    today = series.start.replace(hour=0)
    runs = [today + dt.timedelta(hours=12), today, today - dt.timedelta(hours=12), today - dt.timedelta(days=1)]
    run = next((r for r in runs if r <= series.start and ecmwf_get(r, 168, "index")), None)
    if run is None:
        log("ECMWF: no run with 168 h available, days 6-7 left empty")
        return ""
    all_steps = list(range(0, 145, 3)) + list(range(150, 361, 6))
    steps = []
    for step in all_steps:
        valid = run + dt.timedelta(hours=step)
        hour = series.hour(valid)
        if valid <= end and hour is not None and np.isnan(series.data["wind_kmh"][:, hour]).all():
            steps.append(step)
    if not steps:
        return ""
    log(f"ECMWF IFS run {run:%Y%m%d%H}: steps {steps[0]}-{steps[-1]}")

    idx = None
    for step in steps:
        index = ecmwf_get(run, step, "index")
        if not index:
            continue
        fields = {}
        for line in index.decode().splitlines():
            entry = json.loads(line)
            if entry.get("param") in ECMWF_PARAMS and entry.get("levtype") == "sfc":
                data = ecmwf_get(run, step, "grib2", (entry["_offset"], entry["_length"]))
                if not data:
                    continue
                for _, name, values, handle in read_messages(data):
                    if idx is None:
                        idx = grid_indices(handle, points)
                    fields[name] = sample(values, idx)
        hour = series.hour(run + dt.timedelta(hours=step))
        if "10u" in fields and "10v" in fields:
            put_wind(series, hour, fields["10u"], fields["10v"], only_missing=True)
        if "2t" in fields:
            series.put("air_temp", hour, fields["2t"] - 273.15, only_missing=True)
    return f"ECMWF IFS {run:%Y%m%d%H}"


# ---------------------------------------------------------------------------
# Copernicus Marine (waves, sea surface temperature)
# ---------------------------------------------------------------------------

def nearest_sea(lat_axis: np.ndarray, lon_axis: np.ndarray, sea: np.ndarray, points: np.ndarray):
    """(j, i) of the nearest sea cell within SEA_SEARCH_CELLS, or (-1, -1)."""
    dlat, dlon = lat_axis[1] - lat_axis[0], lon_axis[1] - lon_axis[0]
    out = np.full((len(points), 2), -1, dtype=int)
    r = SEA_SEARCH_CELLS
    for k, (lat, lon) in enumerate(points):
        j0 = int(round((lat - lat_axis[0]) / dlat))
        i0 = int(round((lon - lon_axis[0]) / dlon))
        best = None
        for j in range(max(0, j0 - r), min(len(lat_axis), j0 + r + 1)):
            for i in range(max(0, i0 - r), min(len(lon_axis), i0 + r + 1)):
                if sea[j, i]:
                    d = (j - j0) ** 2 + ((i - i0) * math.cos(math.radians(lat))) ** 2
                    if best is None or d < best[0]:
                        best = (d, j, i)
        if best:
            out[k] = best[1:]
    return out


def load_copernicus_variables(series: Series, points: np.ndarray, dataset_id: str, mapping: dict[str, str]) -> bool:
    import copernicusmarine
    import xarray as xr

    # Hourly means such as sea temperature are timestamped at the midpoint.
    end = series.start + dt.timedelta(hours=HOURS - 1, minutes=30)
    ds = copernicusmarine.open_dataset(
        dataset_id=dataset_id, variables=list(mapping), start_datetime=series.start.replace(tzinfo=None),
        end_datetime=end.replace(tzinfo=None), **BBOX)
    if "depth" in ds.dims:
        ds = ds.isel(depth=0)
    first = list(mapping)[0]
    sea = np.isfinite(ds[first].isel(time=0).values)
    pos = nearest_sea(ds["latitude"].values, ds["longitude"].values, sea, points)
    ok = pos[:, 0] >= 0
    if not ok.any():
        return False
    jj = xr.DataArray(pos[ok, 0], dims="p")
    ii = xr.DataArray(pos[ok, 1], dims="p")
    picked = ds[list(mapping)].isel(latitude=jj, longitude=ii).load()
    times = picked["time"].values.astype("datetime64[s]").astype(dt.datetime)
    for t, valid in enumerate(times):
        hour = series.hour(valid.replace(minute=0, second=0, tzinfo=dt.timezone.utc))
        if hour is None:
            continue
        for source, field in mapping.items():
            column = np.full(len(points), np.nan)
            column[ok] = picked[source].values[t]
            series.put(field, hour, column)
    has_data = False
    for field in mapping.values():
        available = np.isfinite(series.data[field])
        covered_cells = available.any(axis=1).sum()
        log(f"Copernicus {field}: {covered_cells}/{len(points)} cells, "
            f"{available.any(axis=0).sum()}/{HOURS} hours")
        has_data |= bool(covered_cells)
    return has_data


def load_copernicus(series: Series, points: np.ndarray) -> str:
    if not os.environ.get("COPERNICUSMARINE_SERVICE_USERNAME") and not pathlib.Path.home().joinpath(".copernicusmarine").exists():
        log("Copernicus credentials missing: waves and sea temperature skipped")
        return ""
    log("Copernicus Marine: waves")
    waves = load_copernicus_variables(series, points, WAVE_DATASET, {"VHM0": "wave_m", "VTM10": "wave_period_s"})
    log("Copernicus Marine: sea surface temperature")
    sst = load_copernicus_variables(series, points, SST_DATASET, {"thetao": "sea_temp"})
    return "Copernicus Marine" if waves or sst else ""


# ---------------------------------------------------------------------------
# Hourly gaps
# ---------------------------------------------------------------------------

MAX_GAP_HOURS = 6


def interpolate_row(values: np.ndarray, max_gap: int, nearest: bool = False) -> np.ndarray:
    """Fills NaN runs up to `max_gap` hours long between two known hours."""
    known = np.flatnonzero(np.isfinite(values))
    if len(known) < 2:
        return values
    out = values.copy()
    for a, b in zip(known[:-1], known[1:]):
        if 1 < b - a <= max_gap:
            hours = np.arange(a + 1, b)
            if nearest:
                out[hours] = np.where(hours - a <= b - hours, values[a], values[b])
            else:
                out[hours] = values[a] + (values[b] - values[a]) * (hours - a) / (b - a)
    return out


def fill_gaps(series: Series):
    """ICON-EU is 3-hourly after 78 h and ECMWF 6-hourly after 144 h, while
    the app reads 11:00 and 15:00 and accepts only an hour within 90 minutes."""
    d = series.data
    for k in range(d["wind_kmh"].shape[0]):
        # Direction through its vector components, so 350 -> 10 passes north.
        rad = np.radians(d["wind_dir"][k])
        sin = interpolate_row(np.sin(rad), MAX_GAP_HOURS)
        cos = interpolate_row(np.cos(rad), MAX_GAP_HOURS)
        d["wind_dir"][k] = np.mod(np.degrees(np.arctan2(sin, cos)), 360.0)
        for field in ("wind_kmh", "gust_kmh", "air_temp", "wave_m", "wave_period_s", "sea_temp"):
            d[field][k] = interpolate_row(d[field][k], MAX_GAP_HOURS)
        d["weather_code"][k] = interpolate_row(d["weather_code"][k], MAX_GAP_HOURS, nearest=True)


# ---------------------------------------------------------------------------
# Rows and upload
# ---------------------------------------------------------------------------

def rows(cells: dict[str, tuple[float, float]], series: Series, sources: str) -> list[dict]:
    rounding = {"wind_kmh": 0, "wind_dir": 0, "gust_kmh": 0, "weather_code": 0,
                "air_temp": 1, "wave_m": 2, "wave_period_s": 1, "sea_temp": 1}
    out = []
    for k, (cid, (lat, lon)) in enumerate(cells.items()):
        row = {"cell_id": cid, "latitude": lat, "longitude": lon,
               "start_time": series.start.isoformat(), "sources": sources,
               "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        for field, digits in rounding.items():
            values = series.data[field][k]
            if field == "wind_dir":
                values = np.mod(np.rint(values), 360)
            row[field] = [None if math.isnan(v) else (int(round(v)) if digits == 0 else round(float(v), digits))
                          for v in values]
            if all(v is None for v in row[field]):
                row[field] = None
        out.append(row)
    return out


def upload(url: str, service_key: str, payload: list[dict]):
    headers = {"apikey": service_key, "Authorization": f"Bearer {service_key}",
               "Content-Type": "application/json", "Prefer": "resolution=merge-duplicates,return=minimal",
               "User-Agent": USER_AGENT}
    for i in range(0, len(payload), 200):
        batch = payload[i:i + 200]
        r = requests.post(f"{url}/rest/v1/forecast_cells?on_conflict=cell_id", headers=headers,
                          data=json.dumps(batch, separators=(",", ":")), timeout=120)
        if r.status_code >= 300:
            raise RuntimeError(f"Upload failed ({r.status_code}): {r.text[:300]}")
    log(f"Uploaded {len(payload)} cells")


def has_near_term_wind(row: dict) -> bool:
    """Require a usable current reading and at least 20 paired hours in the first day."""
    pairs = [
        speed is not None and direction is not None
        for speed, direction in zip((row["wind_kmh"] or [])[:24], (row["wind_dir"] or [])[:24])
    ]
    return any(pairs[:2]) and sum(pairs) >= 20


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", metavar="FILE", help="write the rows to FILE instead of uploading")
    parser.add_argument("--limit-cells", type=int, help="process only the first N cells (testing)")
    parser.add_argument("--skip-ecmwf", action="store_true")
    parser.add_argument("--skip-copernicus", action="store_true")
    args = parser.parse_args()

    url = os.environ.get("SUPABASE_URL", "https://lrslvfjibjomohmdxsdx.supabase.co").rstrip("/")
    anon = os.environ.get("SUPABASE_ANON_KEY")
    service = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not args.dry_run and not service:
        log("SUPABASE_SERVICE_ROLE_KEY is required to upload (or use --dry-run)")
        return 2

    bundled = next((p for p in SUPPLEMENTAL_CANDIDATES if p.exists()), None)
    beaches = json.loads(bundled.read_text()) if bundled else []
    read_key = anon or service
    if read_key:
        beaches += fetch_server_beaches(url, read_key)
    else:
        log("No Supabase key: using bundled beaches only")
    cells = build_cells(beaches)
    if args.limit_cells:
        cells = dict(list(cells.items())[:args.limit_cells])
    log(f"{len(beaches)} beaches -> {len(cells)} cells")
    points = np.array(list(cells.values()), dtype=float)

    start = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    series = Series(len(cells), start)
    sources = [load_icon(series, points)]
    if not args.skip_ecmwf:
        sources.append(load_ecmwf(series, points))
    if not args.skip_copernicus:
        sources.append(load_copernicus(series, points))
    sources_text = " · ".join(s for s in sources if s)
    fill_gaps(series)

    hours_with_wind = int(np.isfinite(series.data["wind_kmh"]).any(axis=0).sum())
    log(f"Hours with wind: {hours_with_wind}/{HOURS}; sources: {sources_text}")
    if hours_with_wind < 24:
        log("Too few hours with wind: not publishing")
        return 1

    payload = rows(cells, series, sources_text)
    usable = [row for row in payload if has_near_term_wind(row)]
    coverage = len(usable) / len(payload) if payload else 0.0
    log(f"Near-term wind coverage: {len(usable)}/{len(payload)} cells ({coverage:.1%})")
    if coverage < 0.90:
        log("::error::Near-term wind coverage is below 90%; keeping the last published forecasts")
        return 1
    if len(usable) < len(payload):
        log(f"::warning::Keeping previous forecasts for {len(payload) - len(usable)} incomplete cells")
    payload = usable
    if args.dry_run:
        pathlib.Path(args.dry_run).write_text(json.dumps(payload, separators=(",", ":")))
        log(f"Wrote {len(payload)} cells to {args.dry_run}")
    else:
        upload(url, service, payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
