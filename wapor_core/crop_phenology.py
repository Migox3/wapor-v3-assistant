"""Derived crop phenology, exact overlap-day seasonal AETI accumulation, FAO crop reference,
offline FAO GIEWS Crop Calendar context, and confirmation-gated crop suggestion engine.

Strict scientific & data-integrity rules:
- All satellite inputs are strictly raw FAO WaPOR v3 rasters (`L*-NPP-D`, `L*-AETI-D`, `L1-RET-D`).
- Every derived phenology metric, seasonal sum, and candidate score is labeled `is_derived=True`
  and `evidence_type="Derived signal"`.
- FAO book values come exclusively from bundled static `data/crop_reference.json` and
  `data/crop_calendar_giews.json` (never fetched at runtime), always labeled `evidence_type="FAO reference"`
  with explicit region and planting-period qualifiers and citations.
- NEVER classifies crops from NPP or AETI magnitudes, NEVER invents fixed per-crop NPP/AETI ranges,
  and NEVER auto-labels a field without explicit user confirmation.
- Optional `Kc x RET` reference requirement estimate is OFF by default, labeled distinct from observed
  AETI, and NEVER used as a crop classification or ranking signal.
"""

from __future__ import annotations

from datetime import date
import json
import logging
import math
from pathlib import Path
import re
from typing import Any, Callable, Sequence

from shapely.geometry import MultiPolygon, Polygon, mapping

from wapor_client import WaPORClient, WaPORValidationError, parse_variable_code
from wapor_core.statistics import _normalize_geometry, rank_valid_items

logger = logging.getLogger("wapor_mcp.crop_phenology")

REPO_ROOT = Path(__file__).resolve().parent.parent
CROP_REFERENCE_PATH = REPO_ROOT / "data" / "crop_reference.json"
CROP_CALENDAR_PATH = REPO_ROOT / "data" / "crop_calendar_giews.json"

_MONTH_FULL: dict[int, str] = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December",
}

# Static bounding boxes for FAO-56 Table 11 regions beyond the GIEWS extract (no runtime API calls)
_STATIC_FAO56_REGION_BOXES: tuple[tuple[str, str, tuple[float, float, float, float]], ...] = (
    ("california", "California, USA", (-124.5, 32.5, -114.1, 42.0)),
    ("idaho", "Idaho, USA", (-117.3, 42.0, -111.0, 49.0)),
    ("spain", "Spain (Mediterranean)", (-9.5, 36.0, 3.5, 43.8)),
)

_CROP_REF_CACHE: dict[str, Any] | None = None
_CROP_CAL_CACHE: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# 1. Bundled Static FAO Crop Reference & Offline GIEWS Crop Calendar Loaders
# ---------------------------------------------------------------------------


def load_crop_reference() -> dict[str, Any]:
    """Load the versioned static bundled FAO crop reference table (`data/crop_reference.json`)."""
    global _CROP_REF_CACHE
    if _CROP_REF_CACHE is None:
        if not CROP_REFERENCE_PATH.is_file():
            raise FileNotFoundError(f"Bundled FAO crop reference table not found: {CROP_REFERENCE_PATH}")
        _CROP_REF_CACHE = json.loads(CROP_REFERENCE_PATH.read_text(encoding="utf-8"))
    return _CROP_REF_CACHE


def load_crop_calendar() -> dict[str, Any]:
    """Load the static offline FAO GIEWS Crop Calendar extract (`data/crop_calendar_giews.json`)."""
    global _CROP_CAL_CACHE
    if _CROP_CAL_CACHE is None:
        if not CROP_CALENDAR_PATH.is_file():
            raise FileNotFoundError(f"Bundled offline crop calendar extract not found: {CROP_CALENDAR_PATH}")
        _CROP_CAL_CACHE = json.loads(CROP_CALENDAR_PATH.read_text(encoding="utf-8"))
    return _CROP_CAL_CACHE


def _find_crop_entry(crop_query: str) -> dict[str, Any] | None:
    """Resolve a crop ID or English alias against the bundled FAO crop reference table."""
    ref = load_crop_reference()
    q = (crop_query or "").strip().lower()
    if not q:
        return None
    for crop in ref.get("crops") or []:
        if q == str(crop.get("id", "")).lower() or q == str(crop.get("canonical_name", "")).lower():
            return crop
        for alias in crop.get("names") or []:
            if q == str(alias).lower() or re.search(rf"\b{re.escape(str(alias).lower())}\b", q):
                return crop
    return None


def lookup_crop_calendar_for_geometry(region: Any) -> dict[str, Any]:
    """Resolve offline FAO GIEWS Crop Calendar context and FAO-56 region key for a field geometry.

    Never makes external runtime API calls and never guesses windows when no offline extract covers
    the field's country.
    """
    geom = _normalize_geometry(region)
    centroid = geom.centroid
    lon, lat = float(centroid.x), float(centroid.y)
    cal = load_crop_calendar()

    for entry in cal.get("countries") or []:
        xmin, ymin, xmax, ymax = [float(v) for v in entry["bbox_wgs84"]]
        if xmin <= lon <= xmax and ymin <= lat <= ymax:
            country = entry["country"]
            return {
                "calendar_available": True,
                "region_match_available": True,
                "evidence_type": "FAO reference",
                "country": country,
                "iso2": entry.get("iso2"),
                "region_key": entry.get("region_key"),
                "label": f"FAO GIEWS Crop Calendar, {country}",
                "message": f"FAO GIEWS Crop Calendar, {country} (bundled offline extract).",
                "source": cal.get("source"),
                "crops": entry.get("crops") or {},
                "centroid_lon": round(lon, 5),
                "centroid_lat": round(lat, 5),
            }

    # Check static FAO-56 Table 11 region envelopes (e.g. California, Idaho, Spain) when no GIEWS extract exists
    for reg_key, reg_label, (xmin, ymin, xmax, ymax) in _STATIC_FAO56_REGION_BOXES:
        if xmin <= lon <= xmax and ymin <= lat <= ymax:
            return {
                "calendar_available": False,
                "region_match_available": True,
                "evidence_type": "FAO reference",
                "country": reg_label,
                "iso2": None,
                "region_key": reg_key,
                "label": "Crop calendar context is unavailable for this location",
                "message": (
                    f"Crop calendar context is unavailable for this location (no bundled offline FAO GIEWS "
                    f"Crop Calendar extract covers {reg_label}); FAO-56 Table 11 regional reference ({reg_label}) is available."
                ),
                "source": cal.get("source"),
                "crops": {},
                "centroid_lon": round(lon, 5),
                "centroid_lat": round(lat, 5),
            }

    return {
        "calendar_available": False,
        "region_match_available": False,
        "evidence_type": "FAO reference",
        "country": None,
        "iso2": None,
        "region_key": None,
        "label": "Crop calendar context is unavailable for this location",
        "message": (
            "Crop calendar context is unavailable for this location "
            "(no bundled offline FAO GIEWS Crop Calendar extract covers this country)."
        ),
        "source": cal.get("source"),
        "crops": {},
        "centroid_lon": round(lon, 5),
        "centroid_lat": round(lat, 5),
    }


# ---------------------------------------------------------------------------
# 2. Pure Derived Phenology & Exact Overlap-Day Seasonal AETI Calculations
# ---------------------------------------------------------------------------


def _parse_iso(d_str: str) -> date:
    return date.fromisoformat(str(d_str)[:10])


def compute_npp_phenology(
    npp_series: Sequence[dict[str, Any]],
    *,
    window_start: str | None = None,
    window_end: str | None = None,
) -> dict[str, Any]:
    """Derive green-up start dekad, peak dekad, senescence dekad, and observed season length from raw NPP.

    Excludes NoData everywhere (never treats NoData as zero). Always labeled `is_derived=True`
    and `evidence_type="Derived signal"`.
    """
    rows = sorted(
        [dict(r) for r in npp_series if r.get("start_date")],
        key=lambda r: str(r["start_date"])[:10],
    )
    if not rows:
        return {
            "is_derived": True,
            "evidence_type": "Derived signal",
            "has_signal": False,
            "green_up_start_dekad": None,
            "peak_dekad": None,
            "senescence_dekad": None,
            "senescence_reached": False,
            "observed_season_length_days": None,
            "valid_dekads": 0,
            "nodata_dekads": 0,
            "total_dekads": 0,
            "covered_days": 0,
            "window_total_days": 0,
            "coverage_pct": 0.0,
            "formula": "Derived phenology from raw L*-NPP-D (gC/m2/day): peak = max valid NPP; green-up/senescence from 15%/25% amplitude crossings (NoData excluded).",
        }

    w_start = _parse_iso(window_start) if window_start else _parse_iso(rows[0]["start_date"])
    w_end = _parse_iso(window_end) if window_end else _parse_iso(rows[-1].get("end_date") or rows[-1]["start_date"])
    window_total_days = max(1, (w_end - w_start).days + 1)

    valid_entries: list[tuple[int, dict[str, Any], float]] = []
    valid_days = 0
    nodata_dekads = 0

    for idx, row in enumerate(rows):
        d_s = _parse_iso(row["start_date"])
        d_e = _parse_iso(row.get("end_date") or row["start_date"])
        ov_s = max(d_s, w_start)
        ov_e = min(d_e, w_end)
        ov_days = max(0, (ov_e - ov_s).days + 1) if ov_e >= ov_s else 0
        if ov_days == 0:
            continue
        raw_v = row.get("value")
        is_ok = False
        val_f = 0.0
        if raw_v is not None:
            try:
                val_f = float(raw_v)
                is_ok = math.isfinite(val_f)
            except (TypeError, ValueError):
                is_ok = False
        if is_ok:
            valid_entries.append((idx, row, val_f))
            valid_days += ov_days
        else:
            nodata_dekads += 1

    total_dekads = len(valid_entries) + nodata_dekads
    coverage_pct = round((float(valid_days) / float(window_total_days)) * 100.0, 1) if window_total_days > 0 else 0.0

    if len(valid_entries) < 3:
        return {
            "is_derived": True,
            "evidence_type": "Derived signal",
            "has_signal": False,
            "green_up_start_dekad": None,
            "peak_dekad": None,
            "senescence_dekad": None,
            "senescence_reached": False,
            "observed_season_length_days": None,
            "valid_dekads": len(valid_entries),
            "nodata_dekads": nodata_dekads,
            "total_dekads": total_dekads,
            "covered_days": valid_days,
            "window_total_days": window_total_days,
            "coverage_pct": coverage_pct,
            "formula": "Derived phenology from raw L*-NPP-D (gC/m2/day): requires >= 3 valid dekads (NoData excluded).",
        }

    vals = [v for _, _, v in valid_entries]
    min_val = min(vals)
    peak_pos = max(range(len(valid_entries)), key=lambda i: valid_entries[i][2])
    peak_val = valid_entries[peak_pos][2]
    amplitude = peak_val - min_val

    if amplitude < 0.25 or peak_val <= 0.0:
        return {
            "is_derived": True,
            "evidence_type": "Derived signal",
            "has_signal": False,
            "green_up_start_dekad": None,
            "peak_dekad": {
                "start_date": str(valid_entries[peak_pos][1]["start_date"])[:10],
                "end_date": str(valid_entries[peak_pos][1].get("end_date") or valid_entries[peak_pos][1]["start_date"])[:10],
                "npp_value": round(peak_val, 4),
                "unit": "gC/m²/day",
            },
            "senescence_dekad": None,
            "senescence_reached": False,
            "observed_season_length_days": None,
            "valid_dekads": len(valid_entries),
            "nodata_dekads": nodata_dekads,
            "total_dekads": total_dekads,
            "covered_days": valid_days,
            "window_total_days": window_total_days,
            "coverage_pct": coverage_pct,
            "reason": "No distinct green-up / senescence cycle detected in NPP amplitude.",
            "formula": "Derived phenology from raw L*-NPP-D (gC/m2/day) (NoData excluded).",
        }

    green_thresh = min_val + 0.15 * amplitude
    sen_thresh = min_val + 0.25 * amplitude

    # Walk backward from peak to locate start of sustained green-up
    green_pos = peak_pos
    for i in range(peak_pos, -1, -1):
        if valid_entries[i][2] >= green_thresh:
            green_pos = i
        else:
            break

    # Walk forward from peak to locate senescence crossing
    sen_pos = len(valid_entries) - 1
    sen_reached = False
    for i in range(peak_pos + 1, len(valid_entries)):
        if valid_entries[i][2] <= sen_thresh:
            sen_pos = i
            sen_reached = True
            break

    green_row = valid_entries[green_pos][1]
    peak_row = valid_entries[peak_pos][1]
    sen_row = valid_entries[sen_pos][1]

    g_start_str = str(green_row["start_date"])[:10]
    g_end_str = str(green_row.get("end_date") or g_start_str)[:10]
    p_start_str = str(peak_row["start_date"])[:10]
    p_end_str = str(peak_row.get("end_date") or p_start_str)[:10]
    s_start_str = str(sen_row["start_date"])[:10]
    s_end_str = str(sen_row.get("end_date") or s_start_str)[:10]

    obs_days = max(1, (_parse_iso(s_end_str) - _parse_iso(g_start_str)).days + 1)

    return {
        "is_derived": True,
        "evidence_type": "Derived signal",
        "has_signal": True,
        "green_up_start_dekad": {
            "start_date": g_start_str,
            "end_date": g_end_str,
            "month": _parse_iso(g_start_str).month,
            "month_name": _MONTH_FULL.get(_parse_iso(g_start_str).month, ""),
            "npp_value": round(valid_entries[green_pos][2], 4),
            "unit": "gC/m²/day",
        },
        "peak_dekad": {
            "start_date": p_start_str,
            "end_date": p_end_str,
            "month": _parse_iso(p_start_str).month,
            "month_name": _MONTH_FULL.get(_parse_iso(p_start_str).month, ""),
            "npp_value": round(peak_val, 4),
            "unit": "gC/m²/day",
        },
        "senescence_dekad": {
            "start_date": s_start_str,
            "end_date": s_end_str,
            "month": _parse_iso(s_start_str).month,
            "month_name": _MONTH_FULL.get(_parse_iso(s_start_str).month, ""),
            "npp_value": round(valid_entries[sen_pos][2], 4),
            "unit": "gC/m²/day",
        },
        "senescence_reached": sen_reached,
        "observed_season_length_days": obs_days,
        "season_window": {"start": g_start_str, "end": s_end_str},
        "valid_dekads": len(valid_entries),
        "nodata_dekads": nodata_dekads,
        "total_dekads": total_dekads,
        "covered_days": valid_days,
        "window_total_days": window_total_days,
        "coverage_pct": coverage_pct,
        "formula": (
            "Derived phenology from raw L*-NPP-D (gC/m²/day): green-up start = first sustained dekad >= min + 15% amplitude "
            "before peak; peak = max valid NPP dekad; senescence = first dekad <= min + 25% amplitude after peak (NoData excluded)."
        ),
    }


def compute_seasonal_aeti_mm(
    aeti_series: Sequence[dict[str, Any]],
    *,
    season_start: str,
    season_end: str,
    reference_full_season_days: int | None = None,
) -> dict[str, Any]:
    """Compute exact seasonal AETI accumulation in mm by multiplying each valid dekad's mean daily rate
    (mm/day) by the exact number of days that dekad overlaps `[season_start, season_end]`.

    Guarantees:
    - Never sums raw mm/day values directly.
    - Excludes NoData dekads completely (never counts NoData as zero).
    - Reports exact covered days vs season days.
    - When coverage is incomplete (partial season or NoData gap), sets `full_season_total_mm = None`,
      sets `is_partial_season = True`, and labels clearly as a partial-season sum with coverage.
    """
    s_dt = _parse_iso(season_start)
    e_dt = _parse_iso(season_end)
    if e_dt < s_dt:
        raise WaPORValidationError(f"season_end ({season_end}) cannot be before season_start ({season_start}).")

    window_days = (e_dt - s_dt).days + 1
    denominator_days = max(window_days, int(reference_full_season_days)) if reference_full_season_days else window_days

    accumulated_mm = 0.0
    covered_days = 0
    nodata_gap_days = 0
    valid_dekads = 0
    nodata_dekads = 0
    dekad_contributions: list[dict[str, Any]] = []

    for row in sorted(aeti_series, key=lambda r: str(r.get("start_date") or "")[:10]):
        if not row.get("start_date"):
            continue
        d_s = _parse_iso(row["start_date"])
        d_e = _parse_iso(row.get("end_date") or row["start_date"])
        ov_s = max(d_s, s_dt)
        ov_e = min(d_e, e_dt)
        if ov_e < ov_s:
            continue
        ov_days = (ov_e - ov_s).days + 1

        raw_v = row.get("value")
        is_ok = False
        val_f = 0.0
        if raw_v is not None:
            try:
                val_f = float(raw_v)
                is_ok = math.isfinite(val_f)
            except (TypeError, ValueError):
                is_ok = False

        if is_ok:
            contrib_mm = val_f * ov_days
            accumulated_mm += contrib_mm
            covered_days += ov_days
            valid_dekads += 1
            dekad_contributions.append(
                {
                    "start_date": d_s.isoformat(),
                    "end_date": d_e.isoformat(),
                    "overlap_days": ov_days,
                    "mean_rate_mm_day": round(val_f, 4),
                    "contribution_mm": round(contrib_mm, 4),
                    "is_nodata": False,
                }
            )
        else:
            nodata_gap_days += ov_days
            nodata_dekads += 1
            dekad_contributions.append(
                {
                    "start_date": d_s.isoformat(),
                    "end_date": d_e.isoformat(),
                    "overlap_days": ov_days,
                    "mean_rate_mm_day": None,
                    "contribution_mm": None,
                    "is_nodata": True,
                }
            )

    coverage_pct = round((float(covered_days) / float(denominator_days)) * 100.0, 1) if denominator_days > 0 else 0.0
    is_partial = covered_days < denominator_days or nodata_dekads > 0
    sum_mm_rounded = round(accumulated_mm, 2) if valid_dekads > 0 else None

    if sum_mm_rounded is None:
        display_label = f"No valid AETI data over 0 of {denominator_days} days (NoData excluded)"
        full_total = None
        partial_sum = None
    elif is_partial:
        display_label = f"{round(sum_mm_rounded, 1)} mm over {covered_days} of {denominator_days} days, partial season"
        full_total = None
        partial_sum = sum_mm_rounded
    else:
        display_label = f"{round(sum_mm_rounded, 1)} mm over {covered_days} of {denominator_days} days"
        full_total = sum_mm_rounded
        partial_sum = None

    return {
        "is_derived": True,
        "evidence_type": "Derived signal",
        "unit": "mm",
        "season_start": s_dt.isoformat(),
        "season_end": e_dt.isoformat(),
        "window_days": window_days,
        "season_total_days": denominator_days,
        "covered_days": covered_days,
        "nodata_gap_days": nodata_gap_days,
        "coverage_pct": coverage_pct,
        "valid_dekads": valid_dekads,
        "nodata_dekads": nodata_dekads,
        "is_partial_season": is_partial,
        "full_season_total_mm": full_total,
        "partial_season_sum_mm": partial_sum,
        "accumulated_mm": sum_mm_rounded,
        "display_label": display_label,
        "formula": "sum(valid_dekad_mean_AETI_mm_day * actual_overlap_days_with_season) [NoData excluded; never sums mm/day directly]",
        "dekad_contributions": dekad_contributions,
    }


def compute_kc_ret_requirement_estimate(
    ret_series: Sequence[dict[str, Any]],
    *,
    crop_entry: dict[str, Any],
    season_start: str,
    season_end: str,
    stage_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Optional consistency check (OFF by default, NEVER a classification signal):
    computes `Kc x RET` over the exact same overlapping days as observed AETI using raw `L1-RET-D`
    and FAO-56 Table 12 `Kc` values. Explicitly labeled distinct from observed AETI.
    """
    s_dt = _parse_iso(season_start)
    e_dt = _parse_iso(season_end)
    total_span = max(1, (e_dt - s_dt).days + 1)

    kc_meta = crop_entry.get("crop_coefficients") or {}
    kc_ini = float(kc_meta.get("kc_ini_default", 0.5))
    kc_mid = float(kc_meta.get("kc_mid", 1.15))
    kc_end = float(kc_meta.get("kc_end_default", 0.4))

    stages = (stage_entry or {}).get("stages_days") or {}
    l_ini = float(stages.get("initial", 30))
    l_dev = float(stages.get("development", 50))
    l_mid = float(stages.get("mid_season", 50))
    l_late = float(stages.get("late_season", 30))
    s_sum = max(1.0, l_ini + l_dev + l_mid + l_late)
    f_ini = l_ini / s_sum
    f_dev = (l_ini + l_dev) / s_sum
    f_mid = (l_ini + l_dev + l_mid) / s_sum

    def _kc_at_fraction(frac: float) -> float:
        f = max(0.0, min(1.0, frac))
        if f <= f_ini:
            return kc_ini
        if f <= f_dev:
            t = (f - f_ini) / max(1e-6, f_dev - f_ini)
            return kc_ini + t * (kc_mid - kc_ini)
        if f <= f_mid:
            return kc_mid
        t = (f - f_mid) / max(1e-6, 1.0 - f_mid)
        return kc_mid + t * (kc_end - kc_mid)

    req_mm = 0.0
    covered_days = 0
    valid_dekads = 0
    nodata_dekads = 0

    for row in sorted(ret_series, key=lambda r: str(r.get("start_date") or "")[:10]):
        if not row.get("start_date"):
            continue
        d_s = _parse_iso(row["start_date"])
        d_e = _parse_iso(row.get("end_date") or row["start_date"])
        ov_s = max(d_s, s_dt)
        ov_e = min(d_e, e_dt)
        if ov_e < ov_s:
            continue
        ov_days = (ov_e - ov_s).days + 1
        raw_v = row.get("value")
        is_ok = False
        val_f = 0.0
        if raw_v is not None:
            try:
                val_f = float(raw_v)
                is_ok = math.isfinite(val_f)
            except (TypeError, ValueError):
                is_ok = False
        if is_ok:
            mid_day_offset = ((ov_s - s_dt).days + (ov_e - s_dt).days) * 0.5
            kc_val = _kc_at_fraction(mid_day_offset / float(total_span))
            req_mm += kc_val * val_f * ov_days
            covered_days += ov_days
            valid_dekads += 1
        else:
            nodata_dekads += 1

    is_partial = covered_days < total_span or nodata_dekads > 0
    val_out = round(req_mm, 2) if valid_dekads > 0 else None

    return {
        "is_derived": True,
        "evidence_type": "Derived signal",
        "enabled": True,
        "used_for_classification": False,
        "label": "reference requirement estimate (Kc × RET), distinct from observed actual evapotranspiration plus interception (AETI)",
        "crop_id": crop_entry["id"],
        "crop_name": crop_entry["canonical_name"],
        "unit": "mm",
        "estimated_requirement_mm": val_out,
        "covered_days": covered_days,
        "season_total_days": total_span,
        "is_partial_season": is_partial,
        "kc_used": {"kc_ini": kc_ini, "kc_mid": kc_mid, "kc_end": kc_end, "qualifier": kc_meta.get("qualifier")},
        "fao_reference_source": kc_meta.get("source"),
        "wapor_observation_variable": "L1-RET-D",
        "formula": "sum(FAO56_Kc(stage_day) * valid_L1_RET_D_mm_day * actual_overlap_days) [NoData excluded; distinct from observed AETI]",
        "side_by_side_note": (
            "Kc × RET is a theoretical reference crop water requirement under standard non-stressed conditions "
            "[FAO reference + WaPOR observation], whereas AETI is satellite-observed actual evapotranspiration "
            "plus interception [WaPOR observation]. Never merge the two or use this comparison to classify a crop."
        ),
    }


# ---------------------------------------------------------------------------
# 3. Confirmation-Gated Crop Suggestion Ranking (Reuses Shared Ranking Rules)
# ---------------------------------------------------------------------------


def _circular_month_distance(m1: int, m2: int) -> int:
    diff = abs(int(m1) - int(m2))
    return min(diff, 12 - diff)


def suggest_crops_from_phenology(
    phenology: dict[str, Any],
    calendar_ctx: dict[str, Any],
) -> dict[str, Any]:
    """Propose ranked crop candidates ONLY when derived season coverage AND regional/calendar support exist.

    - Uses the shared `rank_valid_items` rules (ties share rank, all tied reported).
    - Scores ONLY on season timing & observed season length vs FAO-56 Table 11 & GIEWS Crop Calendar.
    - NEVER uses NPP or AETI magnitudes or Kc x RET.
    - ALWAYS presents as a user confirmation question (never auto-labels).
    """
    ref = load_crop_reference()
    has_signal = bool(phenology.get("has_signal"))
    cov_pct = float(phenology.get("coverage_pct") or 0.0)
    valid_dekads = int(phenology.get("valid_dekads") or 0)
    obs_days = phenology.get("observed_season_length_days")
    green_up = phenology.get("green_up_start_dekad") or {}
    start_month = green_up.get("month")
    start_month_name = green_up.get("month_name") or ""

    region_key = calendar_ctx.get("region_key")
    cal_avail = bool(calendar_ctx.get("calendar_available"))
    reg_avail = bool(calendar_ctx.get("region_match_available"))

    skip_reasons: list[str] = []
    if not has_signal or cov_pct < 60.0 or valid_dekads < 6 or not obs_days or int(obs_days) < 50:
        skip_reasons.append(
            f"Derived NPP season signal lacks adequate coverage or duration "
            f"(coverage {cov_pct}%, {valid_dekads} valid dekads, observed length {obs_days or 0} days)."
        )
    if not reg_avail and not cal_avail:
        skip_reasons.append(
            "No bundled FAO-56 regional match or offline FAO GIEWS Crop Calendar extract covers this field's location."
        )

    if skip_reasons:
        return {
            "is_derived": True,
            "evidence_type": "Derived signal",
            "auto_labeled": False,
            "ranking_skipped": True,
            "skip_reason": " ".join(skip_reasons),
            "candidates": [],
            "match_strength": "none",
            "question": "What crop is planted in this field? Please enter another crop or choose Unknown.",
            "options": [
                {"id": "other", "label": "Other crop"},
                {"id": "unknown", "label": "Unknown"},
            ],
        }

    scored_candidates: list[dict[str, Any]] = []
    cal_crops = calendar_ctx.get("crops") or {}

    for crop in ref.get("crops") or []:
        cid = crop["id"]
        cname = crop["canonical_name"]
        # Match regional FAO-56 Table 11 entries first
        matching_rows = [
            row for row in (crop.get("season_length") or [])
            if region_key and region_key in (row.get("region_match_keys") or [])
        ]
        if not matching_rows and cid not in cal_crops:
            continue
        if not matching_rows:
            matching_rows = list(crop.get("season_length") or [])

        best_row = None
        best_score = -1.0
        best_reason = ""

        for row in matching_rows:
            ref_days = float(row["total_days"])
            p_months = [int(m) for m in (row.get("planting_months") or [])]
            cal_info = cal_crops.get(cid)
            cal_months = [int(m) for m in (cal_info.get("planting_months") or [])] if cal_info else []
            all_plant_months = list(dict.fromkeys(p_months + cal_months))

            # 1. Season length closeness (0..1; soft linear decay, never a hard pass/fail threshold)
            day_diff = abs(float(obs_days) - ref_days)
            len_score = max(0.0, 1.0 - (day_diff / max(120.0, ref_days * 0.65)))

            # 2. Planting / green-up month timing closeness (0..1)
            if start_month and all_plant_months:
                min_m_dist = min(_circular_month_distance(int(start_month), pm) for pm in all_plant_months)
                time_score = max(0.0, 1.0 - (min_m_dist / 4.0))
            else:
                time_score = 0.5

            combined = round(0.55 * time_score + 0.45 * len_score, 4)
            if combined > best_score:
                best_score = combined
                best_row = row
                cal_note = (
                    f" Also aligns with {calendar_ctx['label']} ({cal_info['planting_window']} planting, {cal_info['harvest_window']} harvest) [FAO reference]."
                    if cal_info
                    else ""
                )
                best_reason = (
                    f"Observed season ~{int(obs_days)} days starting in {start_month_name or 'selected window'} [Derived signal] "
                    f"compared against {cname}, {row['region']}, {row['planting_period']} ({int(ref_days)} days, "
                    f"FAO-56 Table 11) [FAO reference].{cal_note}"
                )

        if best_row is not None:
            scored_candidates.append(
                {
                    "crop_id": cid,
                    "crop_name": cname,
                    "pixel_id": cid,  # deterministic tie-break key for shared rank_valid_items
                    "_raw_v": best_score,
                    "value": round(best_score, 4),
                    "match_score": round(best_score, 4),
                    "matched_reference_row": best_row,
                    "calendar_window": cal_crops.get(cid),
                    "reason": best_reason,
                    "fao_source": best_row.get("source"),
                }
            )

    if not scored_candidates:
        return {
            "is_derived": True,
            "evidence_type": "Derived signal",
            "auto_labeled": False,
            "ranking_skipped": True,
            "skip_reason": "No crop in the bundled reference table had a regional or crop-calendar match for this location.",
            "candidates": [],
            "match_strength": "none",
            "question": "What crop is planted in this field? Please enter another crop or choose Unknown.",
            "options": [
                {"id": "other", "label": "Other crop"},
                {"id": "unknown", "label": "Unknown"},
            ],
        }

    # Reuse the EXACT canonical shared ranking function (Section 2)
    ranked_out = rank_valid_items(scored_candidates, value_key="_raw_v", tie_break_key="crop_id", descending=True)
    ranked_cands = []
    for r in ranked_out["ranked"]:
        r.pop("pixel_id", None)
        ranked_cands.append(r)

    top_score = float(ranked_cands[0]["match_score"])
    is_ambiguous = (
        top_score < 0.45
        or (len(ranked_cands) >= 2 and (ranked_cands[0]["is_tied"] or (top_score - float(ranked_cands[1]["match_score"])) < 0.12))
    )
    match_strength = "weak_or_ambiguous" if is_ambiguous else "moderate_to_strong"

    names_list = [c["crop_name"] for c in ranked_cands[:3]]
    if len(names_list) >= 2:
        names_phrase = " or ".join(names_list[:2])
    else:
        names_phrase = names_list[0]

    if is_ambiguous:
        question = (
            f"The timing/length match is weak or ambiguous — does this look like {names_phrase}, "
            f"another crop, or unknown?"
        )
    else:
        question = f"Does this look like {names_phrase}?"

    options = [{"id": c["crop_id"], "label": c["crop_name"]} for c in ranked_cands] + [
        {"id": "other", "label": "Other crop"},
        {"id": "unknown", "label": "Unknown"},
    ]

    return {
        "is_derived": True,
        "evidence_type": "Derived signal",
        "auto_labeled": False,
        "ranking_skipped": False,
        "skip_reason": None,
        "candidates": ranked_cands,
        "highest_is_tied": ranked_out["highest_is_tied"],
        "match_strength": match_strength,
        "question": question,
        "options": options,
    }


# ---------------------------------------------------------------------------
# 4. Full End-to-End Field Crop Phenology & Suggestion Pipeline
# ---------------------------------------------------------------------------


def run_field_crop_phenology_analysis(
    client: WaPORClient,
    *,
    region: Any,
    start: str,
    end: str,
    level: str = "L3",
    field_name: str | None = None,
    l3_region: str | None = None,
    include_kc_ret_check: bool = False,
    kc_ret_crop_id: str | None = None,
    allow_file_paths: bool = False,
    step_logger: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run derived NPP phenology, exact overlap-day seasonal AETI accumulation, offline GIEWS crop calendar,
    confirmation-gated crop suggestion, and optional (OFF by default) Kc x RET reference requirement check."""
    geom = _normalize_geometry(region)
    lvl = str(level or "L3").strip().upper()
    if lvl not in ("L1", "L2", "L3"):
        lvl = "L3"
    npp_var = f"{lvl}-NPP-D"
    aeti_var = f"{lvl}-AETI-D"

    if step_logger:
        step_logger(f"Fetching raw WaPOR v3 {npp_var} and {aeti_var} ({start} to {end})...")

    npp_ts = client.get_timeseries(
        region=mapping(geom),
        variable=npp_var,
        start=start,
        end=end,
        stat="mean",
        l3_region=l3_region,
        allow_file_paths=allow_file_paths,
    )
    aeti_ts = client.get_timeseries(
        region=mapping(geom),
        variable=aeti_var,
        start=start,
        end=end,
        stat="mean",
        l3_region=l3_region,
        allow_file_paths=allow_file_paths,
    )

    npp_data = list(npp_ts.get("data") or [])
    aeti_data = list(aeti_ts.get("data") or [])

    if step_logger:
        step_logger("Deriving NPP phenology (green-up, peak, senescence) and overlap-day seasonal AETI...")

    phenology = compute_npp_phenology(npp_data, window_start=start, window_end=end)
    calendar_ctx = lookup_crop_calendar_for_geometry(geom)
    suggestion = suggest_crops_from_phenology(phenology, calendar_ctx)

    sw = phenology.get("season_window") or {"start": start, "end": end}
    # If senescence was not reached inside the user window, check reference length for partial-season clarity
    ref_full_days: int | None = None
    if not phenology.get("senescence_reached") and suggestion.get("candidates"):
        top_row = suggestion["candidates"][0].get("matched_reference_row") or {}
        if top_row.get("total_days"):
            ref_full_days = int(top_row["total_days"])

    seasonal_aeti = compute_seasonal_aeti_mm(
        aeti_data,
        season_start=sw["start"],
        season_end=sw["end"],
        reference_full_season_days=ref_full_days,
    )

    # Optional consistency check: OFF by default, NEVER used as a crop classification signal
    kc_ret_check: dict[str, Any] | None = None
    source_vars = [npp_var, aeti_var]
    if include_kc_ret_check:
        chosen_crop = _find_crop_entry(kc_ret_crop_id or "") if kc_ret_crop_id else None
        stage_row = None
        if chosen_crop is None and suggestion.get("candidates"):
            top_c = suggestion["candidates"][0]
            chosen_crop = _find_crop_entry(top_c["crop_id"])
            stage_row = top_c.get("matched_reference_row")
        if chosen_crop is None:
            chosen_crop = (load_crop_reference().get("crops") or [None])[0]
        if chosen_crop is not None:
            if step_logger:
                step_logger("Fetching raw WaPOR v3 L1-RET-D for optional Kc x RET reference requirement check...")
            ret_ts = client.get_timeseries(
                region=mapping(geom),
                variable="L1-RET-D",
                start=sw["start"],
                end=sw["end"],
                stat="mean",
                allow_file_paths=allow_file_paths,
            )
            kc_ret_check = compute_kc_ret_requirement_estimate(
                list(ret_ts.get("data") or []),
                crop_entry=chosen_crop,
                season_start=sw["start"],
                season_end=sw["end"],
                stage_entry=stage_row,
            )
            source_vars.append("L1-RET-D")

    field_lbl = (field_name or "").strip() or "Selected Field"

    # Assemble strictly evidence-labeled conversational summary (never blending evidence types without labels)
    parts: list[str] = []
    if phenology["has_signal"]:
        g_d = phenology["green_up_start_dekad"]
        p_d = phenology["peak_dekad"]
        s_d = phenology["senescence_dekad"]
        parts.append(
            f"[Derived signal] From [WaPOR observation] raw `{npp_var}` ({start} to {end}), "
            f"derived phenology for **{field_lbl}**: green-up `{g_d['start_date']}`, "
            f"peak `{p_d['start_date']}`, senescence `{s_d['start_date']}`, "
            f"observed season length **~{phenology['observed_season_length_days']} days** "
            f"(coverage: {phenology['coverage_pct']}%)."
        )
    else:
        parts.append(
            f"[Derived signal] From [WaPOR observation] raw `{npp_var}` ({start} to {end}), "
            f"no complete green-up/senescence season cycle could be derived for **{field_lbl}** "
            f"(coverage: {phenology['coverage_pct']}%, {phenology['valid_dekads']} valid dekads)."
        )

    parts.append(
        f"[Derived signal] Seasonal AETI accumulation from [WaPOR observation] raw `{aeti_var}`: "
        f"**{seasonal_aeti['display_label']}**."
    )
    parts.append(f"[FAO reference] {calendar_ctx['message']}")

    if suggestion["ranking_skipped"]:
        parts.append(f"[Derived signal] Crop ranking skipped: {suggestion['skip_reason']} {suggestion['question']}")
    else:
        top_reasons = " ".join(c["reason"] for c in suggestion["candidates"][:2])
        parts.append(f"{top_reasons} **{suggestion['question']}**")

    return {
        "status": "ok",
        "is_derived": True,
        "evidence_type": "Derived signal",
        "field_name": field_lbl,
        "variable": npp_var,
        "source_variables": source_vars,
        "actual_period": {"start": start, "end": end},
        "phenology": phenology,
        "seasonal_aeti": seasonal_aeti,
        "crop_calendar": calendar_ctx,
        "crop_suggestion": suggestion,
        "kc_ret_consistency_check": kc_ret_check,
        "kc_ret_check_enabled": bool(include_kc_ret_check),
        "formula": "Derived NPP phenology + overlap-day AETI accumulation (mm) + timing/length crop matching against bundled FAO-56 Table 11 & GIEWS Crop Calendar",
        "conversational_summary": " ".join(parts),
        "download_date": aeti_ts.get("download_date") or npp_ts.get("download_date"),
    }


# ---------------------------------------------------------------------------
# 5. English-Only FAO Crop Reference Q&A for Chat (Section 11)
# ---------------------------------------------------------------------------


def answer_crop_reference_question(text: str) -> dict[str, Any] | None:
    """Answer English-only crop reference questions strictly from bundled `data/crop_reference.json`.

    Handles:
    - Growing season length questions (winter wheat, maize / corn) with exact qualifiers & citations.
    - Typical NPP / AETI value questions with the honest 'no verified transferable ranges in the
      checked sources' answer + optional Kc x RET comparison offer.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    tl = raw.lower()

    # 1. Honest answer for questions asking for typical/normal/expected NPP or AETI ranges for a crop
    # Never hijack pixel-level analytical queries like "Which pixel has the highest average actual evapotranspiration?"
    if re.search(r"\bpixels?\b", tl):
        return None

    asks_flux_range = bool(
        re.search(
            r"\b(?:typical|normal|expected|standard|usual|range(?:s)?\s+(?:of|for)|what\s+(?:are|is)\s+.*?(?:typical|normal|expected))\b",
            tl,
        )
        and re.search(r"\b(?:npp|aeti|evapotranspiration|net\s+primary)\b", tl)
    ) or bool(
        re.search(
            r"\b(?:npp|aeti|evapotranspiration)\b.*?\b(?:range|values?)\s+for\s+(?:this\s+crop|wheat|winter\s+wheat|maize|corn|a\s+crop|crop)\b",
            tl,
        )
    )
    if asks_flux_range:
        ref = load_crop_reference()
        return {
            "reply_mode": "direct_reply",
            "evidence_type": "FAO reference",
            "title": "No Verified Transferable Per-Crop NPP or AETI Ranges",
            "assistant_message": (
                "[FAO reference] There are **no verified transferable ranges in the checked sources** "
                "(FAO Irrigation and Drainage Paper 56, Tables 11–12; FAO Irrigation Training Manual 3, Tables 6–7) "
                "for observed per-crop **NPP** or observed **AETI**.\n\n"
                "[FAO reference] Those FAO sources publish indicative **growing season lengths** and "
                "**crop coefficients (`Kc`)** for computing a **reference crop water requirement estimate (`Kc × RET`)** — "
                "not fixed observed NPP or AETI ranges, because observed values depend strongly on climate, soil, "
                "variety, irrigation management, and season.\n\n"
                "[Derived signal] If you would like context for your field, you can run the optional "
                "**reference requirement estimate (`Kc × RET`), distinct from observed actual evapotranspiration "
                "plus interception (`AETI`)**, shown side by side without merging the two."
            ),
            "no_verified_ranges": True,
            "sources": [
                {
                    "title": "FAO Irrigation and Drainage Paper 56, Tables 11–12 (Allen et al. 1998)",
                    "url": "https://www.fao.org/4/x0490e/x0490e0b.htm",
                },
                {
                    "title": "FAO Irrigation Training Manual 3, Tables 6–7",
                    "url": "https://www.fao.org/4/S2022E/s2022e07.htm",
                },
            ],
            "reference_version": ref.get("data_version"),
            "suggested_actions": [
                {
                    "label": "Run Crop Phenology + Optional Kc × RET Comparison",
                    "prompt": "compare observed AETI with reference Kc x RET requirement estimate",
                    "suggestion_id": "crop_phenology_kc_ret",
                },
                {
                    "label": "Check What This Field May Be Planted With",
                    "prompt": "What is this field planted with?",
                    "suggestion_id": "crop_phenology_suggest",
                },
            ],
        }

    # 2. Growing season length questions ("How many days is the winter wheat growing season?", "How long is the maize season?")
    asks_season_len = bool(
        re.search(
            r"\b(?:how\s+(?:many\s+days|long)|growing\s+season|season\s+length|duration|total\s+days|days\s+is)\b",
            tl,
        )
    )
    if asks_season_len:
        crop = _find_crop_entry(tl)
        if crop is not None:
            rows = crop.get("season_length") or []
            rng = crop.get("indicative_total_days_range") or {}
            bullets = []
            for r in rows:
                st = r.get("stages_days") or {}
                stage_txt = (
                    f" ({st['initial']} + {st['development']} + {st['mid_season']} + {st['late_season']} = {r['total_days']} days)"
                    if all(k in st for k in ("initial", "development", "mid_season", "late_season"))
                    else f" ({r['total_days']} days)"
                )
                bullets.append(f"• **{r['region']}, {r['planting_period']}:** **{r['total_days']} days**{stage_txt}")
            msg = (
                f"[FAO reference] **{crop['canonical_name']}** indicative total growing season length is "
                f"**{rng.get('min')}–{rng.get('max')} days** depending on region, climate, and planting date "
                f"(local data wins when available):\n"
                + "\n".join(bullets)
                + "\n\n[FAO reference] Sources: **FAO Irrigation and Drainage Paper 56, Table 11** "
                "(Allen et al. 1998) and **FAO Irrigation Training Manual 3, Tables 6–7**."
            )
            return {
                "reply_mode": "direct_reply",
                "evidence_type": "FAO reference",
                "title": f"{crop['canonical_name']} Growing Season Length (FAO Reference)",
                "assistant_message": msg,
                "crop_id": crop["id"],
                "sources": crop.get("sources") or [],
                "suggested_actions": [
                    {
                        "label": "Check This Field's Derived Season & Crop Suggestion",
                        "prompt": "What is this field planted with?",
                        "suggestion_id": "crop_phenology_suggest",
                    }
                ],
            }

    return None
