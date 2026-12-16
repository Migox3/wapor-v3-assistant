"""Per-pixel & per-period statistics engine and deterministic pixel inspector for raw FAO WaPOR v3 rasters.

All inputs come strictly from raw FAO WaPOR v3 GISMGR 2.0 rasters retrieved via `WaPORClient`
(official catalog scale factors and native NoData masking only). Every computed summary, aggregate,
cumulative total, and pixel statistic is explicitly labeled `is_derived=True` with `source_variables`,
exact `formula`, valid/NoData pixel counts, and unit-clear metadata.
"""

from __future__ import annotations

from datetime import date, timedelta
import hashlib
import json
import logging
import math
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
VALID_COMPARE_METRICS = ("max", "mean", "min", "sum", "cumulative_total")
VALID_MODES = ("per_pixel", "per_period", "per_pixel_per_period", "whole_selected_period")
VALID_PERIOD_GROUPS = ("dekad", "month", "whole_period")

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


def _stack_covers_request(
    stack: CachedRasterStack,
    geom_wgs84: Polygon | MultiPolygon,
    start: str,
    end: str,
) -> bool:
    """Verify a cached raster stack covers both the study polygon and the requested date range."""
    if not stack.bands:
        return False

    # 1. Verify raster spatial footprint covers the requested polygon (with half-pixel margin)
    src_crs = CRS.from_user_input(stack.crs)
    geom_in_src = gpd.GeoSeries([geom_wgs84], crs="EPSG:4326").to_crs(src_crs).iloc[0]
    h, w = int(stack.data.shape[1]), int(stack.data.shape[2])
    b_left, b_bottom, b_right, b_top = rasterio.transform.array_bounds(h, w, stack.transform)
    pad_x = abs(float(stack.transform.a)) * 1.5
    pad_y = abs(float(stack.transform.e)) * 1.5
    raster_box = box(
        min(b_left, b_right) - pad_x,
        min(b_bottom, b_top) - pad_y,
        max(b_left, b_right) + pad_x,
        max(b_bottom, b_top) + pad_y,
    )
    if not raster_box.covers(geom_in_src):
        return False

    # 2. Verify date range coverage via metadata requested_period or loaded band endpoints
    try:
        req_start = date.fromisoformat(str(start)[:10])
        req_end = date.fromisoformat(str(end)[:10])
    except ValueError:
        return True

    if stack.tif_path is not None:
        meta_path = Path(stack.tif_path).with_suffix(".meta.json")
        if meta_path.is_file():
            try:
                meta_obj = json.loads(meta_path.read_text(encoding="utf-8"))
                rp = meta_obj.get("requested_period") or {}
                rp_s = rp.get("start")
                rp_e = rp.get("end")
                if rp_s and rp_e:
                    if date.fromisoformat(str(rp_s)[:10]) <= req_start and date.fromisoformat(str(rp_e)[:10]) >= req_end:
                        return True
            except (OSError, ValueError, TypeError):
                pass

    try:
        first_s = date.fromisoformat(str(stack.bands[0].get("start_date") or "")[:10])
        last_e = date.fromisoformat(str(stack.bands[-1].get("end_date") or stack.bands[-1].get("start_date") or "")[:10])
    except ValueError:
        return True

    # Allow 12-day boundary tolerance for dekadal / monthly snaps
    tol = timedelta(days=12)
    return first_s <= (req_start + tol) and last_e >= (req_end - tol)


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

    cached_stack: CachedRasterStack | None = None
    try:
        cand = load_cached_raster_stack(
            var_code,
            cache_dir=client.cache_dir,
            geometry=geom,
            start=start,
            end=end,
        )
        if _stack_covers_request(cand, geom, start, end):
            cached_stack = cand
    except FileNotFoundError:
        cached_stack = None

    if cached_stack is not None:
        ts_meta = {
            "variable": cached_stack.variable,
            "l3_region_used": cached_stack.l3_region_used,
            "download_date": cached_stack.download_date,
            "cache_hit": True,
        }
        return cached_stack, geom, ts_meta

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
# 2b. Canonical Shared Ranking Rules (Reused Everywhere: Chat, Comparison, Crops)
# ---------------------------------------------------------------------------


def format_rank_percentile_label(rank: int, total: int, *, is_tied: bool = False, tie_group_size: int = 1) -> str:
    """Build a plain-language rank label such as 'in the top 10% of the field'."""
    if total <= 0 or rank <= 0:
        return "unranked"
    tie_suffix = f" (tied with {tie_group_size} pixels)" if is_tied and tie_group_size > 1 else ""
    if total == 1:
        return f"Rank #1 of 1{tie_suffix}"
    top_pct = max(1, min(100, int(math.ceil((float(rank) / float(total)) * 100.0))))
    if top_pct <= 50:
        return f"Rank #{rank} of {total}{tie_suffix} — in the top {top_pct}% of the field"
    bottom_pct = max(1, min(100, int(math.ceil(((float(total - rank + 1)) / float(total)) * 100.0))))
    return f"Rank #{rank} of {total}{tie_suffix} — in the bottom {bottom_pct}% of the field"


def rank_valid_items(
    items: Sequence[dict[str, Any]],
    *,
    value_key: str = "_raw_v",
    tie_break_key: str = "pixel_id",
    descending: bool = True,
    precision: int = 6,
) -> dict[str, Any]:
    """Canonical shared ranking function reused across comparison cards, chat answers, and crop suggestions.

    Rules (defined once, reused everywhere):
    - Only items with finite numeric values are eligible.
    - Values are compared at `precision` decimal places so floating-point noise never splits mathematical ties.
    - Equal values share the exact same 1-based standard competition rank (e.g. 1, 1, 3, ...).
    - All tied highest items and all tied lowest items are reported.
    """
    eligible: list[tuple[float, float, Any, dict[str, Any]]] = []
    for item in items:
        raw_v = item.get(value_key)
        if raw_v is None:
            continue
        try:
            fv = float(raw_v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(fv):
            continue
        vk = round(fv, precision)
        tb = item.get(tie_break_key, 0)
        eligible.append((vk, fv, tb, item))

    if descending:
        eligible.sort(key=lambda tup: (-tup[0], tup[2]))
    else:
        eligible.sort(key=lambda tup: (tup[0], tup[2]))

    val_counts: dict[float, int] = {}
    for vk, _, _, _ in eligible:
        val_counts[vk] = val_counts.get(vk, 0) + 1

    max_vk = max((tup[0] for tup in eligible), default=None)
    min_vk = min((tup[0] for tup in eligible), default=None)
    total = len(eligible)

    ranked: list[dict[str, Any]] = []
    tied_groups_map: dict[tuple[int, float], list[Any]] = {}
    prev_vk: float | None = None
    current_rank = 0

    for pos, (vk, fv, tb, orig) in enumerate(eligible, start=1):
        if prev_vk is None or vk != prev_vk:
            current_rank = pos
            prev_vk = vk
        grp_size = val_counts[vk]
        is_tied = grp_size > 1
        is_high = max_vk is not None and vk == max_vk
        is_low = min_vk is not None and vk == min_vk
        top_pct = max(1, min(100, int(math.ceil((float(current_rank) / float(total)) * 100.0)))) if total > 0 else 100

        rec = {k: v for k, v in orig.items() if k not in ("_val_key", "_raw_v")}
        rec["rank"] = current_rank
        rec["is_tied"] = is_tied
        rec["tie_group_size"] = grp_size
        rec["is_highest"] = is_high
        rec["is_lowest"] = is_low
        rec["percentile_top_pct"] = top_pct
        rec["rank_label"] = format_rank_percentile_label(
            current_rank, total, is_tied=is_tied, tie_group_size=grp_size
        )
        ranked.append(rec)
        if is_tied:
            tied_groups_map.setdefault((current_rank, round(fv, 4)), []).append(tb)

    highest_items = [r for r in ranked if r["is_highest"]]
    lowest_items = [r for r in ranked if r["is_lowest"]]
    tied_rank_groups = [
        {"rank": rk, "value": val, "count": len(ids), "item_ids": ids, "pixel_ids": ids}
        for (rk, val), ids in sorted(tied_groups_map.items(), key=lambda kv: kv[0][0])
    ]
    return {
        "ranked": ranked,
        "total_ranked": total,
        "highest_items": highest_items,
        "lowest_items": lowest_items,
        "highest_value": highest_items[0].get("value") if highest_items else None,
        "lowest_value": lowest_items[0].get("value") if lowest_items else None,
        "highest_is_tied": len(highest_items) > 1,
        "lowest_is_tied": len(lowest_items) > 1,
        "tied_rank_groups": tied_rank_groups,
    }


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
            if a in _MONTH_NAMES and b in _MONTH_NAMES:
                m_start = int(_MONTH_NAMES[a])
                m_end = int(_MONTH_NAMES[b])
                cur = m_start
                while True:
                    month_nums.add(f"{cur:02d}")
                    if cur == m_end:
                        break
                    cur = 1 if cur == 12 else cur + 1
            elif a and b:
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

    mode_norm = str(mode or "per_pixel").strip().lower().replace("-", "_").replace(" ", "_")
    if mode_norm in (
        "whole_period",
        "whole_range",
        "whole_selected_range",
        "whole_selected_date_range",
        "entire_period",
        "entire_selected_period",
        "entire_range",
        "full_selected_period",
        "full_range",
    ):
        mode_norm = "whole_selected_period"
    if mode_norm not in VALID_MODES:
        raise WaPORValidationError(f"Unsupported mode '{mode}'. Choose one of: {', '.join(VALID_MODES)}.")

    pg_norm = "whole_period" if mode_norm == "whole_selected_period" else str(period_group or "dekad").strip().lower()
    if pg_norm not in VALID_PERIOD_GROUPS:
        raise WaPORValidationError(f"Unsupported period_group '{period_group}'. Choose 'dekad', 'month', or 'whole_period'.")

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
    scope_desc = (
        f"whole selected period ({period_start} to {period_end}, {len(sel_bands)} timestep(s), {total_days} days, "
        f"not split by month or dekad; {core_stats['per_pixel']['valid_pixel_count']} valid pixels, "
        f"{core_stats['per_pixel']['nodata_pixel_count']} NoData excluded)"
        if mode_norm == "whole_selected_period"
        else f"{len(sel_bands)} timestep(s) ({period_start} to {period_end}; NoData & outside-field masked)"
    )
    if stat_norm == "cumulative_total":
        out_unit = unit_meta["cumulative_unit"]
        sum_kind = "unit_correct_cumulative_total"
        stat_display_label = f"Cumulative total (unit-correct, {out_unit})"
        formula_str = f"{unit_meta['cumulative_formula']} over {scope_desc}"
    elif stat_norm == "sum":
        out_unit = unit_meta["raw_unit"] if unit_meta["is_daily_rate"] else unit_meta["cumulative_unit"]
        sum_kind = "raw_stored_value_sum"
        stat_display_label = (
            f"Simple sum of stored rate values ({out_unit}, not multiplied by days)"
            if unit_meta["is_daily_rate"]
            else f"Simple sum of stored values ({out_unit})"
        )
        formula_str = f"{unit_meta['raw_sum_formula']} over {scope_desc}"
    elif stat_norm == "all":
        out_unit = unit_meta["raw_unit"]
        sum_kind = "all_stats_with_unit_correct_cumulative_total"
        stat_display_label = f"All stats (Mean/Average, Min, Max, Simple Sum [{out_unit}], Cumulative Total [{unit_meta['cumulative_unit']}])"
        formula_str = (
            f"max/mean/min/sum({stack.variable}) [{unit_meta['raw_unit']}] + "
            f"cumulative_total = {unit_meta['cumulative_formula']} over {scope_desc}"
        )
    else:
        out_unit = unit_meta["raw_unit"]
        sum_kind = None
        stat_display_label = {
            "mean": f"Mean / Average ({out_unit})",
            "max": f"Maximum ({out_unit})",
            "min": f"Minimum ({out_unit})",
        }[stat_norm]
        formula_str = f"{stat_norm}({stack.variable}) across {scope_desc}"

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

    if mode_norm in ("per_pixel", "whole_selected_period"):
        scope_tag = f"Whole Selected Period {period_start}..{period_end}" if mode_norm == "whole_selected_period" else "Per Pixel"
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
                f"{stack.variable} Mean / Average ({scope_tag}) [{unit_meta['raw_unit']}]",
                f"{stack.variable} Maximum ({scope_tag}) [{unit_meta['raw_unit']}]",
                f"{stack.variable} Minimum ({scope_tag}) [{unit_meta['raw_unit']}]",
                f"{stack.variable} Simple Raw Sum ({scope_tag}) [{unit_meta['raw_unit']}]",
                f"{stack.variable} Cumulative Total ({scope_tag}) [{unit_meta['cumulative_unit']}]",
            ]
        else:
            stack_out = core_stats["per_pixel"][px_map_key]
            b_descs = [f"{stack.variable} {stat_display_label} ({scope_tag})"]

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
                "TIMESTEPS": str(len(sel_bands)),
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
        "stat_label": stat_display_label,
        "mode": mode_norm,
        "aggregation_scope": mode_norm,
        "period_group": pg_norm,
        "date_range_start": period_start,
        "date_range_end": period_end,
        "unit": out_unit,
        "raw_unit": unit_meta["raw_unit"],
        "cumulative_unit": unit_meta["cumulative_unit"],
        "sum_kind": sum_kind,
        "is_daily_rate": unit_meta["is_daily_rate"],
        "valid_pixel_count": core_stats["per_pixel"]["valid_pixel_count"],
        "nodata_pixel_count": core_stats["per_pixel"]["nodata_pixel_count"],
        "total_study_area_pixels": core_stats["per_pixel"]["total_study_area_pixels"],
        "timesteps_count": len(sel_bands),
        "dekad_count": len(sel_bands),
        "total_days": total_days,
        "spatial_min": _safe_float(np.min(px_valid_vals)) if px_valid_vals.size else None,
        "spatial_mean": _safe_float(np.mean(px_valid_vals)) if px_valid_vals.size else None,
        "spatial_max": _safe_float(np.max(px_valid_vals)) if px_valid_vals.size else None,
        "field_mean_cumulative_total": _safe_float(np.mean(cum_valid_vals)) if cum_valid_vals.size else None,
        "field_mean_raw_value_sum": _safe_float(np.mean(raw_sum_valid)) if raw_sum_valid.size else None,
        "computed_label": f"{stat_display_label} — {scope_desc}",
    }

    # Plain-language conversational answer for chat
    mode_phrase = {
        "per_pixel": "per pixel across the loaded period",
        "per_period": f"per {pg_norm} across your study area",
        "per_pixel_per_period": f"per pixel grouped by {pg_norm}",
        "whole_selected_period": "as one aggregate value per pixel across the whole selected period (not split by month or dekad)",
    }[mode_norm]
    stat_phrase = {
        "max": "maximum",
        "mean": "mean / average",
        "min": "minimum",
        "sum": f"simple sum of stored {unit_meta['raw_unit']} values (not multiplied by days)",
        "cumulative_total": f"unit-correct cumulative total ({unit_meta['cumulative_unit']})",
        "all": "complete statistics (maximum, mean / average, minimum, simple sum of stored values, and unit-correct cumulative total)",
    }[stat_norm]
    conv_parts = [
        f"Computed derived **{stat_phrase}** for raw `{stack.variable}` **{mode_phrase}** "
        f"over **{period_start} to {period_end}** (**{len(sel_bands)} time step(s)**, {total_days} days).",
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
            f"(vs simple sum of stored `{unit_meta['raw_unit']}` values = **{summary['field_mean_raw_value_sum']}**)."
        )

    out_period_series: list[dict[str, Any]]
    if mode_norm == "whole_selected_period":
        out_period_series = []
    elif mode_norm == "per_period" and pg_norm == "month":
        out_period_series = monthly_series
    else:
        out_period_series = period_series

    return {
        "status": "ok",
        "is_derived": True,
        "data_source": f"Derived raster statistics computed strictly from raw FAO WaPOR v3 `{stack.variable}`",
        "variable": stack.variable,
        "source_variables": [stack.variable],
        "stat": stat_norm,
        "stat_label": stat_display_label,
        "mode": mode_norm,
        "period_group": pg_norm,
        "period_filter": period_filter,
        "unit": out_unit,
        "raw_unit": unit_meta["raw_unit"],
        "cumulative_unit": unit_meta["cumulative_unit"],
        "sum_kind": sum_kind,
        "formula": formula_str,
        "computed_label": summary["computed_label"],
        "actual_period": {"start": period_start, "end": period_end},
        "region": {
            "bbox_wgs84": [round(float(x), 6) for x in geom.bounds],
            "l3_region_used": ts_meta.get("l3_region_used"),
        },
        "download_date": ts_meta.get("download_date"),
        "grid_fingerprint": grid["grid_fingerprint"],
        "summary": summary,
        "period_series": out_period_series,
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

    range_start = str(bands[sel_idxs[0]].get("start_date") or "")[:10] if sel_idxs else ""
    range_end = str(bands[sel_idxs[-1]].get("end_date") or bands[sel_idxs[-1]].get("start_date") or "")[:10] if sel_idxs else ""
    sum_raw_lbl = (
        f"Simple sum of stored rate values ({unit_meta['raw_unit']}, not multiplied by days)"
        if unit_meta["is_daily_rate"]
        else f"Simple sum of stored values ({unit_meta['raw_unit']})"
    )
    cum_tot_lbl = (
        f"Unit-correct cumulative total ({unit_meta['cumulative_unit']}, rate × dekad days)"
        if unit_meta["is_daily_rate"]
        else f"Cumulative total ({unit_meta['cumulative_unit']})"
    )

    stats = {
        "is_derived": True,
        "aggregation_scope": "filtered_period" if month_filter else "whole_selected_period",
        "date_range": {"start": range_start, "end": range_end},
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
        "sum_raw_label": sum_raw_lbl,
        "cumulative_total_label": cum_tot_lbl,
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


def compare_field_pixels(
    client: WaPORClient,
    *,
    region: Any,
    variable: str,
    start: str,
    end: str,
    metric: str = "mean",
    mode: str = "whole_selected_period",
    field_name: str | None = None,
    min_valid_timesteps: int | None = None,
    l3_region: str | None = None,
    allow_file_paths: bool = False,
    step_logger: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Compare and rank all valid pixels inside the selected field on ONE chosen metric.

    Guarantees:
    - Always runs on ONE single metric (`mean`, `min`, `max`, `sum`, or `cumulative_total`).
    - Reuses existing deterministic grid-derived 1-based pixel IDs (`1..N`); never assigns or renumbers IDs.
    - Strictly masks to the study area, excludes NoData and outside-area pixels (never counts NoData as zero),
      and requires `min_valid_timesteps` valid observations per pixel; pixels below threshold are marked
      `"insufficient data"` and left out of the ranking.
    - Handles ties explicitly using standard competition ranking (equal values share the same rank) and
      returns ALL tied highest pixels and ALL tied lowest pixels.
    """
    metric_norm = str(metric or "mean").strip().lower()
    if metric_norm in ("average", "avg"):
        metric_norm = "mean"
    elif metric_norm == "maximum":
        metric_norm = "max"
    elif metric_norm == "minimum":
        metric_norm = "min"
    elif metric_norm in ("cumulative", "total", "cum_total", "cumulative_sum"):
        metric_norm = "cumulative_total"
    elif metric_norm in ("raw_sum", "simple_sum"):
        metric_norm = "sum"

    if metric_norm not in VALID_COMPARE_METRICS:
        raise WaPORValidationError(
            f"Compare Pixels runs on one chosen metric at a time ({', '.join(VALID_COMPARE_METRICS)}); got '{metric}'."
        )

    mode_norm = str(mode or "whole_selected_period").strip().lower().replace("-", "_").replace(" ", "_")
    if mode_norm in ("whole_period", "whole_range", "whole_selected_range", "entire_period", "entire_selected_period"):
        mode_norm = "whole_selected_period"
    if mode_norm not in VALID_MODES:
        mode_norm = "whole_selected_period"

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

    bands = list(stack.bands)
    t_len = len(bands)
    if t_len == 0:
        raise WaPORValidationError(f"No raw WaPOR v3 time steps found for {stack.variable} in {start}..{end}.")

    days_arr = np.asarray([_band_days(b, unit_meta["frequency_code"]) for b in bands], dtype=np.float64)
    total_days = int(np.sum(days_arr))
    period_start = str(bands[0].get("start_date") or start)[:10]
    period_end = str(bands[-1].get("end_date") or bands[-1].get("start_date") or end)[:10]

    if min_valid_timesteps is None:
        min_req = max(1, int(math.ceil(0.8 * t_len)))
        threshold_rule = f"Default (≥ 80% of loaded time steps): at least {min_req} of {t_len} valid time step(s) required"
    else:
        min_req = int(min_valid_timesteps)
        if min_req < 1:
            raise WaPORValidationError("min_valid_timesteps must be >= 1.")
        threshold_rule = f"Minimum valid time steps threshold: at least {min_req} of {t_len} valid time step(s) required"

    if metric_norm == "cumulative_total":
        out_unit = unit_meta["cumulative_unit"]
        sum_kind = "unit_correct_cumulative_total"
        metric_label = f"Cumulative Total (unit-correct, {out_unit})"
        formula_str = f"{unit_meta['cumulative_formula']} across {period_start}..{period_end}"
    elif metric_norm == "sum":
        out_unit = unit_meta["raw_unit"] if unit_meta["is_daily_rate"] else unit_meta["cumulative_unit"]
        sum_kind = "raw_stored_value_sum"
        metric_label = (
            f"Simple Sum of Stored Values ({out_unit}, not multiplied by days)"
            if unit_meta["is_daily_rate"]
            else f"Simple Sum of Stored Values ({out_unit})"
        )
        formula_str = f"{unit_meta['raw_sum_formula']} across {period_start}..{period_end}"
    else:
        out_unit = unit_meta["raw_unit"]
        sum_kind = None
        metric_label = {
            "mean": f"Mean / Average ({out_unit})",
            "min": f"Minimum ({out_unit})",
            "max": f"Maximum ({out_unit})",
        }[metric_norm]
        formula_str = f"{metric_norm}({stack.variable}) per valid pixel across {period_start}..{period_end} (NoData excluded)"

    scope_label = (
        f"Whole selected period ({period_start} → {period_end}, {t_len} time step(s), {total_days} days, not split by month or dekad)"
        if mode_norm == "whole_selected_period"
        else f"Selected period ({period_start} → {period_end}, {t_len} time step(s), {total_days} days)"
    )
    field_lbl = (field_name or "").strip() or "Selected Field"

    candidates: list[dict[str, Any]] = []
    excluded_nodata: list[dict[str, Any]] = []
    excluded_insufficient: list[dict[str, Any]] = []

    n_total = grid["total_study_area_pixels"]
    series_2d = grid["pixel_series_2d"]

    for idx in range(n_total):
        pid = idx + 1  # Existing deterministic grid-derived ID (never reassigned or renumbered)
        col_vals = series_2d[:, idx]
        fin = np.isfinite(col_vals)
        n_valid = int(np.sum(fin))
        n_nodata = int(t_len - n_valid)

        base_entry = {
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
            "valid_timesteps": n_valid,
            "nodata_timesteps": n_nodata,
            "total_timesteps": t_len,
        }

        if n_valid == 0:
            excluded_nodata.append(
                {
                    **base_entry,
                    "status": "excluded_nodata",
                    "status_label": "NoData",
                    "reason": f"All time steps are NoData (0/{t_len} valid time steps; never counted as zero)",
                }
            )
            continue

        if n_valid < min_req:
            excluded_insufficient.append(
                {
                    **base_entry,
                    "status": "insufficient_data",
                    "status_label": "insufficient data",
                    "reason": f"Insufficient data: {n_valid}/{t_len} valid time step(s) (minimum required: {min_req})",
                }
            )
            continue

        v_ok = col_vals[fin]
        d_ok = days_arr[fin]
        if metric_norm == "mean":
            raw_v = float(np.mean(v_ok))
        elif metric_norm == "min":
            raw_v = float(np.min(v_ok))
        elif metric_norm == "max":
            raw_v = float(np.max(v_ok))
        elif metric_norm == "sum":
            raw_v = float(np.sum(v_ok))
        else:  # cumulative_total
            raw_v = float(np.sum(v_ok * d_ok)) if unit_meta["is_daily_rate"] else float(np.sum(v_ok))

        val_key = round(raw_v, 6)
        candidates.append(
            {
                **base_entry,
                "status": "ranked",
                "status_label": "ranked",
                "valid_days": int(np.sum(d_ok)),
                "_raw_v": raw_v,
                "_val_key": val_key,
                "value": round(raw_v, 4),
                "unit": out_unit,
            }
        )

    # Average value across all compared valid pixels (strictly excluding NoData & insufficient-data pixels)
    all_pixels_avg_raw: float | None = (
        float(np.mean([c["_raw_v"] for c in candidates])) if candidates else None
    )
    all_pixels_avg = _safe_float(all_pixels_avg_raw, 4)

    # Apply canonical shared ranking rules (equal values share rank; all tied highest/lowest reported)
    rank_out = rank_valid_items(candidates, value_key="_raw_v", tie_break_key="pixel_id", descending=True)
    ranked_pixels: list[dict[str, Any]] = []
    for rec in rank_out["ranked"]:
        rv = rec.get("value")
        if rv is not None and all_pixels_avg_raw is not None:
            diff_abs = round(float(rv) - all_pixels_avg_raw, 4)
            if abs(all_pixels_avg_raw) < 1e-12:
                diff_pct: float | str = "N/A"
            else:
                diff_pct = round(((float(rv) - all_pixels_avg_raw) / abs(all_pixels_avg_raw)) * 100.0, 2)
        else:
            diff_abs = None
            diff_pct = "N/A"
        rec["delta_from_average"] = diff_abs
        rec["percent_diff_from_average"] = diff_pct
        ranked_pixels.append(rec)

    highest_pixels = [p for p in ranked_pixels if p["is_highest"]]
    lowest_pixels = [p for p in ranked_pixels if p["is_lowest"]]
    tied_rank_groups = rank_out["tied_rank_groups"]

    excluded_pixels = excluded_insufficient + excluded_nodata
    excluded_pixels.sort(key=lambda p: p["pixel_id"])

    exclusion_reasons: list[str] = ["Pixels outside the selected study area polygon are masked out."]
    if excluded_nodata:
        exclusion_reasons.append(
            f"{len(excluded_nodata)} pixel(s) excluded because all {t_len} time step(s) are NoData (never treated as zero)."
        )
    if excluded_insufficient:
        exclusion_reasons.append(
            f"{len(excluded_insufficient)} pixel(s) marked 'insufficient data' and left out of the ranking "
            f"(fewer than {min_req} of {t_len} valid time steps)."
        )
    if not excluded_nodata and not excluded_insufficient:
        exclusion_reasons.append(
            f"0 inside-field pixels excluded — all {len(ranked_pixels)} study-area pixels met the threshold (≥ {min_req}/{t_len} valid time steps)."
        )

    def _fmt_px_ids(px_list: list[dict[str, Any]]) -> str:
        if not px_list:
            return "none"
        ids_str = ", ".join(f"#{p['pixel_id']}" for p in px_list[:8])
        if len(px_list) > 8:
            ids_str += f" (+{len(px_list) - 8} more)"
        return ids_str

    if ranked_pixels:
        hi_val = highest_pixels[0]["value"]
        lo_val = lowest_pixels[0]["value"]
        hi_tie_txt = f" (tied across {len(highest_pixels)} pixels)" if len(highest_pixels) > 1 else ""
        lo_tie_txt = f" (tied across {len(lowest_pixels)} pixels)" if len(lowest_pixels) > 1 else ""
        plain_summary = (
            f"Compared {len(ranked_pixels)} valid pixel(s) in '{field_lbl}' on {metric_label} for raw {stack.variable} "
            f"over {scope_label}. Excluded {len(excluded_pixels)} study-area pixel(s) "
            f"({len(excluded_nodata)} NoData-only, {len(excluded_insufficient)} insufficient data < {min_req}/{t_len} valid steps). "
            f"Average of all compared pixels: {all_pixels_avg} {out_unit}. "
            f"Highest: {_fmt_px_ids(highest_pixels)} at {hi_val} {out_unit}{hi_tie_txt}. "
            f"Lowest: {_fmt_px_ids(lowest_pixels)} at {lo_val} {out_unit}{lo_tie_txt}."
        )
    else:
        hi_val = None
        lo_val = None
        plain_summary = (
            f"0 pixels in '{field_lbl}' met the minimum valid time steps threshold ({min_req} of {t_len}) "
            f"for {metric_label} on raw {stack.variable} over {scope_label}. "
            f"Excluded {len(excluded_pixels)} study-area pixel(s) "
            f"({len(excluded_nodata)} NoData-only, {len(excluded_insufficient)} insufficient data)."
        )

    return {
        "status": "ok",
        "is_derived": True,
        "evidence_type": "Derived signal",
        "data_source": f"Pixel-to-pixel ranking computed strictly from raw FAO WaPOR v3 `{stack.variable}`",
        "field_name": field_lbl,
        "variable": stack.variable,
        "source_variables": [stack.variable],
        "metric": metric_norm,
        "metric_label": metric_label,
        "mode": mode_norm,
        "scope_label": scope_label,
        "unit": out_unit,
        "raw_unit": unit_meta["raw_unit"],
        "cumulative_unit": unit_meta["cumulative_unit"],
        "sum_kind": sum_kind,
        "formula": formula_str,
        "actual_period": {"start": period_start, "end": period_end},
        "total_timesteps": t_len,
        "total_days": total_days,
        "min_valid_timesteps_required": min_req,
        "min_valid_timesteps_rule": threshold_rule,
        "grid_fingerprint": grid["grid_fingerprint"],
        "counts": {
            "total_study_area_pixels": n_total,
            "compared_pixel_count": len(ranked_pixels),
            "excluded_total_count": len(excluded_pixels),
            "excluded_nodata_count": len(excluded_nodata),
            "excluded_insufficient_data_count": len(excluded_insufficient),
            "tied_rank_group_count": len(tied_rank_groups),
            "outside_area_excluded": True,
        },
        "exclusion_reasons": exclusion_reasons,
        "all_pixels_average": all_pixels_avg,
        "highest_value": hi_val,
        "highest_is_tied": len(highest_pixels) > 1,
        "highest_pixels": highest_pixels,
        "lowest_value": lo_val,
        "lowest_is_tied": len(lowest_pixels) > 1,
        "lowest_pixels": lowest_pixels,
        "tied_rank_groups": tied_rank_groups,
        "ranked_pixels": ranked_pixels,
        "excluded_pixels": excluded_pixels,
        "plain_summary": plain_summary,
        "download_date": ts_meta.get("download_date"),
    }


def compute_pixel_vs_field_card(
    client: WaPORClient,
    *,
    region: Any,
    variable: str,
    start: str,
    end: str,
    pixel_id: int | None = None,
    lon: float | None = None,
    lat: float | None = None,
    metric: str = "mean",
    mode: str = "whole_selected_period",
    field_name: str | None = None,
    min_valid_timesteps: int | None = None,
    l3_region: str | None = None,
    allow_file_paths: bool = False,
) -> dict[str, Any]:
    """Compute Selected Pixel vs Field Statistics on the exact same scope using shared ranking rules.

    Guarantees:
    - Uses `compare_field_pixels` so field mean, highest, lowest, and rank match the comparison screen exactly.
    - Returns `"N/A"` for percent difference whenever `field_mean == 0`.
    - Labels rank reusing `rank_valid_items` (e.g. `"Rank #3 of 168 — in the top 2% of the field"`).
    """
    cmp = compare_field_pixels(
        client,
        region=region,
        variable=variable,
        start=start,
        end=end,
        metric=metric,
        mode=mode,
        field_name=field_name,
        min_valid_timesteps=min_valid_timesteps,
        l3_region=l3_region,
        allow_file_paths=allow_file_paths,
    )

    target_pid: int | None = int(pixel_id) if pixel_id is not None else None
    if target_pid is None and lon is not None and lat is not None:
        stack, geom, _ = _ensure_stack_loaded(
            client, region=region, variable=variable, start=start, end=end,
            l3_region=l3_region, allow_file_paths=allow_file_paths,
        )
        grid = build_study_area_pixel_grid(stack, geom)
        target_pid = locate_pixel_at_lonlat(stack, grid, float(lon), float(lat))
        if target_pid is None:
            raise WaPORValidationError(
                f"Point ({float(lon):.5f}, {float(lat):.5f}) is outside the selected study area."
            )

    if target_pid is None:
        if cmp["ranked_pixels"]:
            target_pid = int(cmp["ranked_pixels"][0]["pixel_id"])
        else:
            raise WaPORValidationError("No valid pixels available to compare against field statistics.")

    ranked_by_id = {int(p["pixel_id"]): p for p in cmp["ranked_pixels"]}
    excl_by_id = {int(p["pixel_id"]): p for p in cmp["excluded_pixels"]}

    unit = cmp["unit"]
    field_mean = cmp["all_pixels_average"]
    field_high = cmp["highest_value"]
    field_low = cmp["lowest_value"]
    total_compared = cmp["counts"]["compared_pixel_count"]

    if target_pid in ranked_by_id:
        px = ranked_by_id[target_pid]
        px_val = float(px["value"])
        if field_mean is not None:
            diff_abs = round(px_val - float(field_mean), 4)
            if abs(float(field_mean)) < 1e-12:
                diff_pct: float | str = "N/A"
                diff_pct_display = "N/A"
            else:
                pct_num = round(((px_val - float(field_mean)) / abs(float(field_mean))) * 100.0, 2)
                diff_pct = pct_num
                diff_pct_display = f"{'+' if pct_num >= 0 else ''}{pct_num}%"
        else:
            diff_abs = None
            diff_pct = "N/A"
            diff_pct_display = "N/A"

        return {
            "status": "ok",
            "is_derived": True,
            "evidence_type": "Derived signal",
            "field_name": cmp["field_name"],
            "variable": cmp["variable"],
            "source_variables": cmp["source_variables"],
            "metric": cmp["metric"],
            "metric_label": cmp["metric_label"],
            "mode": cmp["mode"],
            "scope_label": cmp["scope_label"],
            "actual_period": cmp["actual_period"],
            "unit": unit,
            "grid_fingerprint": cmp["grid_fingerprint"],
            "pixel_id": target_pid,
            "pixel_label": px["label"],
            "pixel_status": "ranked",
            "pixel_value": px["value"],
            "field_mean": field_mean,
            "field_highest": field_high,
            "field_highest_pixel_ids": [p["pixel_id"] for p in cmp["highest_pixels"]],
            "field_lowest": field_low,
            "field_lowest_pixel_ids": [p["pixel_id"] for p in cmp["lowest_pixels"]],
            "diff_from_mean_abs": diff_abs,
            "diff_from_mean_abs_display": (
                f"{'+' if diff_abs >= 0 else ''}{diff_abs} {unit}" if diff_abs is not None else "N/A"
            ),
            "diff_from_mean_pct": diff_pct,
            "diff_from_mean_pct_display": diff_pct_display,
            "rank": px["rank"],
            "total_ranked": total_compared,
            "is_tied": px["is_tied"],
            "tie_group_size": px["tie_group_size"],
            "percentile_top_pct": px["percentile_top_pct"],
            "rank_label": px["rank_label"],
            "valid_timesteps": px["valid_timesteps"],
            "total_timesteps": px["total_timesteps"],
            "nodata_timesteps": px["nodata_timesteps"],
            "counts": cmp["counts"],
            "min_valid_timesteps_required": cmp["min_valid_timesteps_required"],
            "cell_bounds_wgs84": px["cell_bounds_wgs84"],
            "lat": px["lat"],
            "lon": px["lon"],
        }

    if target_pid in excl_by_id:
        ex = excl_by_id[target_pid]
        return {
            "status": "ok",
            "is_derived": True,
            "evidence_type": "Derived signal",
            "field_name": cmp["field_name"],
            "variable": cmp["variable"],
            "source_variables": cmp["source_variables"],
            "metric": cmp["metric"],
            "metric_label": cmp["metric_label"],
            "mode": cmp["mode"],
            "scope_label": cmp["scope_label"],
            "actual_period": cmp["actual_period"],
            "unit": unit,
            "grid_fingerprint": cmp["grid_fingerprint"],
            "pixel_id": target_pid,
            "pixel_label": ex["label"],
            "pixel_status": ex["status"],
            "pixel_status_label": ex["status_label"],
            "pixel_exclusion_reason": ex["reason"],
            "pixel_value": None,
            "field_mean": field_mean,
            "field_highest": field_high,
            "field_highest_pixel_ids": [p["pixel_id"] for p in cmp["highest_pixels"]],
            "field_lowest": field_low,
            "field_lowest_pixel_ids": [p["pixel_id"] for p in cmp["lowest_pixels"]],
            "diff_from_mean_abs": None,
            "diff_from_mean_abs_display": "N/A",
            "diff_from_mean_pct": "N/A",
            "diff_from_mean_pct_display": "N/A",
            "rank": None,
            "total_ranked": total_compared,
            "is_tied": False,
            "tie_group_size": 0,
            "percentile_top_pct": None,
            "rank_label": f"Excluded from ranking ({ex['status_label']})",
            "valid_timesteps": ex["valid_timesteps"],
            "total_timesteps": ex["total_timesteps"],
            "nodata_timesteps": ex["nodata_timesteps"],
            "counts": cmp["counts"],
            "min_valid_timesteps_required": cmp["min_valid_timesteps_required"],
            "cell_bounds_wgs84": ex["cell_bounds_wgs84"],
            "lat": ex["lat"],
            "lon": ex["lon"],
        }

    raise WaPORValidationError(
        f"Pixel #{target_pid} is out of range for this study area (1..{cmp['counts']['total_study_area_pixels']})."
    )


def query_field_pixels_nl(
    client: WaPORClient,
    *,
    region: Any,
    variable: str,
    start: str,
    end: str,
    query_kind: str,
    metric: str = "mean",
    mode: str = "whole_selected_period",
    range_min: float | None = None,
    range_max: float | None = None,
    field_name: str | None = None,
    min_valid_timesteps: int | None = None,
    overrides_applied: Sequence[str] | None = None,
    l3_region: str | None = None,
    allow_file_paths: bool = False,
    step_logger: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Answer natural-language pixel queries (`highest`, `lowest`, or inclusive `range`) using shared ranking rules.

    Guarantees:
    - Uses `compare_field_pixels` / `rank_valid_items` so ties and NoData rules match the comparison screen.
    - Range matching is strictly inclusive of both endpoints (`range_min <= val <= range_max`) and excludes NoData.
    - Returns map highlight footprints, resolved units, layer/statistic/period used, and evidence-type tags.
    """
    qk = str(query_kind or "").strip().lower()
    if qk not in ("highest", "lowest", "range"):
        raise WaPORValidationError(f"Unsupported pixel NL query_kind '{query_kind}'. Use 'highest', 'lowest', or 'range'.")

    cmp = compare_field_pixels(
        client,
        region=region,
        variable=variable,
        start=start,
        end=end,
        metric=metric,
        mode=mode,
        field_name=field_name,
        min_valid_timesteps=min_valid_timesteps,
        l3_region=l3_region,
        allow_file_paths=allow_file_paths,
        step_logger=step_logger,
    )

    unit = cmp["unit"]
    p_start = cmp["actual_period"]["start"]
    p_end = cmp["actual_period"]["end"]
    ovr_list = list(overrides_applied or [])
    ovr_note = (
        f" Query-only override applied ({', '.join(ovr_list)}); UI selectors were not changed."
        if ovr_list
        else ""
    )

    if qk == "highest":
        matched = list(cmp["highest_pixels"])
        highlight_color = "#059669"
        if matched:
            ids_str = ", ".join(p["label"] for p in matched)
            tie_txt = f" (tied across {len(matched)} pixels sharing Rank #1)" if len(matched) > 1 else " (Rank #1)"
            conv = (
                f"[Derived signal] Highest **{cmp['metric_label']}** in **{cmp['field_name']}**: "
                f"**{ids_str}** at **{matched[0]['value']} {unit}**{tie_txt}. "
                f"Scope: [WaPOR observation] raw `{cmp['variable']}`, statistic `{cmp['metric']}` ({cmp['metric_label']}), "
                f"period `{p_start}` to `{p_end}` ({cmp['total_timesteps']} time steps; "
                f"{cmp['counts']['compared_pixel_count']} valid pixels compared, "
                f"{cmp['counts']['excluded_total_count']} NoData/insufficient-data excluded).{ovr_note}"
            )
        else:
            conv = (
                f"[Derived signal] No eligible valid pixels met the threshold ({cmp['min_valid_timesteps_required']}/"
                f"{cmp['total_timesteps']} valid steps) for raw `{cmp['variable']}` ({p_start} to {p_end}).{ovr_note}"
            )
        range_info = None

    elif qk == "lowest":
        matched = list(cmp["lowest_pixels"])
        highlight_color = "#DC2626"
        if matched:
            ids_str = ", ".join(p["label"] for p in matched)
            rank_num = matched[0]["rank"]
            tie_txt = (
                f" (tied across {len(matched)} pixels sharing Rank #{rank_num})"
                if len(matched) > 1
                else f" (Rank #{rank_num} of {cmp['counts']['compared_pixel_count']})"
            )
            conv = (
                f"[Derived signal] Lowest **{cmp['metric_label']}** in **{cmp['field_name']}**: "
                f"**{ids_str}** at **{matched[0]['value']} {unit}**{tie_txt}. "
                f"Scope: [WaPOR observation] raw `{cmp['variable']}`, statistic `{cmp['metric']}` ({cmp['metric_label']}), "
                f"period `{p_start}` to `{p_end}` ({cmp['total_timesteps']} time steps; "
                f"{cmp['counts']['compared_pixel_count']} valid pixels compared, "
                f"{cmp['counts']['excluded_total_count']} NoData/insufficient-data excluded).{ovr_note}"
            )
        else:
            conv = (
                f"[Derived signal] No eligible valid pixels met the threshold ({cmp['min_valid_timesteps_required']}/"
                f"{cmp['total_timesteps']} valid steps) for raw `{cmp['variable']}` ({p_start} to {p_end}).{ovr_note}"
            )
        range_info = None

    else:  # qk == "range" (strictly inclusive of both endpoints, NoData excluded)
        if range_min is None or range_max is None:
            raise WaPORValidationError("Range query requires both range_min and range_max.")
        lo = min(float(range_min), float(range_max))
        hi = max(float(range_min), float(range_max))
        eps = 1e-9
        matched = [
            p for p in cmp["ranked_pixels"]
            if p.get("value") is not None and (lo - eps) <= float(p["value"]) <= (hi + eps)
        ]
        matched.sort(key=lambda p: p["pixel_id"])
        highlight_color = "#F59E0B"
        range_info = {
            "min": lo,
            "max": hi,
            "inclusive": True,
            "unit": unit,
            "label": f"{lo} to {hi} {unit} (inclusive)",
        }
        ids_preview = ", ".join(p["label"] for p in matched[:12])
        if len(matched) > 12:
            ids_preview += f" (+{len(matched) - 12} more)"
        conv = (
            f"[Derived signal] Highlighted **{len(matched)} matching pixel(s)** in **{cmp['field_name']}** "
            f"with **{cmp['metric_label']}** in the inclusive range **{lo}–{hi} {unit}** "
            f"(out of {cmp['counts']['compared_pixel_count']} eligible valid pixels; NoData never included)."
            + (f" Matching IDs: {ids_preview}." if matched else " No valid pixels fell within this range.")
            + f" Scope: [WaPOR observation] raw `{cmp['variable']}`, statistic `{cmp['metric']}`, "
            f"period `{p_start}` to `{p_end}` ({cmp['total_timesteps']} time steps).{ovr_note}"
        )

    return {
        "status": "ok",
        "is_derived": True,
        "evidence_type": "Derived signal",
        "query_kind": qk,
        "field_name": cmp["field_name"],
        "variable": cmp["variable"],
        "source_variables": cmp["source_variables"],
        "metric": cmp["metric"],
        "metric_label": cmp["metric_label"],
        "mode": cmp["mode"],
        "scope_label": cmp["scope_label"],
        "actual_period": cmp["actual_period"],
        "unit": unit,
        "formula": cmp["formula"],
        "grid_fingerprint": cmp["grid_fingerprint"],
        "overrides_applied": ovr_list,
        "ui_selectors_unchanged": True,
        "range": range_info,
        "highlight_color": highlight_color,
        "matched_count": len(matched),
        "matched_pixels": matched,
        "all_pixels_average": cmp["all_pixels_average"],
        "highest_value": cmp["highest_value"],
        "lowest_value": cmp["lowest_value"],
        "counts": cmp["counts"],
        "min_valid_timesteps_required": cmp["min_valid_timesteps_required"],
        "conversational_summary": conv,
        "download_date": cmp["download_date"],
    }
