"""Per-pixel & per-period statistics engine and deterministic pixel inspector for raw FAO WaPOR v3 rasters.

All inputs come strictly from raw FAO WaPOR v3 GISMGR 2.0 rasters retrieved via `WaPORClient`
(official catalog scale factors and native NoData masking only). Every computed summary, aggregate,
cumulative total, and pixel statistic is explicitly labeled `is_derived=True` with `source_variables`,
exact `formula`, valid/NoData pixel counts, and unit-clear metadata.
"""

from __future__ import annotations

from datetime import date
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any, Callable, Sequence

import geopandas as gpd
import numpy as np
from pyproj import CRS, Transformer
import rasterio
from rasterio.features import geometry_mask
from shapely.geometry import MultiPolygon, Point, Polygon, box, mapping, shape

from wapor_client import (
    WaPORClient,
    WaPORValidationError,
    _acquire_cache_lock,
    parse_variable_code,
)
from weakpoints import CachedRasterStack, load_cached_raster_stack

logger = logging.getLogger("wapor_mcp.statistics")

VALID_STATS = ("max", "mean", "min", "sum", "cumulative_total", "all")
VALID_MODES = ("per_pixel", "per_period", "per_pixel_per_period")
VALID_PERIOD_GROUPS = ("dekad", "month")

_MONTH_NAMES: dict[str, str] = {
    "january": "01", "jan": "01",
    "february": "02", "feb": "02",
    "march": "03", "mar": "03",
    "april": "04", "apr": "04",
    "may": "05",
    "june": "06", "jun": "06",
    "july": "07", "jul": "07",
    "august": "08", "aug": "08",
    "september": "09", "sep": "09", "sept": "09",
    "october": "10", "oct": "10",
    "november": "11", "nov": "11",
    "december": "12", "dec": "12",
}
_MONTH_LABELS: dict[str, str] = {
    "01": "January", "02": "February", "03": "March", "04": "April",
    "05": "May", "06": "June", "07": "July", "08": "August",
    "09": "September", "10": "October", "11": "November", "12": "December",
}


# ---------------------------------------------------------------------------
# 1. Unit & Cumulative-Total Metadata
# ---------------------------------------------------------------------------


def resolve_unit_and_cumulative_meta(variable: str, unit_override: str | None = None) -> dict[str, Any]:
    """Distinguish native stored units (rate vs accumulated) from unit-correct cumulative totals."""
    meta = parse_variable_code(variable)
    raw_unit = (unit_override or meta.get("unit") or "").strip()
    freq_code = str(meta.get("frequency_code") or "").upper()
    stem = str(meta.get("variable_stem") or "").upper()
    is_daily_rate = bool(meta.get("is_dekadal_rate")) or ("/day" in raw_unit.lower())

    if is_daily_rate:
        if raw_unit.lower().startswith("mm/day"):
            cum_unit = "mm"
        elif "gc/m" in raw_unit.lower() and "/day" in raw_unit.lower():
            cum_unit = "gC/m²"
        else:
            cum_unit = re.sub(r"/day\b", "", raw_unit, flags=re.IGNORECASE).strip() or raw_unit
        is_additive = True
        cum_formula_note = (
            f"sum({meta['code']}_t * number_of_days_t) [converts daily rate ({raw_unit}) "
            f"to cumulative total ({cum_unit}) using each dekad's exact 8–11 day length]"
        )
        raw_sum_note = (
            f"sum({meta['code']}_t) [simple sum of stored {raw_unit} rate values without multiplying by days; "
            f"use cumulative_total for unit-correct {cum_unit}]"
        )
    elif stem in ("AETI", "E", "T", "I", "PCP", "RET", "NPP", "TBP") and freq_code in ("M", "A"):
        if "mm/" in raw_unit.lower():
            cum_unit = "mm"
        elif "gc/m" in raw_unit.lower():
            cum_unit = "gC/m²"
        else:
            cum_unit = raw_unit
        is_additive = True
        cum_formula_note = f"sum({meta['code']}_t) [layer is already period-accumulated ({raw_unit}) -> {cum_unit}]"
        raw_sum_note = f"sum({meta['code']}_t) [{cum_unit}]"
    else:
        cum_unit = raw_unit or "unitless"
        is_additive = False
        cum_formula_note = (
            f"sum({meta['code']}_t) [note: {meta['code']} ({raw_unit}) is a ratio/state layer, "
            "not a cumulative flux; interpret mean/min/max rather than totals]"
        )
        raw_sum_note = cum_formula_note

    return {
        "variable": meta["code"],
        "variable_stem": stem,
        "frequency_code": freq_code,
        "raw_unit": raw_unit,
        "cumulative_unit": cum_unit,
        "is_daily_rate": is_daily_rate,
        "is_additive": is_additive,
        "cumulative_formula": cum_formula_note,
        "raw_sum_formula": raw_sum_note,
    }


def _normalize_geometry(region: Any) -> Polygon | MultiPolygon:
    """Convert bbox list, GeoJSON Feature/FeatureCollection/geometry, or shapely polygon into WGS84 polygon."""
    if isinstance(region, (Polygon, MultiPolygon)):
        geom = region
    elif isinstance(region, (list, tuple)) and len(region) == 4:
        xmin, ymin, xmax, ymax = [float(v) for v in region]
        geom = box(xmin, ymin, xmax, ymax)
    elif isinstance(region, dict):
        rtype = str(region.get("type") or "")
        if rtype == "Feature" and isinstance(region.get("geometry"), dict):
            geom = shape(region["geometry"])
        elif rtype == "FeatureCollection":
            feats = region.get("features") or []
            polys = [shape(f["geometry"]) for f in feats if isinstance(f, dict) and isinstance(f.get("geometry"), dict)]
            if not polys:
                raise WaPORValidationError("FeatureCollection contains no valid geometries.")
            from shapely.ops import unary_union

            geom = unary_union(polys)
        else:
            geom = shape(region)
    else:
        raise WaPORValidationError("Study area region must be a GeoJSON Polygon/MultiPolygon or WGS84 bbox.")

    if geom.is_empty:
        raise WaPORValidationError("Study area geometry is empty.")
    if not geom.is_valid:
        geom = geom.buffer(0)
    if not isinstance(geom, (Polygon, MultiPolygon)):
        raise WaPORValidationError(f"Expected Polygon or MultiPolygon, got {geom.geom_type}.")
    return geom


def _band_days(band_meta: dict[str, Any], freq_code: str) -> int:
    """Determine exact number of days for a WaPOR band from metadata or start/end dates."""
    if band_meta.get("number_of_days") is not None:
        return max(1, int(band_meta["number_of_days"]))
    s = band_meta.get("start_date")
    e = band_meta.get("end_date")
    if s and e:
        try:
            d0 = date.fromisoformat(str(s)[:10])
            d1 = date.fromisoformat(str(e)[:10])
            return max(1, (d1 - d0).days + 1)
        except ValueError as exc:
            logger.debug("Could not parse band dates %r..%r: %s", s, e, exc)
    if freq_code == "E":
        return 1
    if freq_code == "M":
        return 30
    if freq_code == "A":
        return 365
    return 10


def _ensure_stack_loaded(
    client: WaPORClient,
    region: Any,
    variable: str,
    start: str,
    end: str,
    *,
    l3_region: str | None = None,
    allow_file_paths: bool = False,
    step_logger: Callable[[str], None] | None = None,
) -> tuple[CachedRasterStack, Polygon | MultiPolygon, dict[str, Any]]:
    """Ensure raw WaPOR v3 GeoTIFF stack is cached via WaPORClient and return `(stack, geom, ts_meta)`."""
    geom = _normalize_geometry(region)
    var_code = parse_variable_code(variable)["code"]
    if step_logger:
        step_logger(f"Loading raw FAO WaPOR v3 stack for {var_code} ({start} to {end})...")

    try:
        stack = load_cached_raster_stack(
            var_code,
            cache_dir=client.cache_dir,
            geometry=geom,
            start=start,
            end=end,
        )
        ts_meta = {
            "variable": stack.variable,
            "l3_region_used": stack.l3_region_used,
            "download_date": stack.download_date,
            "cache_hit": True,
        }
    except FileNotFoundError:
        if step_logger:
            step_logger(f"Fetching raw WaPOR v3 COGs for {var_code} from FAO GISMGR 2.0...")
        ts_res = client.get_timeseries(
            region=mapping(geom),
            variable=var_code,
            start=start,
            end=end,
            stat="mean",
            l3_region=l3_region,
            allow_file_paths=allow_file_paths,
        )
        used_l3 = (ts_res.get("region") or {}).get("l3_region_used") or l3_region
        stack = load_cached_raster_stack(
            var_code,
            cache_dir=client.cache_dir,
            geometry=geom,
            start=start,
            end=end,
        )
        ts_meta = {
            "variable": stack.variable,
            "l3_region_used": used_l3,
            "download_date": ts_res.get("download_date") or stack.download_date,
            "cache_hit": bool(ts_res.get("cache_hit", False)),
        }

    return stack, geom, ts_meta


# ---------------------------------------------------------------------------
# 2. Strict Study-Area Masking & Deterministic Stable Pixel Indexing
# ---------------------------------------------------------------------------


def build_study_area_pixel_grid(
    stack: CachedRasterStack,
    geom_wgs84: Polygon | MultiPolygon,
) -> dict[str, Any]:
    """Strictly mask `stack.data` to `geom_wgs84` and assign deterministic 1-based pixel IDs.

    Pixel IDs (`1, 2, ..., N`) are derived strictly from the physical grid cell centers inside
    `geom_wgs84`, ordered deterministically North-to-South (`-y_center_crs`), then West-to-East
    (`+x_center_crs`). Consequently, the exact same pixel keeps the exact same ID across dates,
    layer reloads, cache refreshes, and app restarts for the same grid and study area.
    """
    cube_raw = np.asarray(stack.data, dtype=np.float64)
    if cube_raw.ndim != 3:
        raise WaPORValidationError(f"Expected 3D raster stack (T, H, W), got shape {cube_raw.shape}.")
    t_len, height, width = cube_raw.shape

    src_crs = CRS.from_user_input(stack.crs)
    geom_in_src = gpd.GeoSeries([geom_wgs84], crs="EPSG:4326").to_crs(src_crs).iloc[0]
    outside_mask = geometry_mask(
        [mapping(geom_in_src)],
        out_shape=(height, width),
        transform=stack.transform,
        all_touched=True,
    )
    inside_mask = ~outside_mask

    # Mask everything outside study area to NaN; preserve native NoData (already NaN in stack.data)
    masked_cube = np.where(inside_mask[np.newaxis, :, :], cube_raw, np.nan)

    rows_arr, cols_arr = np.nonzero(inside_mask)
    if rows_arr.size == 0:
        raise WaPORValidationError("Study area polygon does not cover any raster pixels in this grid.")

    # Compute exact physical cell centers in native CRS for order-invariant deterministic numbering
    tf = stack.transform
    xs = tf.c + (cols_arr.astype(np.float64) + 0.5) * tf.a + (rows_arr.astype(np.float64) + 0.5) * tf.b
    ys = tf.f + (cols_arr.astype(np.float64) + 0.5) * tf.d + (rows_arr.astype(np.float64) + 0.5) * tf.e

    # Sort deterministically: North-to-South (-y), then West-to-East (+x)
    order = np.lexsort((np.round(xs, 4), np.round(-ys, 4)))
    rows_sorted = rows_arr[order]
    cols_sorted = cols_arr[order]
    xs_sorted = xs[order]
    ys_sorted = ys[order]

    # Transform pixel centers to WGS84 (lon, lat)
    if src_crs.to_epsg() == 4326:
        lons = xs_sorted
        lats = ys_sorted
    else:
        to_wgs = Transformer.from_crs(src_crs, CRS.from_epsg(4326), always_xy=True)
        lons, lats = to_wgs.transform(xs_sorted, ys_sorted)

    # Transform cell corners for crisp map highlight rectangles (fast vectorized half-step)
    half_x = abs(float(tf.a)) * 0.5
    half_y = abs(float(tf.e)) * 0.5
    if src_crs.to_epsg() == 4326:
        w_lons, e_lons = xs_sorted - half_x, xs_sorted + half_x
        s_lats, n_lats = ys_sorted - half_y, ys_sorted + half_y
    else:
        to_wgs = Transformer.from_crs(src_crs, CRS.from_epsg(4326), always_xy=True)
        w_lons, s_lats = to_wgs.transform(xs_sorted - half_x, ys_sorted - half_y)
        e_lons, n_lats = to_wgs.transform(xs_sorted + half_x, ys_sorted + half_y)

    # Determine per-pixel validity across the loaded timesteps (excluding NoData)
    pixel_series_2d = masked_cube[:, rows_sorted, cols_sorted]  # shape: (T, N)
    valid_counts = np.sum(np.isfinite(pixel_series_2d), axis=0)  # shape: (N,)

    id_to_idx: dict[int, int] = {}
    rc_to_id: dict[tuple[int, int], int] = {}
    valid_pixel_ids: list[int] = []
    nodata_only_pixel_ids: list[int] = []

    n_pixels = int(rows_sorted.size)
    for idx in range(n_pixels):
        pid = idx + 1  # 1-based stable pixel number
        r_i = int(rows_sorted[idx])
        c_i = int(cols_sorted[idx])
        id_to_idx[pid] = idx
        rc_to_id[(r_i, c_i)] = pid
        if int(valid_counts[idx]) > 0:
            valid_pixel_ids.append(pid)
        else:
            nodata_only_pixel_ids.append(pid)

    fp_raw = f"{src_crs.to_string()}|{round(float(tf.a), 6)}|{round(float(tf.e), 6)}|{n_pixels}|{round(float(xs_sorted[0]), 2)},{round(float(ys_sorted[0]), 2)}|{round(float(xs_sorted[-1]), 2)},{round(float(ys_sorted[-1]), 2)}"
    grid_fingerprint = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:12]

    return {
        "inside_mask": inside_mask,
        "masked_cube": masked_cube,  # (T, H, W), NaN outside area & NoData
        "pixel_series_2d": pixel_series_2d,  # (T, N) aligned to pixel_id = idx + 1
        "rows": rows_sorted,
        "cols": cols_sorted,
        "xs": xs_sorted,
        "ys": ys_sorted,
        "lons": np.asarray(lons, dtype=np.float64),
        "lats": np.asarray(lats, dtype=np.float64),
        "west_lons": np.asarray(w_lons, dtype=np.float64),
        "east_lons": np.asarray(e_lons, dtype=np.float64),
        "south_lats": np.asarray(s_lats, dtype=np.float64),
        "north_lats": np.asarray(n_lats, dtype=np.float64),
        "valid_counts": valid_counts,
        "total_timesteps": t_len,
        "total_study_area_pixels": n_pixels,
        "total_valid_pixels": len(valid_pixel_ids),
        "nodata_only_pixels": len(nodata_only_pixel_ids),
        "valid_pixel_ids": valid_pixel_ids,
        "nodata_only_pixel_ids": nodata_only_pixel_ids,
        "id_to_idx": id_to_idx,
        "rc_to_id": rc_to_id,
        "src_crs": src_crs,
        "grid_fingerprint": grid_fingerprint,
    }


def locate_pixel_at_lonlat(
    stack: CachedRasterStack,
    grid: dict[str, Any],
    lon: float,
    lat: float,
) -> int | None:
    """Resolve a clicked WGS84 `(lon, lat)` to its exact deterministic 1-based `pixel_id` inside the study area."""
    src_crs = grid["src_crs"]
    if src_crs.to_epsg() == 4326:
        px, py = float(lon), float(lat)
    else:
        to_src = Transformer.from_crs(CRS.from_epsg(4326), src_crs, always_xy=True)
        px, py = to_src.transform(float(lon), float(lat))

    row_f, col_f = rasterio.transform.rowcol(stack.transform, px, py)
    r_i, c_i = int(row_f), int(col_f)
    direct = grid["rc_to_id"].get((r_i, c_i))
    if direct is not None:
        return direct

    # If user clicked right on the boundary edge (within 1 pixel), snap to nearest inside cell
    dx = grid["xs"] - px
    dy = grid["ys"] - py
    dist2 = dx * dx + dy * dy
    nearest_idx = int(np.argmin(dist2))
    cell_step = max(abs(float(stack.transform.a)), abs(float(stack.transform.e)))
    if float(np.sqrt(dist2[nearest_idx])) <= cell_step * 1.15:
        return nearest_idx + 1
    return None


# ---------------------------------------------------------------------------
# 3. Pure Array Masked Statistics Helpers (Testable Directly on Small Cubes)
# ---------------------------------------------------------------------------


def _safe_float(val: Any, digits: int = 4) -> float | None:
    if val is None:
        return None
    f = float(val)
    if not np.isfinite(f):
        return None
    return round(f, digits)


def compute_masked_cube_stats(
    masked_cube: np.ndarray,
    days_per_step: Sequence[int],
    *,
    is_daily_rate: bool,
    inside_mask: np.ndarray,
) -> dict[str, Any]:
    """Compute strict NoData-excluding per-pixel AND per-period statistics on a masked 3D array `(T, H, W)`.

    Guarantees:
    - Pixels outside `inside_mask` or marked `NaN` (NoData) are NEVER treated as zero.
    - Per-pixel sums and cumulative totals remain `NaN` wherever a pixel has 0 valid timesteps.
    - Distinguishes raw stored value sum (`sum_raw`) from unit-correct `cumulative_total` (`rate * days`).
    """
    cube = np.where(inside_mask[np.newaxis, :, :], np.asarray(masked_cube, dtype=np.float64), np.nan)
    t_len, h, w = cube.shape
    days_arr = np.asarray([max(1, int(d)) for d in days_per_step], dtype=np.float64)
    if days_arr.shape[0] != t_len:
        raise ValueError(f"days_per_step length ({days_arr.shape[0]}) must match cube timesteps ({t_len}).")

    # Per-pixel over time (axis=0)
    finite_mask = np.isfinite(cube)
    valid_t_per_px = np.sum(finite_mask, axis=0)  # (H, W)
    has_any_t = valid_t_per_px > 0

    px_max = np.full((h, w), np.nan, dtype=np.float64)
    px_min = np.full((h, w), np.nan, dtype=np.float64)
    px_mean = np.full((h, w), np.nan, dtype=np.float64)
    px_sum_raw = np.full((h, w), np.nan, dtype=np.float64)
    px_cum_total = np.full((h, w), np.nan, dtype=np.float64)

    if np.any(has_any_t):
        valid_cols = cube[:, has_any_t]  # (T, K)
        px_max[has_any_t] = np.nanmax(valid_cols, axis=0)
        px_min[has_any_t] = np.nanmin(valid_cols, axis=0)
        px_mean[has_any_t] = np.nanmean(valid_cols, axis=0)
        px_sum_raw[has_any_t] = np.nansum(valid_cols, axis=0)
        if is_daily_rate:
            weighted = valid_cols * days_arr[:, np.newaxis]
            px_cum_total[has_any_t] = np.nansum(weighted, axis=0)
        else:
            px_cum_total[has_any_t] = px_sum_raw[has_any_t]

    # Per-period across valid pixels inside study area
    total_area_px = int(np.sum(inside_mask))
    per_period_rows: list[dict[str, Any]] = []
    for t in range(t_len):
        sl = cube[t]
        vals = sl[np.isfinite(sl)]
        n_valid = int(vals.size)
        n_nodata = max(0, total_area_px - n_valid)
        d_len = int(days_arr[t])
        if n_valid == 0:
            per_period_rows.append(
                {
                    "timestep_index": t,
                    "number_of_days": d_len,
                    "valid_pixel_count": 0,
                    "nodata_pixel_count": n_nodata,
                    "total_study_area_pixels": total_area_px,
                    "max": None,
                    "mean": None,
                    "min": None,
                    "sum": None,
                    "cumulative_total": None,
                    "period_mean_total": None,
                }
            )
        else:
            v_max = float(np.max(vals))
            v_mean = float(np.mean(vals))
            v_min = float(np.min(vals))
            v_sum = float(np.sum(vals))
            # For a single period:
            # - `sum`: simple sum of stored pixel values across valid pixels
            # - `period_mean_total` (cumulative_total for this period across the field): mean_rate * number_of_days (mm in this dekad)
            v_period_total = (v_mean * d_len) if is_daily_rate else v_mean
            per_period_rows.append(
                {
                    "timestep_index": t,
                    "number_of_days": d_len,
                    "valid_pixel_count": n_valid,
                    "nodata_pixel_count": n_nodata,
                    "total_study_area_pixels": total_area_px,
                    "max": _safe_float(v_max, 4),
                    "mean": _safe_float(v_mean, 4),
                    "min": _safe_float(v_min, 4),
                    "sum": _safe_float(v_sum, 4),
                    "cumulative_total": _safe_float(v_period_total, 4),
                    "period_mean_total": _safe_float(v_period_total, 4),
                }
            )

    return {
        "per_pixel": {
            "max": px_max,
            "mean": px_mean,
            "min": px_min,
            "sum": px_sum_raw,
            "cumulative_total": px_cum_total,
            "valid_timestep_count": valid_t_per_px,
            "valid_pixel_count": int(np.sum(has_any_t)),
            "nodata_pixel_count": int(total_area_px - np.sum(has_any_t)),
            "total_study_area_pixels": total_area_px,
        },
        "per_period": per_period_rows,
    }


def _select_band_indices(
    bands: list[dict[str, Any]],
    *,
    period_filter: Sequence[str] | str | None = None,
) -> list[int]:
    """Filter band indices by optional period/month/date filter while keeping chronological order."""
    if not period_filter:
        return list(range(len(bands)))

    tokens: list[str]
    if isinstance(period_filter, str):
        tokens = [t.strip().lower() for t in re.split(r"[,;]+", period_filter) if t.strip()]
    else:
        tokens = [str(t).strip().lower() for t in period_filter if str(t).strip()]
    if not tokens:
        return list(range(len(bands)))

    # Normalize month names ("june" -> "06")
    month_nums: set[str] = set()
    ym_prefixes: set[str] = set()
    date_ranges: list[tuple[str, str]] = []

    for tok in tokens:
        if ".." in tok:
            a, b = [p.strip() for p in tok.split("..", 1)]
            if a and b:
                date_ranges.append((a, b))
        elif re.fullmatch(r"\d{4}-\d{2}", tok):
            ym_prefixes.add(tok)
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
            date_ranges.append((tok, tok))
        elif tok in _MONTH_NAMES:
            month_nums.add(_MONTH_NAMES[tok])
        elif re.fullmatch(r"0?[1-9]|1[0-2]", tok):
            month_nums.add(tok.zfill(2))

    selected: list[int] = []
    for idx, b in enumerate(bands):
        s_date = str(b.get("start_date") or "")[:10]
        e_date = str(b.get("end_date") or s_date)[:10]
        ym = s_date[:7]
        mo = s_date[5:7]
        matched = False
        if ym in ym_prefixes or mo in month_nums:
            matched = True
        for d_a, d_b in date_ranges:
            if s_date and e_date and not (e_date < d_a or s_date > d_b):
                matched = True
                break
        if matched:
            selected.append(idx)
    return selected


def _write_stats_geotiff(
    cache_dir: Path,
    arrays_3d: np.ndarray,
    *,
    transform: Any,
    crs: Any,
    band_descriptions: list[str],
    tags: dict[str, str],
    filename_key: str,
) -> Path:
    """Persist derived float32 per-pixel statistics GeoTIFF atomically inside `cache_dir`."""
    out_dir = Path(cache_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"stats_{filename_key}.tif"
    arr32 = np.asarray(arrays_3d, dtype=np.float32)
    if arr32.ndim == 2:
        arr32 = arr32[np.newaxis, :, :]
    count, h, w = arr32.shape

    with _acquire_cache_lock(out_path.with_suffix(".lock")):
        tmp_path = out_path.with_suffix(".tmp.tif")
        with rasterio.open(
            tmp_path,
            "w",
            driver="GTiff",
            height=h,
            width=w,
            count=count,
            dtype="float32",
            crs=crs,
            transform=transform,
            nodata=np.nan,
            compress="LZW",
        ) as dst:
            dst.update_tags(**{k: str(v) for k, v in tags.items()})
            for b_idx in range(count):
                dst.write(arr32[b_idx], b_idx + 1)
                if b_idx < len(band_descriptions):
                    dst.set_band_description(b_idx + 1, band_descriptions[b_idx])
        tmp_path.replace(out_path)
    return out_path


# ---------------------------------------------------------------------------
# 4. Main Statistics Engine Entry Point (Per Pixel / Per Period / Both)
# ---------------------------------------------------------------------------


def compute_raster_statistics(
    client: WaPORClient,
    *,
    region: Any,
    variable: str,
    start: str,
    end: str,
    stat: str = "mean",
    mode: str = "per_pixel",
    period_group: str = "dekad",
    period_filter: Sequence[str] | str | None = None,
    l3_region: str | None = None,
    allow_file_paths: bool = False,
    step_logger: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Compute strictly masked derived statistics (`max`, `mean`, `min`, `sum`, `cumulative_total`, `all`)
    in `per_pixel`, `per_period`, or `per_pixel_per_period` mode over raw FAO WaPOR v3 rasters."""
    stat_norm = str(stat or "mean").strip().lower()
    if stat_norm in ("average", "avg"):
        stat_norm = "mean"
    elif stat_norm in ("maximum",):
        stat_norm = "max"
    elif stat_norm in ("minimum",):
        stat_norm = "min"
    elif stat_norm in ("cumulative", "total", "cum_total", "cumulative_sum"):
        stat_norm = "cumulative_total"
    if stat_norm not in VALID_STATS:
        raise WaPORValidationError(f"Unsupported stat '{stat}'. Choose one of: {', '.join(VALID_STATS)}.")

    mode_norm = str(mode or "per_pixel").strip().lower()
    if mode_norm not in VALID_MODES:
        raise WaPORValidationError(f"Unsupported mode '{mode}'. Choose one of: {', '.join(VALID_MODES)}.")

    pg_norm = str(period_group or "dekad").strip().lower()
    if pg_norm not in VALID_PERIOD_GROUPS:
        raise WaPORValidationError(f"Unsupported period_group '{period_group}'. Choose 'dekad' or 'month'.")

    stack, geom, ts_meta = _ensure_stack_loaded(
        client,
        region=region,
        variable=variable,
        start=start,
        end=end,
        l3_region=l3_region,
        allow_file_paths=allow_file_paths,
        step_logger=step_logger,
    )
    unit_meta = resolve_unit_and_cumulative_meta(stack.variable, unit_override=stack.unit)
    grid = build_study_area_pixel_grid(stack, geom)

    all_bands = list(stack.bands)
    sel_indices = _select_band_indices(all_bands, period_filter=period_filter)
    if not sel_indices:
        avail_months = sorted({str(b.get("start_date") or "")[:7] for b in all_bands if b.get("start_date")})
        raise WaPORValidationError(
            f"No loaded dekads matched period filter {period_filter!r}. "
            f"Loaded months in {start}..{end}: {', '.join(avail_months) or 'none'}."
        )

    sel_bands = [all_bands[i] for i in sel_indices]
    sel_cube = grid["masked_cube"][sel_indices, :, :]
    sel_days = [_band_days(b, unit_meta["frequency_code"]) for b in sel_bands]
    total_days = int(sum(sel_days))
    period_start = str(sel_bands[0].get("start_date") or start)[:10]
    period_end = str(sel_bands[-1].get("end_date") or end)[:10]

    if step_logger:
        step_logger(
            f"Computing masked {stat_norm} ({mode_norm}) across {grid['total_valid_pixels']} valid pixels "
            f"and {len(sel_bands)} timestep(s) (NoData excluded)..."
        )

    core_stats = compute_masked_cube_stats(
        sel_cube,
        sel_days,
        is_daily_rate=unit_meta["is_daily_rate"],
        inside_mask=grid["inside_mask"],
    )

    # Determine output unit & explicit formula label
    if stat_norm == "cumulative_total":
        out_unit = unit_meta["cumulative_unit"]
        sum_kind = "unit_correct_cumulative_total"
        formula_str = unit_meta["cumulative_formula"]
    elif stat_norm == "sum":
        out_unit = unit_meta["raw_unit"] if unit_meta["is_daily_rate"] else unit_meta["cumulative_unit"]
        sum_kind = "raw_stored_value_sum"
        formula_str = unit_meta["raw_sum_formula"]
    elif stat_norm == "all":
        out_unit = unit_meta["raw_unit"]
        sum_kind = "all_stats_with_unit_correct_cumulative_total"
        formula_str = (
            f"max/mean/min/sum({stack.variable}) [{unit_meta['raw_unit']}] + "
            f"cumulative_total = {unit_meta['cumulative_formula']}"
        )
    else:
        out_unit = unit_meta["raw_unit"]
        sum_kind = None
        formula_str = f"{stat_norm}({stack.variable}) across {len(sel_bands)} timestep(s) (NoData & outside-field masked)"

    # Build period series rows (annotated with exact dates)
    period_series: list[dict[str, Any]] = []
    for row, b in zip(core_stats["per_period"], sel_bands):
        s_d = str(b.get("start_date") or "")[:10]
        e_d = str(b.get("end_date") or s_d)[:10]
        primary_val = row["mean"] if stat_norm == "all" else row.get(stat_norm)
        period_series.append(
            {
                "start_date": s_d,
                "end_date": e_d,
                "period_label": f"{s_d} → {e_d}",
                "month": s_d[:7],
                "number_of_days": row["number_of_days"],
                "value": primary_val,
                "max": row["max"],
                "mean": row["mean"],
                "min": row["min"],
                "sum": row["sum"],
                "cumulative_total": row["cumulative_total"],
                "valid_pixel_count": row["valid_pixel_count"],
                "nodata_pixel_count": row["nodata_pixel_count"],
                "total_study_area_pixels": row["total_study_area_pixels"],
            }
        )

    # Optionally aggregate per-period table by month if mode == "per_period" and period_group == "month"
    monthly_series: list[dict[str, Any]] = []
    if pg_norm == "month":
        month_buckets: dict[str, list[int]] = {}
        for local_idx, b in enumerate(sel_bands):
            ym = str(b.get("start_date") or "")[:7]
            month_buckets.setdefault(ym, []).append(local_idx)
        for ym, idxs in month_buckets.items():
            sub_c = sel_cube[idxs, :, :]
            sub_d = [sel_days[i] for i in idxs]
            sub_stats = compute_masked_cube_stats(
                sub_c, sub_d, is_daily_rate=unit_meta["is_daily_rate"], inside_mask=grid["inside_mask"]
            )
            px_s = sub_stats["per_pixel"]
            valid_vals = sub_c[np.isfinite(sub_c)]
            valid_cum = px_s["cumulative_total"][np.isfinite(px_s["cumulative_total"])]
            valid_sum = px_s["sum"][np.isfinite(px_s["sum"])]
            m_max = _safe_float(np.max(valid_vals)) if valid_vals.size else None
            m_mean = _safe_float(np.mean(valid_vals)) if valid_vals.size else None
            m_min = _safe_float(np.min(valid_vals)) if valid_vals.size else None
            m_sum = _safe_float(np.mean(valid_sum)) if valid_sum.size else None
            m_cum = _safe_float(np.mean(valid_cum)) if valid_cum.size else None
            m_primary = m_mean if stat_norm == "all" else {
                "max": m_max, "mean": m_mean, "min": m_min, "sum": m_sum, "cumulative_total": m_cum
            }.get(stat_norm)
            monthly_series.append(
                {
                    "bucket_key": ym,
                    "start_date": str(sel_bands[idxs[0]].get("start_date") or "")[:10],
                    "end_date": str(sel_bands[idxs[-1]].get("end_date") or "")[:10],
                    "period_label": f"{_MONTH_LABELS.get(ym[5:7], ym)} {ym[:4]}",
                    "dekad_count": len(idxs),
                    "number_of_days": int(sum(sub_d)),
                    "value": m_primary,
                    "max": m_max,
                    "mean": m_mean,
                    "min": m_min,
                    "sum": m_sum,
                    "cumulative_total": m_cum,
                    "valid_pixel_count": px_s["valid_pixel_count"],
                    "nodata_pixel_count": px_s["nodata_pixel_count"],
                    "total_study_area_pixels": px_s["total_study_area_pixels"],
                }
            )

    # Compute raster artifact for per_pixel & per_pixel_per_period modes
    raster_path_str: str | None = None
    period_buckets_out: list[dict[str, Any]] = []
    px_map_key = "mean" if stat_norm == "all" else stat_norm

    key_seed = hashlib.sha256(
        f"{stack.variable}|{grid['grid_fingerprint']}|{period_start}|{period_end}|{mode_norm}|{stat_norm}|{pg_norm}|{period_filter}".encode("utf-8")
    ).hexdigest()[:14]

    if mode_norm == "per_pixel":
        if stat_norm == "all":
            stack_out = np.stack(
                [
                    core_stats["per_pixel"]["mean"],
                    core_stats["per_pixel"]["max"],
                    core_stats["per_pixel"]["min"],
                    core_stats["per_pixel"]["sum"],
                    core_stats["per_pixel"]["cumulative_total"],
                ],
                axis=0,
            )
            b_descs = [
                f"{stack.variable} Mean ({unit_meta['raw_unit']})",
                f"{stack.variable} Max ({unit_meta['raw_unit']})",
                f"{stack.variable} Min ({unit_meta['raw_unit']})",
                f"{stack.variable} Raw Sum ({unit_meta['raw_unit']})",
                f"{stack.variable} Cumulative Total ({unit_meta['cumulative_unit']})",
            ]
        else:
            stack_out = core_stats["per_pixel"][px_map_key]
            b_descs = [f"{stack.variable} {stat_norm} ({out_unit})"]

        tif_p = _write_stats_geotiff(
            client.cache_dir,
            stack_out,
            transform=stack.transform,
            crs=stack.crs,
            band_descriptions=b_descs,
            tags={
                "IS_DERIVED": "true",
                "SOURCE_VARIABLES": stack.variable,
                "STAT": stat_norm,
                "MODE": mode_norm,
                "UNIT": out_unit,
                "SUM_KIND": str(sum_kind or ""),
                "FORMULA": formula_str,
                "PERIOD": f"{period_start}..{period_end}",
                "VALID_PIXELS": str(core_stats["per_pixel"]["valid_pixel_count"]),
                "NODATA_PIXELS": str(core_stats["per_pixel"]["nodata_pixel_count"]),
            },
            filename_key=key_seed,
        )
        raster_path_str = str(tif_p)

    elif mode_norm == "per_pixel_per_period":
        buckets: list[tuple[str, str, list[int]]] = []
        if pg_norm == "month":
            by_m: dict[str, list[int]] = {}
            for i, b in enumerate(sel_bands):
                ym = str(b.get("start_date") or "")[:7]
                by_m.setdefault(ym, []).append(i)
            for ym, idxs in by_m.items():
                lbl = f"{_MONTH_LABELS.get(ym[5:7], ym)} {ym[:4]}"
                buckets.append((ym, lbl, idxs))
        else:
            for i, b in enumerate(sel_bands):
                sd = str(b.get("start_date") or "")[:10]
                ed = str(b.get("end_date") or sd)[:10]
                buckets.append((sd, f"{sd} → {ed}", [i]))

        bucket_arrays: list[np.ndarray] = []
        b_descs = []
        for b_idx, (bkey, blbl, idxs) in enumerate(buckets, start=1):
            sub_c = sel_cube[idxs, :, :]
            sub_d = [sel_days[i] for i in idxs]
            sub_st = compute_masked_cube_stats(
                sub_c, sub_d, is_daily_rate=unit_meta["is_daily_rate"], inside_mask=grid["inside_mask"]
            )
            arr2d = sub_st["per_pixel"][px_map_key]
            bucket_arrays.append(arr2d)
            b_descs.append(f"{bkey}: {stack.variable} {px_map_key} ({out_unit})")
            vvals = arr2d[np.isfinite(arr2d)]
            period_buckets_out.append(
                {
                    "band_index": b_idx,
                    "bucket_key": bkey,
                    "label": blbl,
                    "start_date": str(sel_bands[idxs[0]].get("start_date") or "")[:10],
                    "end_date": str(sel_bands[idxs[-1]].get("end_date") or "")[:10],
                    "dekad_count": len(idxs),
                    "total_days": int(sum(sub_d)),
                    "valid_pixel_count": int(vvals.size),
                    "nodata_pixel_count": int(grid["total_study_area_pixels"] - vvals.size),
                    "spatial_min": _safe_float(np.min(vvals)) if vvals.size else None,
                    "spatial_mean": _safe_float(np.mean(vvals)) if vvals.size else None,
                    "spatial_max": _safe_float(np.max(vvals)) if vvals.size else None,
                }
            )

        tif_p = _write_stats_geotiff(
            client.cache_dir,
            np.stack(bucket_arrays, axis=0),
            transform=stack.transform,
            crs=stack.crs,
            band_descriptions=b_descs,
            tags={
                "IS_DERIVED": "true",
                "SOURCE_VARIABLES": stack.variable,
                "STAT": stat_norm,
                "MODE": mode_norm,
                "PERIOD_GROUP": pg_norm,
                "UNIT": out_unit,
                "SUM_KIND": str(sum_kind or ""),
                "FORMULA": formula_str,
                "PERIOD": f"{period_start}..{period_end}",
            },
            filename_key=key_seed,
        )
        raster_path_str = str(tif_p)

    # Spatial summary over the full selected period
    px_primary_arr = core_stats["per_pixel"][px_map_key]
    px_valid_vals = px_primary_arr[np.isfinite(px_primary_arr)]
    cum_arr = core_stats["per_pixel"]["cumulative_total"]
    cum_valid_vals = cum_arr[np.isfinite(cum_arr)]
    raw_sum_arr = core_stats["per_pixel"]["sum"]
    raw_sum_valid = raw_sum_arr[np.isfinite(raw_sum_arr)]

    summary = {
        "stat": stat_norm,
        "mode": mode_norm,
        "period_group": pg_norm,
        "unit": out_unit,
        "raw_unit": unit_meta["raw_unit"],
        "cumulative_unit": unit_meta["cumulative_unit"],
        "sum_kind": sum_kind,
        "is_daily_rate": unit_meta["is_daily_rate"],
        "valid_pixel_count": core_stats["per_pixel"]["valid_pixel_count"],
        "nodata_pixel_count": core_stats["per_pixel"]["nodata_pixel_count"],
        "total_study_area_pixels": core_stats["per_pixel"]["total_study_area_pixels"],
        "dekad_count": len(sel_bands),
        "total_days": total_days,
        "spatial_min": _safe_float(np.min(px_valid_vals)) if px_valid_vals.size else None,
        "spatial_mean": _safe_float(np.mean(px_valid_vals)) if px_valid_vals.size else None,
        "spatial_max": _safe_float(np.max(px_valid_vals)) if px_valid_vals.size else None,
        "field_mean_cumulative_total": _safe_float(np.mean(cum_valid_vals)) if cum_valid_vals.size else None,
        "field_mean_raw_value_sum": _safe_float(np.mean(raw_sum_valid)) if raw_sum_valid.size else None,
    }

    # Plain-language conversational answer for chat
    mode_phrase = {
        "per_pixel": "per pixel across the loaded period",
        "per_period": f"per {pg_norm} across your study area",
        "per_pixel_per_period": f"per pixel grouped by {pg_norm}",
    }[mode_norm]
    stat_phrase = {
        "max": "maximum",
        "mean": "mean (average)",
        "min": "minimum",
        "sum": f"simple sum of stored {unit_meta['raw_unit']} values (not multiplied by days)",
        "cumulative_total": f"unit-correct cumulative total ({unit_meta['cumulative_unit']})",
        "all": "complete statistics (max, mean, min, raw sum, and unit-correct cumulative total)",
    }[stat_norm]
    conv_parts = [
        f"Computed derived **{stat_phrase}** for raw `{stack.variable}` **{mode_phrase}** "
        f"({period_start} to {period_end}, {len(sel_bands)} dekad(s), {total_days} days).",
        f"**Masking & NoData**: Strictly masked to your selected study area — "
        f"**{summary['valid_pixel_count']} valid pixels** included, **{summary['nodata_pixel_count']} NoData pixels** excluded (never treated as zero).",
    ]
    if summary["spatial_mean"] is not None:
        conv_parts.append(
            f"**Result range across valid pixels**: min **{summary['spatial_min']}**, "
            f"mean **{summary['spatial_mean']}**, max **{summary['spatial_max']} {out_unit}**."
        )
    if unit_meta["is_daily_rate"] and summary["field_mean_cumulative_total"] is not None:
        conv_parts.append(
            f"**Unit clarity**: Field-average unit-correct cumulative total (`rate × days`) is "
            f"**{summary['field_mean_cumulative_total']} {unit_meta['cumulative_unit']}** "
            f"(vs simple sum of raw `{unit_meta['raw_unit']}` rates = **{summary['field_mean_raw_value_sum']}**)."
        )

    return {
        "status": "ok",
        "is_derived": True,
        "data_source": f"Derived raster statistics computed strictly from raw FAO WaPOR v3 `{stack.variable}`",
        "variable": stack.variable,
        "source_variables": [stack.variable],
        "stat": stat_norm,
        "mode": mode_norm,
        "period_group": pg_norm,
        "period_filter": period_filter,
        "unit": out_unit,
        "raw_unit": unit_meta["raw_unit"],
        "cumulative_unit": unit_meta["cumulative_unit"],
        "sum_kind": sum_kind,
        "formula": formula_str,
        "actual_period": {"start": period_start, "end": period_end},
        "region": {
            "bbox_wgs84": [round(float(x), 6) for x in geom.bounds],
            "l3_region_used": ts_meta.get("l3_region_used"),
        },
        "download_date": ts_meta.get("download_date"),
        "grid_fingerprint": grid["grid_fingerprint"],
        "summary": summary,
        "period_series": monthly_series if (mode_norm == "per_period" and pg_norm == "month") else period_series,
        "dekad_series": period_series,
        "period_buckets": period_buckets_out,
        "raster_path": raster_path_str,
        "conversational_summary": " ".join(conv_parts),
        "warnings": (
            [f"{stack.variable} ({unit_meta['raw_unit']}) is a non-additive state/ratio layer; interpret sums cautiously."]
            if (stat_norm in ("sum", "cumulative_total") and not unit_meta["is_additive"])
            else []
        ),
    }


# ---------------------------------------------------------------------------
# 5. Deterministic Pixel Catalog, Inspector & Chart-All-Pixels
# ---------------------------------------------------------------------------


def _build_single_pixel_report(
    idx: int,
    grid: dict[str, Any],
    bands: list[dict[str, Any]],
    unit_meta: dict[str, Any],
    *,
    month_filter: str | None = None,
) -> dict[str, Any]:
    """Assemble full per-timestep series, period-over-period change, and NoData-excluding stats for one pixel."""
    pid = idx + 1
    series_vals = grid["pixel_series_2d"][:, idx]  # (T,)
    days_list = [_band_days(b, unit_meta["frequency_code"]) for b in bands]

    sel_idxs = _select_band_indices(bands, period_filter=month_filter) if month_filter else list(range(len(bands)))
    if not sel_idxs and month_filter:
        sel_idxs = []

    timesteps: list[dict[str, Any]] = []
    prev_val: float | None = None
    valid_vals: list[float] = []
    valid_totals: list[float] = []
    valid_days = 0
    nodata_count = 0

    for t in sel_idxs:
        b = bands[t]
        s_d = str(b.get("start_date") or "")[:10]
        e_d = str(b.get("end_date") or s_d)[:10]
        d_len = days_list[t]
        raw_v = float(series_vals[t])
        is_ok = bool(np.isfinite(raw_v))
        if is_ok:
            val_clean = round(raw_v, 4)
            step_tot = round(raw_v * d_len, 4) if unit_meta["is_daily_rate"] else val_clean
            delta = round(val_clean - prev_val, 4) if prev_val is not None else None
            pct_chg = (
                round(((val_clean - prev_val) / abs(prev_val)) * 100.0, 2)
                if (prev_val is not None and abs(prev_val) > 1e-9)
                else None
            )
            prev_val = val_clean
            valid_vals.append(raw_v)
            valid_totals.append(raw_v * d_len if unit_meta["is_daily_rate"] else raw_v)
            valid_days += d_len
        else:
            val_clean = None
            step_tot = None
            delta = None
            pct_chg = None
            nodata_count += 1

        timesteps.append(
            {
                "start_date": s_d,
                "end_date": e_d,
                "month": s_d[:7],
                "number_of_days": d_len,
                "value": val_clean,
                "dekad_total": step_tot,
                "delta_prev": delta,
                "pct_change_prev": pct_chg,
                "is_nodata": not is_ok,
            }
        )

    n_valid = len(valid_vals)
    first_to_last = round(valid_vals[-1] - valid_vals[0], 4) if n_valid >= 2 else None
    first_to_last_pct = (
        round(((valid_vals[-1] - valid_vals[0]) / abs(valid_vals[0])) * 100.0, 2)
        if (n_valid >= 2 and abs(valid_vals[0]) > 1e-9)
        else None
    )

    stats = {
        "is_derived": True,
        "raw_unit": unit_meta["raw_unit"],
        "cumulative_unit": unit_meta["cumulative_unit"],
        "is_daily_rate": unit_meta["is_daily_rate"],
        "valid_timesteps": n_valid,
        "nodata_timesteps": nodata_count,
        "total_timesteps": len(sel_idxs),
        "valid_days": valid_days,
        "max": _safe_float(max(valid_vals)) if n_valid else None,
        "mean": _safe_float(sum(valid_vals) / n_valid) if n_valid else None,
        "min": _safe_float(min(valid_vals)) if n_valid else None,
        "sum_raw_values": _safe_float(sum(valid_vals)) if n_valid else None,
        "cumulative_total": _safe_float(sum(valid_totals)) if n_valid else None,
        "first_to_last_change": first_to_last,
        "first_to_last_pct_change": first_to_last_pct,
        "formula_cumulative": unit_meta["cumulative_formula"],
        "formula_raw_sum": unit_meta["raw_sum_formula"],
    }

    return {
        "pixel_id": pid,
        "label": f"Pixel #{pid}",
        "row": int(grid["rows"][idx]),
        "col": int(grid["cols"][idx]),
        "grid_key": f"r{int(grid['rows'][idx])}_c{int(grid['cols'][idx])}",
        "lon": round(float(grid["lons"][idx]), 6),
        "lat": round(float(grid["lats"][idx]), 6),
        "cell_bounds_wgs84": [
            [round(float(grid["south_lats"][idx]), 6), round(float(grid["west_lons"][idx]), 6)],
            [round(float(grid["north_lats"][idx]), 6), round(float(grid["east_lons"][idx]), 6)],
        ],
        "has_valid_data": n_valid > 0,
        "stats": stats,
        "timeseries": timesteps,
    }


def list_field_pixels(
    client: WaPORClient,
    *,
    region: Any,
    variable: str,
    start: str,
    end: str,
    l3_region: str | None = None,
    page: int = 1,
    page_size: int = 60,
    only_valid: bool = False,
    allow_file_paths: bool = False,
) -> dict[str, Any]:
    """Return a paginated, deterministic list of numbered pixels inside the selected study area."""
    stack, geom, ts_meta = _ensure_stack_loaded(
        client,
        region=region,
        variable=variable,
        start=start,
        end=end,
        l3_region=l3_region,
        allow_file_paths=allow_file_paths,
    )
    unit_meta = resolve_unit_and_cumulative_meta(stack.variable, unit_override=stack.unit)
    grid = build_study_area_pixel_grid(stack, geom)
    days_arr = np.asarray([_band_days(b, unit_meta["frequency_code"]) for b in stack.bands], dtype=np.float64)

    candidate_ids = grid["valid_pixel_ids"] if only_valid else list(range(1, grid["total_study_area_pixels"] + 1))
    total_candidates = len(candidate_ids)
    ps = max(1, min(500, int(page_size)))
    total_pages = max(1, (total_candidates + ps - 1) // ps)
    pg = max(1, min(total_pages, int(page)))
    start_i = (pg - 1) * ps
    slice_ids = candidate_ids[start_i : start_i + ps]

    items: list[dict[str, Any]] = []
    for pid in slice_ids:
        idx = grid["id_to_idx"][pid]
        col_vals = grid["pixel_series_2d"][:, idx]
        fin = np.isfinite(col_vals)
        n_ok = int(np.sum(fin))
        if n_ok > 0:
            v_ok = col_vals[fin]
            d_ok = days_arr[fin]
            cum_v = float(np.sum(v_ok * d_ok)) if unit_meta["is_daily_rate"] else float(np.sum(v_ok))
            mean_v = float(np.mean(v_ok))
            max_v = float(np.max(v_ok))
            min_v = float(np.min(v_ok))
        else:
            cum_v = mean_v = max_v = min_v = None
        items.append(
            {
                "pixel_id": pid,
                "label": f"Pixel #{pid}",
                "row": int(grid["rows"][idx]),
                "col": int(grid["cols"][idx]),
                "lon": round(float(grid["lons"][idx]), 6),
                "lat": round(float(grid["lats"][idx]), 6),
                "cell_bounds_wgs84": [
                    [round(float(grid["south_lats"][idx]), 6), round(float(grid["west_lons"][idx]), 6)],
                    [round(float(grid["north_lats"][idx]), 6), round(float(grid["east_lons"][idx]), 6)],
                ],
                "has_valid_data": n_ok > 0,
                "valid_timesteps": n_ok,
                "nodata_timesteps": int(grid["total_timesteps"] - n_ok),
                "mean": _safe_float(mean_v),
                "max": _safe_float(max_v),
                "min": _safe_float(min_v),
                "cumulative_total": _safe_float(cum_v),
            }
        )

    return {
        "status": "ok",
        "is_derived": True,
        "variable": stack.variable,
        "source_variables": [stack.variable],
        "raw_unit": unit_meta["raw_unit"],
        "cumulative_unit": unit_meta["cumulative_unit"],
        "grid_fingerprint": grid["grid_fingerprint"],
        "total_study_area_pixels": grid["total_study_area_pixels"],
        "total_valid_pixels": grid["total_valid_pixels"],
        "nodata_only_pixels": grid["nodata_only_pixels"],
        "page": pg,
        "page_size": ps,
        "total_pages": total_pages,
        "pixels": items,
        "download_date": ts_meta.get("download_date"),
    }


def inspect_field_pixels(
    client: WaPORClient,
    *,
    region: Any,
    variable: str,
    start: str,
    end: str,
    pixel_ids: Sequence[int] | None = None,
    lon: float | None = None,
    lat: float | None = None,
    extra_variables: Sequence[str] | None = None,
    month_filter: str | None = None,
    l3_region: str | None = None,
    allow_file_paths: bool = False,
    step_logger: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Inspect one or more deterministic numbered pixels (by click `lon, lat` or explicit `pixel_ids`).

    Returns full timestep values, period-over-period changes, per-pixel statistics (max/mean/min/sum/
    unit-correct cumulative total with NoData excluded and counted), optional secondary cached layers
    sampled at the exact same pixel coordinate, and a conversational summary for chat.
    """
    stack, geom, ts_meta = _ensure_stack_loaded(
        client,
        region=region,
        variable=variable,
        start=start,
        end=end,
        l3_region=l3_region,
        allow_file_paths=allow_file_paths,
        step_logger=step_logger,
    )
    unit_meta = resolve_unit_and_cumulative_meta(stack.variable, unit_override=stack.unit)
    grid = build_study_area_pixel_grid(stack, geom)

    target_ids: list[int] = []
    if lon is not None and lat is not None:
        located = locate_pixel_at_lonlat(stack, grid, float(lon), float(lat))
        if located is None:
            raise WaPORValidationError(
                f"Clicked point ({float(lon):.5f}, {float(lat):.5f}) is outside the selected study area grid."
            )
        target_ids.append(located)

    if pixel_ids:
        for raw_pid in pixel_ids:
            pid = int(raw_pid)
            if pid not in grid["id_to_idx"]:
                raise WaPORValidationError(
                    f"Pixel #{pid} is out of range for this study area "
                    f"(valid deterministic pixel IDs are 1..{grid['total_study_area_pixels']})."
                )
            if pid not in target_ids:
                target_ids.append(pid)

    if not target_ids:
        # Default to first valid pixel if neither click nor ID was specified
        if not grid["valid_pixel_ids"]:
            raise WaPORValidationError("No valid pixels with finite values exist in this study area.")
        target_ids = [grid["valid_pixel_ids"][0]]

    pixel_reports: list[dict[str, Any]] = []
    for pid in target_ids:
        idx = grid["id_to_idx"][pid]
        rep = _build_single_pixel_report(idx, grid, stack.bands, unit_meta, month_filter=month_filter)

        # Sample any extra already-cached WaPOR layers at this pixel's exact coordinate
        extra_layers_data: list[dict[str, Any]] = []
        if extra_variables:
            for evar in extra_variables:
                try:
                    ev_code = parse_variable_code(evar)["code"]
                except WaPORValidationError:
                    continue
                if ev_code == stack.variable:
                    continue
                try:
                    estk = load_cached_raster_stack(
                        ev_code,
                        cache_dir=client.cache_dir,
                        geometry=geom,
                        start=start,
                        end=end,
                    )
                except FileNotFoundError:
                    continue
                egrid = build_study_area_pixel_grid(estk, geom)
                epid = locate_pixel_at_lonlat(estk, egrid, rep["lon"], rep["lat"])
                if epid is None:
                    continue
                e_umeta = resolve_unit_and_cumulative_meta(estk.variable, unit_override=estk.unit)
                erep = _build_single_pixel_report(
                    egrid["id_to_idx"][epid], egrid, estk.bands, e_umeta, month_filter=month_filter
                )
                extra_layers_data.append(
                    {
                        "variable": estk.variable,
                        "unit": e_umeta["raw_unit"],
                        "cumulative_unit": e_umeta["cumulative_unit"],
                        "stats": erep["stats"],
                        "timeseries": erep["timeseries"],
                    }
                )
        rep["extra_layers"] = extra_layers_data
        pixel_reports.append(rep)

    # Build conversational summary tailored to single pixel, month question, or multi-pixel comparison
    filter_label = f" during **{month_filter}**" if month_filter else f" ({start} to {end})"
    if len(pixel_reports) == 1:
        p = pixel_reports[0]
        st = p["stats"]
        if st["valid_timesteps"] == 0:
            conv = (
                f"**{p['label']}** (`row {p['row']}, col {p['col']}`, {p['lat']:.5f}°N, {p['lon']:.5f}°E) "
                f"has **0 valid timesteps** ({st['nodata_timesteps']} NoData){filter_label} for raw `{stack.variable}`."
            )
        else:
            chg_txt = ""
            if st["first_to_last_change"] is not None:
                sign = "+" if st["first_to_last_change"] >= 0 else ""
                pct = f" ({sign}{st['first_to_last_pct_change']}%)" if st["first_to_last_pct_change"] is not None else ""
                chg_txt = f" Change from first to last dekad: **{sign}{st['first_to_last_change']} {unit_meta['raw_unit']}**{pct}."
            conv = (
                f"**{p['label']}** (`row {p['row']}, col {p['col']}`, {p['lat']:.5f}°N, {p['lon']:.5f}°E) "
                f"for raw `{stack.variable}`{filter_label}: "
                f"mean **{st['mean']}**, min **{st['min']}**, max **{st['max']} {unit_meta['raw_unit']}**; "
                f"unit-correct cumulative total **{st['cumulative_total']} {unit_meta['cumulative_unit']}** "
                f"(simple sum of stored rates = {st['sum_raw_values']}; "
                f"{st['valid_timesteps']}/{st['total_timesteps']} valid timesteps, {st['nodata_timesteps']} NoData excluded)."
                f"{chg_txt}"
            )
    else:
        lines = [f"Comparison of **{', '.join(p['label'] for p in pixel_reports)}** for raw `{stack.variable}`{filter_label}:"]
        for p in pixel_reports:
            st = p["stats"]
            lines.append(
                f"• **{p['label']}** (`r{p['row']}, c{p['col']}`): mean **{st['mean']}**, "
                f"min **{st['min']}**, max **{st['max']} {unit_meta['raw_unit']}**, "
                f"cumulative total **{st['cumulative_total']} {unit_meta['cumulative_unit']}** "
                f"({st['valid_timesteps']} valid, {st['nodata_timesteps']} NoData)."
            )
        if len(pixel_reports) == 2:
            m1 = pixel_reports[0]["stats"]["mean"]
            m2 = pixel_reports[1]["stats"]["mean"]
            if m1 is not None and m2 is not None:
                diff = round(m1 - m2, 4)
                sign = "+" if diff >= 0 else ""
                lines.append(
                    f"Mean difference ({pixel_reports[0]['label']} − {pixel_reports[1]['label']}): "
                    f"**{sign}{diff} {unit_meta['raw_unit']}**."
                )
        conv = "\n".join(lines)

    source_vars = [stack.variable]
    for p in pixel_reports:
        for ex in p.get("extra_layers") or []:
            if ex["variable"] not in source_vars:
                source_vars.append(ex["variable"])

    return {
        "status": "ok",
        "is_derived": True,
        "data_source": f"Deterministic pixel inspection over raw FAO WaPOR v3 `{stack.variable}`",
        "variable": stack.variable,
        "source_variables": source_vars,
        "unit": unit_meta["raw_unit"],
        "raw_unit": unit_meta["raw_unit"],
        "cumulative_unit": unit_meta["cumulative_unit"],
        "formula": f"Deterministic row-major grid ID over study-area pixels; stats exclude NoData; cumulative = {unit_meta['cumulative_formula']}",
        "actual_period": {
            "start": str(stack.bands[0].get("start_date") or start)[:10] if stack.bands else start,
            "end": str(stack.bands[-1].get("end_date") or end)[:10] if stack.bands else end,
        },
        "month_filter": month_filter,
        "grid_fingerprint": grid["grid_fingerprint"],
        "total_study_area_pixels": grid["total_study_area_pixels"],
        "total_valid_pixels": grid["total_valid_pixels"],
        "nodata_only_pixels": grid["nodata_only_pixels"],
        "pixels": pixel_reports,
        "conversational_summary": conv,
        "download_date": ts_meta.get("download_date"),
    }


def chart_all_field_pixels(
    client: WaPORClient,
    *,
    region: Any,
    variable: str,
    start: str,
    end: str,
    display_mode: str = "auto",
    page: int = 1,
    page_size: int = 25,
    max_lines: int = 25,
    selected_pixel_ids: Sequence[int] | None = None,
    l3_region: str | None = None,
    allow_file_paths: bool = False,
    step_logger: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Build 'Chart all pixels' payload covering ALL valid pixels in the selected field.

    Computes exact all-pixel aggregate envelopes (`mean`, `min`, `max`, `p10`, `p25`, `p50`, `p75`, `p90`)
    over EVERY valid pixel in the field without dropping any pixel, alongside transparent paged or
    evenly-strided individual pixel lines and explicit coverage/sampling annotations.
    """
    stack, geom, ts_meta = _ensure_stack_loaded(
        client,
        region=region,
        variable=variable,
        start=start,
        end=end,
        l3_region=l3_region,
        allow_file_paths=allow_file_paths,
        step_logger=step_logger,
    )
    unit_meta = resolve_unit_and_cumulative_meta(stack.variable, unit_override=stack.unit)
    grid = build_study_area_pixel_grid(stack, geom)

    valid_ids = grid["valid_pixel_ids"]
    n_valid = len(valid_ids)
    if n_valid == 0:
        raise WaPORValidationError("No valid (non-NoData) pixels found inside this study area.")

    valid_idxs = [grid["id_to_idx"][pid] for pid in valid_ids]
    all_valid_cube = grid["pixel_series_2d"][:, valid_idxs]  # (T, N_valid)
    t_len = len(stack.bands)
    labels = [str(b.get("start_date") or "")[:10] for b in stack.bands]
    days_list = [_band_days(b, unit_meta["frequency_code"]) for b in stack.bands]

    # Exact aggregate envelope over ALL valid pixels (never sampled!)
    agg_rows: list[dict[str, Any]] = []
    for t in range(t_len):
        row_v = all_valid_cube[t]
        fin_v = row_v[np.isfinite(row_v)]
        if fin_v.size == 0:
            agg_rows.append(
                {
                    "start_date": labels[t],
                    "end_date": str(stack.bands[t].get("end_date") or labels[t])[:10],
                    "number_of_days": days_list[t],
                    "valid_pixel_count": 0,
                    "nodata_pixel_count": grid["total_study_area_pixels"],
                    "mean": None, "min": None, "max": None,
                    "p10": None, "p25": None, "p50": None, "p75": None, "p90": None,
                }
            )
        else:
            q10, q25, q50, q75, q90 = np.percentile(fin_v, [10, 25, 50, 75, 90])
            agg_rows.append(
                {
                    "start_date": labels[t],
                    "end_date": str(stack.bands[t].get("end_date") or labels[t])[:10],
                    "number_of_days": days_list[t],
                    "valid_pixel_count": int(fin_v.size),
                    "nodata_pixel_count": int(grid["total_study_area_pixels"] - fin_v.size),
                    "mean": _safe_float(np.mean(fin_v)),
                    "min": _safe_float(np.min(fin_v)),
                    "max": _safe_float(np.max(fin_v)),
                    "p10": _safe_float(q10),
                    "p25": _safe_float(q25),
                    "p50": _safe_float(q50),
                    "p75": _safe_float(q75),
                    "p90": _safe_float(q90),
                }
            )

    cap_lines = max(1, min(200, int(max_lines)))
    ps = max(1, min(200, int(page_size)))
    total_pages = max(1, (n_valid + ps - 1) // ps)
    pg = max(1, min(total_pages, int(page)))

    dm = str(display_mode or "auto").strip().lower()
    if dm == "auto":
        effective_mode = "all" if n_valid <= cap_lines else "sample"
    elif dm in ("all", "sample", "page", "selected"):
        effective_mode = dm
    else:
        effective_mode = "sample"

    shown_ids: list[int] = []
    if effective_mode == "all":
        if n_valid <= cap_lines:
            shown_ids = list(valid_ids)
            sampling_note = (
                f"Displaying ALL {n_valid} valid pixels (100% of field; {grid['nodata_only_pixels']} NoData-only pixels excluded). "
                f"Aggregate mean and min–max/IQR envelopes cover all {n_valid} valid pixels."
            )
        else:
            effective_mode = "sample"

    if effective_mode == "selected" and selected_pixel_ids:
        shown_ids = [int(p) for p in selected_pixel_ids if int(p) in grid["id_to_idx"]][:cap_lines]
        sampling_note = (
            f"Highlighting {len(shown_ids)} selected pixel line(s) over the aggregate mean ± min–max/IQR envelope "
            f"computed from ALL {n_valid} valid pixels in the field."
        )
    elif effective_mode == "page":
        s_i = (pg - 1) * ps
        shown_ids = valid_ids[s_i : s_i + ps]
        sampling_note = (
            f"Page {pg}/{total_pages}: showing individual lines for {len(shown_ids)} pixels "
            f"(Pixel #{shown_ids[0]}..#{shown_ids[-1]}) out of {n_valid} total valid pixels; "
            f"aggregate mean ± min–max and IQR bands cover ALL {n_valid} valid pixels without dropping data."
        )
    elif effective_mode == "sample":
        if n_valid <= cap_lines:
            shown_ids = list(valid_ids)
            sampling_note = f"Showing all {n_valid} valid pixels (100% of field)."
        else:
            sample_positions = np.linspace(0, n_valid - 1, num=cap_lines, dtype=int)
            # Deduplicate preserving order
            seen: set[int] = set()
            for pos in sample_positions:
                pid = valid_ids[int(pos)]
                if pid not in seen:
                    seen.add(pid)
                    shown_ids.append(pid)
            stride_approx = round(n_valid / max(1, len(shown_ids)), 1)
            sampling_note = (
                f"Display-sampled {len(shown_ids)} evenly spaced pixel lines (~1 every {stride_approx} pixels) "
                f"out of {n_valid} valid pixels for readability. Shaded min–max, IQR (p25–p75), and mean bands "
                f"are computed over ALL {n_valid} valid pixels (zero pixels silently dropped). "
                f"Switch to Paged mode to browse all {n_valid} individual pixels."
            )

    pixel_lines: list[dict[str, Any]] = []
    for pid in shown_ids:
        idx = grid["id_to_idx"][pid]
        arr = grid["pixel_series_2d"][:, idx]
        fin = arr[np.isfinite(arr)]
        pixel_lines.append(
            {
                "pixel_id": pid,
                "label": f"Pixel #{pid}",
                "row": int(grid["rows"][idx]),
                "col": int(grid["cols"][idx]),
                "lon": round(float(grid["lons"][idx]), 6),
                "lat": round(float(grid["lats"][idx]), 6),
                "mean": _safe_float(np.mean(fin)) if fin.size else None,
                "min": _safe_float(np.min(fin)) if fin.size else None,
                "max": _safe_float(np.max(fin)) if fin.size else None,
                "values": [_safe_float(v) for v in arr],
            }
        )

    conv = (
        f"Charting **all {n_valid} valid pixels** in the selected study area for raw `{stack.variable}` "
        f"({labels[0] if labels else start} to {labels[-1] if labels else end}, {t_len} timesteps; "
        f"{grid['nodata_only_pixels']} NoData-only pixels excluded). {sampling_note}"
    )

    return {
        "status": "ok",
        "is_derived": True,
        "data_source": f"All-pixel field distribution & deterministic pixel trajectories over raw FAO WaPOR v3 `{stack.variable}`",
        "variable": stack.variable,
        "source_variables": [stack.variable],
        "unit": unit_meta["raw_unit"],
        "raw_unit": unit_meta["raw_unit"],
        "cumulative_unit": unit_meta["cumulative_unit"],
        "formula": f"All-pixel mean/min/max/IQR over {n_valid} valid study-area pixels (NoData excluded)",
        "actual_period": {
            "start": labels[0] if labels else start,
            "end": str(stack.bands[-1].get("end_date") or end)[:10] if stack.bands else end,
        },
        "labels": labels,
        "grid_fingerprint": grid["grid_fingerprint"],
        "total_study_area_pixels": grid["total_study_area_pixels"],
        "total_valid_pixels": n_valid,
        "nodata_only_pixels": grid["nodata_only_pixels"],
        "displayed_pixel_count": len(pixel_lines),
        "display_mode": effective_mode,
        "page": pg,
        "page_size": ps,
        "total_pages": total_pages,
        "sampling_note": sampling_note,
        "aggregate_envelope": agg_rows,
        "pixel_lines": pixel_lines,
        "valid_pixel_ids_preview": valid_ids[:200],
        "conversational_summary": conv,
        "download_date": ts_meta.get("download_date"),
    }
