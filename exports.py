"""Export & map-overlay builders for FAO WaPOR v3 analysis jobs.

Provides:
  1. Vector export: RFC 7946 GeoJSON (`export_job_geojson`) and zipped ESRI Shapefile
     (`export_job_shapefile_zip` containing `.shp`, `.shx`, `.dbf`, `.prj`, `.cpg`).
  2. Raster export: georeferenced GeoTIFF (`export_job_geotiff`) from cached raw WaPOR v3
     rasters or derived pixel-by-pixel grids computed strictly from raw WaPOR v3 rasters.
  3. Excel export: styled multi-sheet `.xlsx` workbook (`export_job_xlsx`) with one sheet
     per indicator plus a dedicated `Metadata` sheet (dataset, dates, source_variables,
     formula, is_derived, FAO CC-BY-NC-SA-3.0-IGO attribution).
  4. Map overlay builder (`build_job_map_layer`): EPSG:4326 transparent PNG raster overlay,
     exact Leaflet bounds, perceptually uniform color-bar legend with units, and GeoJSON
     vector layers (study area + persistent weak zones).
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import io
import json
import logging
from pathlib import Path
import re
import tempfile
from typing import Any
import zipfile

import geopandas as gpd
import matplotlib
import numpy as np
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from PIL import Image
import rasterio
from rasterio.features import geometry_mask
from rasterio.io import MemoryFile
from rasterio.merge import merge as rasterio_merge
from rasterio.warp import Resampling, calculate_default_transform, reproject
from shapely.errors import ShapelyError
from shapely.geometry import MultiPolygon, Polygon, box, mapping, shape

from wapor_client import WaPORClient, parse_variable_code
from wapor_core import load_cached_raster_stack

logger = logging.getLogger("wapor_mcp.exports")

FAO_ATTRIBUTION = (
    "Source: FAO Water Productivity Open-access portal (WaPOR v3), "
    "https://data.apps.fao.org/wapor/ (CC BY-NC-SA 3.0 IGO)"
)


def _nanmean_axis0(arr: np.ndarray) -> np.ndarray:
    """Compute per-pixel nanmean along axis=0 without RuntimeWarning on all-NaN columns."""
    arr_f = np.asarray(arr, dtype=np.float64)
    valid = np.isfinite(arr_f)
    counts = np.sum(valid, axis=0)
    sums = np.sum(np.where(valid, arr_f, 0.0), axis=0)
    out = np.full(counts.shape, np.nan, dtype=np.float32)
    mask = counts > 0
    out[mask] = (sums[mask] / counts[mask]).astype(np.float32)
    return out


def _append_safe_xlsx_row(ws: Any, row_values: list[Any]) -> None:
    """Append a row to an openpyxl worksheet while forcing string data_type on formula-like strings."""
    row_idx = ws.max_row + 1 if not (ws.max_row == 1 and ws.max_column == 1 and ws.cell(1, 1).value is None) else 1
    for col_idx, val in enumerate(row_values, start=1):
        cell = ws.cell(row=row_idx, column=col_idx)
        cell.value = val
        if isinstance(val, str) and val.lstrip().startswith(("=", "+", "-", "@")):
            cell.data_type = "s"


def _safe_sheet_name(name: str, existing: set[str]) -> str:
    cleaned = re.sub(r"[\[\]:*?/\\]", "_", (name or "Sheet").strip())[:31] or "Sheet"
    candidate = cleaned
    idx = 2
    while candidate in existing:
        suffix = f"_{idx}"
        candidate = f"{cleaned[: 31 - len(suffix)]}{suffix}"
        idx += 1
    existing.add(candidate)
    return candidate


def _style_header_row(ws: Any) -> None:
    header_fill = PatternFill(start_color="0F4C5C", end_color="0F4C5C", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=10)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="left", vertical="center")
    ws.freeze_panes = "A2"
    for col_idx, col_cells in enumerate(ws.columns, start=1):
        max_len = 10
        for c in col_cells:
            val_str = "" if c.value is None else str(c.value)
            max_len = max(max_len, min(48, len(val_str) + 3))
        ws.column_dimensions[get_column_letter(col_idx)].width = max_len


def _extract_summary_props(job_record: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    meta = job_record.get("metadata") if isinstance(job_record.get("metadata"), dict) else {}
    src_vars = meta.get("source_variables") or result.get("source_variables") or []
    props: dict[str, Any] = {
        "layer_type": "study_area",
        "job_id": job_record.get("job_id"),
        "job_type": job_record.get("job_type"),
        "dataset": meta.get("dataset") or result.get("variable") or result.get("indicator_name") or result.get("name"),
        "period_start": meta.get("period_start") or result.get("period_start"),
        "period_end": meta.get("period_end") or result.get("period_end"),
        "source_variables": ", ".join(str(v) for v in src_vars),
        "formula": meta.get("formula") or result.get("formula") or "",
        "formula_as_typed": result.get("formula_as_typed") or "",
        "is_derived": bool(meta.get("is_derived", result.get("is_derived", False))),
        "unit": meta.get("unit") or result.get("unit") or "",
    }
    reg = result.get("region") or result.get("study_area") or {}
    if isinstance(reg, dict):
        if reg.get("area_ha") is not None:
            props["area_ha"] = float(reg["area_ha"])
        if reg.get("area_km2") is not None:
            props["area_km2"] = float(reg["area_km2"])
        if reg.get("l3_region_used"):
            props["l3_region"] = str(reg["l3_region_used"])

    # Attach top-level numeric summary metrics depending on job type
    if isinstance(result.get("summary"), dict):
        s = result["summary"]
        for k in ("mean", "time_weighted_mean", "min", "max", "std", "spatial_min", "spatial_mean", "spatial_max"):
            if s.get(k) is not None:
                props[f"val_{k}"] = float(s[k])
        if s.get("valid_pixel_count") is not None:
            props["valid_pixels"] = int(s["valid_pixel_count"])
        if s.get("nodata_pixel_count") is not None:
            props["nodata_pixels"] = int(s["nodata_pixel_count"])
        if s.get("field_mean_cumulative_total") is not None:
            props["cum_total"] = float(s["field_mean_cumulative_total"])
            props["cum_unit"] = str(s.get("cumulative_unit") or "")
        if s.get("sum_kind"):
            props["sum_kind"] = str(s["sum_kind"])
    if isinstance(result.get("period_cumulative_total"), dict):
        ct = result["period_cumulative_total"]
        if ct.get("value") is not None:
            props["cum_total"] = float(ct["value"])
            props["cum_unit"] = str(ct.get("unit") or "")
    if isinstance(result.get("data"), list) and result["data"]:
        vals = [float(r["value"]) for r in result["data"] if r.get("value") is not None]
        if vals:
            props["val_mean"] = round(float(np.mean(vals)), 4)
            props["val_min"] = round(float(np.min(vals)), 4)
            props["val_max"] = round(float(np.max(vals)), 4)
    if isinstance(result.get("season_totals"), dict):
        st = result["season_totals"]
        if st.get("aeti_total_mm") is not None:
            props["aeti_mm"] = float(st["aeti_total_mm"])
        if st.get("t_total_mm") is not None:
            props["t_mm"] = float(st["t_total_mm"])
        if st.get("seasonal_t_over_aeti_pct") is not None:
            props["t_share_pct"] = float(st["seasonal_t_over_aeti_pct"])
    if isinstance(result.get("indicators"), dict) and result["indicators"]:
        first_ind = next(iter(result["indicators"].values()))
        if isinstance(first_ind, dict):
            unif = first_ind.get("uniformity") or []
            cus = [float(u["cu_pct"]) for u in unif if u.get("cu_pct") is not None]
            dus = [float(u["du_lq_pct"]) for u in unif if u.get("du_lq_pct") is not None]
            if cus:
                props["cu_pct"] = round(float(np.mean(cus)), 2)
            if dus:
                props["du_lq_pct"] = round(float(np.mean(dus)), 2)
            props["weak_zones"] = int(first_ind.get("persistent_zone_count") or 0)
    if isinstance(result.get("recommendation"), dict):
        rec = result["recommendation"]
        props["rec_ver"] = str(rec.get("recommended_version") or "")
        props["rec_lvl"] = str(rec.get("recommended_level") or "")

    return props


def _resolve_geometry_fallback(
    geometry_wgs84: Polygon | MultiPolygon | None,
    result: dict[str, Any],
    params: dict[str, Any],
) -> Polygon | MultiPolygon | None:
    if geometry_wgs84 is not None and not geometry_wgs84.is_empty:
        return geometry_wgs84
    if isinstance(result.get("geometry"), dict):
        try:
            g = shape(result["geometry"])
            if isinstance(g, (Polygon, MultiPolygon)) and not g.is_empty:
                return g
        except (ValueError, TypeError, KeyError, ShapelyError):
            pass
    reg = result.get("region") or result.get("study_area") or {}
    if isinstance(reg, dict) and isinstance(reg.get("bbox_wgs84"), list) and len(reg["bbox_wgs84"]) == 4:
        return box(*[float(x) for x in reg["bbox_wgs84"]])
    p_reg = params.get("region")
    if isinstance(p_reg, list) and len(p_reg) == 4:
        return box(*[float(x) for x in p_reg])
    if isinstance(p_reg, dict):
        try:
            g = shape(p_reg.get("geometry") if p_reg.get("type") == "Feature" else p_reg)
            if isinstance(g, (Polygon, MultiPolygon)) and not g.is_empty:
                return g
        except (ValueError, TypeError, KeyError, ShapelyError):
            pass
    return None


def export_job_geojson(
    job_record: dict[str, Any],
    result: dict[str, Any],
    geometry_wgs84: Polygon | MultiPolygon | None = None,
) -> dict[str, Any]:
    """Build an RFC 7946 WGS84 GeoJSON FeatureCollection for a completed job."""
    params = job_record.get("params") if isinstance(job_record.get("params"), dict) else {}
    geom = _resolve_geometry_fallback(geometry_wgs84, result, params)
    if geom is None:
        raise ValueError("Cannot export vector geometry: no study-area polygon or bounding box is linked to this job.")

    features: list[dict[str, Any]] = [
        {
            "type": "Feature",
            "properties": _extract_summary_props(job_record, result),
            "geometry": mapping(geom),
        }
    ]

    # Add persistent weak zones (exact pixel-contoured polygon when present, falling back to bbox)
    indicators = result.get("indicators") if isinstance(result.get("indicators"), dict) else {}
    area_label = str(job_record.get("area_name") or "")
    for ind_name, ind_data in indicators.items():
        if not isinstance(ind_data, dict):
            continue
        for pz in ind_data.get("persistent_zones") or []:
            zone_geom = pz.get("geometry_wgs84")
            if not isinstance(zone_geom, dict) or not zone_geom.get("type"):
                bb = pz.get("bbox_wgs84")
                if isinstance(bb, list) and len(bb) == 4:
                    zone_geom = mapping(box(*[float(v) for v in bb]))
                else:
                    continue
            features.append(
                {
                    "type": "Feature",
                    "properties": {
                        "layer_type": "persistent_weak_zone",
                        "job_id": job_record.get("job_id"),
                        "area_name": area_label,
                        "indicator": str(ind_name),
                        "unit": str(pz.get("unit") or ind_data.get("unit") or ""),
                        "area_ha": float(pz.get("area_ha") or 0.0),
                        "pixel_count": int(pz.get("pixel_count") or 0),
                        "mean_value": float(pz["mean_value"]) if pz.get("mean_value") is not None else None,
                        "mean_z_score": float(pz["mean_z_score"]) if pz.get("mean_z_score") is not None else None,
                        "consecutive_dekads": int(pz.get("consecutive_dekad_count") or 0),
                        "start_date": str(pz.get("start_date") or ""),
                        "end_date": str(pz.get("end_date") or ""),
                        "is_derived": True,
                    },
                    "geometry": zone_geom,
                }
            )

    # Add inspected numbered pixel footprints when present (pixel_inspect jobs)
    if job_record.get("job_type") == "pixel_inspect" and isinstance(result.get("pixels"), list):
        for px in result["pixels"]:
            cb = px.get("cell_bounds_wgs84")
            if isinstance(cb, list) and len(cb) == 2:
                (s_lat, w_lon), (n_lat, e_lon) = cb
                px_geom = mapping(box(float(w_lon), float(s_lat), float(e_lon), float(n_lat)))
            elif px.get("lon") is not None and px.get("lat") is not None:
                px_geom = {"type": "Point", "coordinates": [float(px["lon"]), float(px["lat"])]}
            else:
                continue
            st = px.get("stats") or {}
            features.append(
                {
                    "type": "Feature",
                    "properties": {
                        "layer_type": "inspected_pixel",
                        "pixel_id": int(px["pixel_id"]),
                        "label": str(px.get("label") or f"Pixel #{px['pixel_id']}"),
                        "row": int(px.get("row", 0)),
                        "col": int(px.get("col", 0)),
                        "variable": str(result.get("variable") or ""),
                        "unit": str(result.get("unit") or ""),
                        "mean": st.get("mean"),
                        "min": st.get("min"),
                        "max": st.get("max"),
                        "cumulative_total": st.get("cumulative_total"),
                        "cumulative_unit": st.get("cumulative_unit"),
                        "valid_timesteps": st.get("valid_timesteps"),
                        "nodata_timesteps": st.get("nodata_timesteps"),
                        "is_derived": True,
                    },
                    "geometry": px_geom,
                }
            )

    return {
        "type": "FeatureCollection",
        "name": f"wapor_{job_record.get('job_id', 'result')}",
        "metadata": {
            "job_id": job_record.get("job_id"),
            "job_type": job_record.get("job_type"),
            **(job_record.get("metadata") or {}),
            "attribution": FAO_ATTRIBUTION,
        },
        "features": features,
    }


def export_job_shapefile_zip(
    job_record: dict[str, Any],
    result: dict[str, Any],
    geometry_wgs84: Polygon | MultiPolygon | None = None,
) -> bytes:
    """Export job features as a zipped ESRI Shapefile (`.shp`, `.shx`, `.dbf`, `.prj`, `.cpg`)."""
    fc = export_job_geojson(job_record, result, geometry_wgs84=geometry_wgs84)
    geoms = [shape(f["geometry"]) for f in fc["features"]]

    # Normalize property keys cleanly to <=10 ASCII chars for ESRI DBF compliance
    key_map = {
        "layer_type": "layer_type",
        "job_id": "job_id",
        "job_type": "job_type",
        "dataset": "dataset",
        "period_start": "start_date",
        "period_end": "end_date",
        "start_date": "start_date",
        "end_date": "end_date",
        "source_variables": "src_vars",
        "formula": "formula",
        "is_derived": "is_derived",
        "unit": "unit",
        "area_ha": "area_ha",
        "area_km2": "area_km2",
        "val_mean": "val_mean",
        "val_min": "val_min",
        "val_max": "val_max",
        "cum_total": "cum_total",
        "cu_pct": "cu_pct",
        "du_lq_pct": "du_lq_pct",
        "weak_zones": "weak_zones",
        "indicator": "indicator",
        "pixel_count": "px_count",
        "mean_value": "mean_val",
        "mean_z_score": "mean_z",
        "consecutive_dekads": "consec_dk",
    }
    rows: list[dict[str, Any]] = []
    for f in fc["features"]:
        row: dict[str, Any] = {}
        for k, v in (f.get("properties") or {}).items():
            short_k = key_map.get(k, re.sub(r"[^a-zA-Z0-9_]", "_", k)[:10])
            if isinstance(v, bool):
                row[short_k] = int(v)
            elif isinstance(v, (int, float)) or v is None:
                row[short_k] = v
            else:
                row[short_k] = str(v)[:250]
        rows.append(row)

    gdf = gpd.GeoDataFrame(rows, geometry=geoms, crs="EPSG:4326")
    job_id = str(job_record.get("job_id") or "wapor_result")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        shp_path = tmp_path / f"wapor_{job_id}.shp"
        gdf.to_file(shp_path, driver="ESRI Shapefile", encoding="utf-8")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for sidecar in sorted(tmp_path.glob(f"wapor_{job_id}.*")):
                zf.write(sidecar, arcname=sidecar.name)
            zf.writestr(
                "METADATA.json",
                json.dumps(fc["metadata"], indent=2, ensure_ascii=False),
            )
        return buf.getvalue()


def _compute_job_raster_grid(
    client: WaPORClient,
    job_record: dict[str, Any],
    result: dict[str, Any],
    geometry_wgs84: Polygon | MultiPolygon | None,
) -> dict[str, Any] | None:
    """Resolve raw cached raster or compute derived pixel grid from raw cached WaPOR stacks.

    Returns `{data_2d, data_3d, transform, crs, nodata, unit, layer_name, cmap, is_derived,
    source_variables, formula, tif_path, filename}` or `None` if the job has no raster.
    """
    params = job_record.get("params") if isinstance(job_record.get("params"), dict) else {}
    geom = _resolve_geometry_fallback(geometry_wgs84, result, params)
    if geom is None:
        return None

    job_type = str(job_record.get("job_type") or "")
    start = params.get("start") or (result.get("actual_period") or {}).get("start") or result.get("period_start")
    end = params.get("end") or (result.get("actual_period") or {}).get("end") or result.get("period_end")

    # 0. Real per-pixel custom formula GeoTIFF (`mode == "raster"`); NEVER fake raster for timeseries-only mode!
    if job_type == "custom_formula":
        if str(result.get("mode") or "").lower() != "raster":
            return None
        rpath_str = result.get("raster_path")
        if not rpath_str:
            return None
        rpath = Path(str(rpath_str))
        if not rpath.is_file():
            return None
        with rasterio.open(rpath) as src:
            cube = src.read().astype(np.float32)
            mean_2d = _nanmean_axis0(cube)
            crs_str = str(src.crs)
            tf_obj = src.transform
        return {
            "data_2d": mean_2d,
            "transform": tf_obj,
            "crs": crs_str,
            "unit": str(result.get("unit") or ""),
            "layer_name": f"Formula: {result.get('formula') or 'Custom'}",
            "cmap": "YlGnBu",
            "is_derived": True,
            "source_variables": list(result.get("source_variables") or []),
            "formula": str(result.get("formula") or ""),
            "tif_path": rpath,
            "preserve_multiband_tif": True,
            "filename": rpath.name,
        }

    # 0b. Derived per-pixel or per-pixel-per-period raster statistics (`job_type == "raster_stats"`)
    if job_type == "raster_stats":
        if str(result.get("mode") or "") == "per_period":
            return None
        rpath_str = result.get("raster_path")
        if not rpath_str:
            return None
        rpath = Path(str(rpath_str))
        if not rpath.is_file():
            return None
        band_req = params.get("_band_index") or result.get("_band_index")
        with rasterio.open(rpath) as src:
            b_idx = 1
            if band_req is not None:
                b_idx = max(1, min(src.count, int(band_req)))
            grid_2d = src.read(b_idx).astype(np.float32)
            crs_str = str(src.crs)
            tf_obj = src.transform
            b_desc = (src.descriptions[b_idx - 1] if src.descriptions and len(src.descriptions) >= b_idx else None)
        stat_lbl = str(result.get("stat") or "stat").replace("_", " ").title()
        var_lbl = str(result.get("variable") or "WaPOR")
        layer_nm = str(b_desc) if b_desc else f"{var_lbl} {stat_lbl} (Per Pixel)"
        return {
            "data_2d": grid_2d,
            "transform": tf_obj,
            "crs": crs_str,
            "unit": str(result.get("unit") or ""),
            "layer_name": layer_nm,
            "cmap": "YlOrRd" if str(result.get("stat")) == "max" else "YlGnBu",
            "is_derived": True,
            "source_variables": list(result.get("source_variables") or [var_lbl]),
            "formula": str(result.get("formula") or ""),
            "tif_path": rpath,
            "preserve_multiband_tif": True,
            "filename": rpath.name,
        }

    # 1. Derived two-variable indicator raster computed directly from raw cached stacks
    if job_type == "derived" and result.get("input_a_variable") and result.get("input_b_variable"):
        var_a = str(result["input_a_variable"])
        var_b = str(result["input_b_variable"])
        ind_id = str(result.get("indicator_id") or params.get("indicator_id") or "DERIVED").upper()
        try:
            stk_a = load_cached_raster_stack(var_a, cache_dir=client.cache_dir, geometry=geom, start=start, end=end)
            stk_b = load_cached_raster_stack(var_b, cache_dir=client.cache_dir, geometry=geom, start=start, end=end)
        except FileNotFoundError:
            return None

        a_mean = _nanmean_axis0(stk_a.data)
        b_mean_native = _nanmean_axis0(stk_b.data)

        # Align B to A's grid if CRS/shape/transform differ (e.g. L1-RET-D onto L3-AETI-D)
        if b_mean_native.shape != a_mean.shape or stk_b.crs != stk_a.crs or stk_b.transform != stk_a.transform:
            b_aligned = np.full(a_mean.shape, np.nan, dtype=np.float32)
            reproject(
                source=b_mean_native,
                destination=b_aligned,
                src_transform=stk_b.transform,
                src_crs=stk_b.crs,
                dst_transform=stk_a.transform,
                dst_crs=stk_a.crs,
                src_nodata=np.nan,
                dst_nodata=np.nan,
                resampling=Resampling.bilinear,
            )
        else:
            b_aligned = b_mean_native

        with np.errstate(divide="ignore", invalid="ignore"):
            if ind_id in ("T_OVER_AETI", "E_OVER_AETI"):
                grid = np.where(b_aligned >= 0.2, np.clip(a_mean / b_aligned, 0.0, 1.0), np.nan)
                cmap = "RdYlGn" if ind_id == "T_OVER_AETI" else "YlOrRd"
            elif ind_id == "AETI_OVER_RET":
                grid = np.where(b_aligned > 0.05, a_mean / b_aligned, np.nan)
                cmap = "YlGnBu"
            elif ind_id == "WATER_DEFICIT_INDEX":
                grid = np.where(b_aligned > 0.05, np.clip(1.0 - (a_mean / b_aligned), 0.0, 1.0), np.nan)
                cmap = "RdYlGn_r"
            elif ind_id in ("BIOMASS_WP", "NET_BIOMASS_WP"):
                grid = np.where(b_aligned > 0.1, (0.2222 * a_mean) / b_aligned, np.nan)
                cmap = "YlGn"
            elif ind_id == "WATER_BALANCE_AETI_MINUS_PCP":
                grid = a_mean - b_aligned
                cmap = "RdYlBu_r"
            else:
                grid = a_mean
                cmap = "YlGnBu"

        return {
            "data_2d": grid.astype(np.float32),
            "transform": stk_a.transform,
            "crs": stk_a.crs,
            "unit": str(result.get("unit") or ""),
            "layer_name": str(result.get("indicator_name") or result.get("name") or ind_id),
            "cmap": cmap,
            "is_derived": True,
            "source_variables": [var_a, var_b],
            "formula": str(result.get("formula") or ""),
            "tif_path": None,
            "filename": f"{ind_id}_{job_record.get('job_id', 'derived')}.tif",
        }

    # 2. Single-variable raw stack (timeseries, area_summary, weakpoints, growth_stages, magic_select)
    var_code = (
        result.get("variable")
        or result.get("aeti_variable")
        or (result.get("source_variables")[0] if isinstance(result.get("source_variables"), list) and result["source_variables"] else None)
        or params.get("variable")
    )
    if not var_code:
        return None
    try:
        stk = load_cached_raster_stack(str(var_code), cache_dir=client.cache_dir, geometry=geom, start=start, end=end)
    except FileNotFoundError:
        return None

    mean_2d = _nanmean_axis0(stk.data)
    stem = parse_variable_code(stk.variable)["variable_stem"]
    cmap = "YlGn" if stem in ("NPP", "TBP", "GBWP", "NBWP") else ("RdYlGn" if job_type == "weakpoints" else "YlGnBu")
    is_derived = job_type in ("weakpoints", "growth_stages")
    layer_name = (
        f"{stk.variable} Mean ({job_type.replace('_', ' ').title()})"
        if is_derived
        else f"{stk.variable} Mean"
    )
    return {
        "data_2d": mean_2d,
        "transform": stk.transform,
        "crs": stk.crs,
        "unit": stk.unit,
        "layer_name": layer_name,
        "cmap": cmap,
        "is_derived": is_derived,
        "source_variables": result.get("source_variables") or [stk.variable],
        "formula": str(result.get("formula") or f"raw {stk.variable} (pixel * scale_factor + offset)"),
        "tif_path": stk.tif_path,
        "filename": stk.tif_path.name if stk.tif_path is not None else f"{stk.variable}.tif",
    }


def export_job_geotiff(
    client: WaPORClient,
    job_record: dict[str, Any],
    result: dict[str, Any],
    geometry_wgs84: Polygon | MultiPolygon | None = None,
) -> tuple[bytes, str]:
    """Return georeferenced GeoTIFF bytes and filename for a completed raster-backed job."""
    raster_info = _compute_job_raster_grid(client, job_record, result, geometry_wgs84)
    if raster_info is None:
        if str(job_record.get("job_type") or "") == "custom_formula" and str(result.get("mode") or "") != "raster":
            raise ValueError(
                "This custom formula ran in 'timeseries' (area-mean) mode. "
                "Re-run with mode='raster' to generate a real per-pixel GeoTIFF."
            )
        raise ValueError(
            "This job does not have an associated spatial raster (GeoTIFF). "
            "Run a raster-based calculation such as evapotranspiration, water productivity, or uniformity."
        )

    tif_path: Path | None = raster_info.get("tif_path")
    if tif_path is not None and tif_path.is_file() and (not raster_info["is_derived"] or raster_info.get("preserve_multiband_tif")):
        return tif_path.read_bytes(), raster_info["filename"]

    arr = raster_info["data_2d"].astype(np.float32)
    with MemoryFile() as memfile:
        with memfile.open(
            driver="GTiff",
            height=arr.shape[0],
            width=arr.shape[1],
            count=1,
            dtype="float32",
            crs=raster_info["crs"],
            transform=raster_info["transform"],
            nodata=float("nan"),
            compress="deflate",
        ) as dst:
            dst.write(arr, 1)
            dst.update_tags(
                SOURCE_VARIABLES=",".join(str(v) for v in raster_info["source_variables"]),
                FORMULA=str(raster_info["formula"]),
                IS_DERIVED=str(bool(raster_info["is_derived"])).lower(),
                UNIT=str(raster_info["unit"]),
                ATTRIBUTION=FAO_ATTRIBUTION,
            )
        return memfile.read(), raster_info["filename"]


def export_job_xlsx(job_record: dict[str, Any], result: dict[str, Any]) -> bytes:
    """Build a multi-sheet Excel (`.xlsx`) workbook: one sheet per indicator + a `Metadata` sheet."""
    wb = Workbook()
    # Remove default blank sheet; we add named indicator sheets cleanly
    wb.remove(wb.active)
    used_names: set[str] = set()

    job_type = str(job_record.get("job_type") or "")
    meta = job_record.get("metadata") if isinstance(job_record.get("metadata"), dict) else {}

    def _add_table_sheet(title: str, headers: list[str], rows: list[list[Any]]) -> None:
        ws = wb.create_sheet(title=_safe_sheet_name(title, used_names))
        _append_safe_xlsx_row(ws, headers)
        for r in rows:
            _append_safe_xlsx_row(ws, r)
        _style_header_row(ws)

    # 1. One sheet per indicator depending on job_type
    if job_type == "timeseries" and isinstance(result.get("data"), list):
        var_code = str(result.get("variable") or "Timeseries")
        unit = str(result.get("unit") or "")
        rows = [
            [
                r.get("start_date"),
                r.get("end_date"),
                r.get("number_of_days"),
                r.get("value"),
                r.get("valid_pixel_count"),
            ]
            for r in result["data"]
        ]
        _add_table_sheet(
            var_code,
            ["start_date", "end_date", "number_of_days", f"value ({unit})" if unit else "value", "valid_pixel_count"],
            rows,
        )

    elif job_type == "area_summary":
        var_code = str(result.get("variable") or "Area_Summary")
        unit = str(result.get("unit") or "")
        s = result.get("summary") or {}
        ct = result.get("period_cumulative_total") or {}
        rows = [
            ["mean", s.get("mean"), unit],
            ["time_weighted_mean", s.get("time_weighted_mean"), unit],
            ["min", s.get("min"), unit],
            ["max", s.get("max"), unit],
            ["std", s.get("std"), unit],
            ["valid_pixel_count", s.get("valid_pixel_count"), "pixels"],
            ["period_cumulative_total", ct.get("value"), ct.get("unit")],
        ]
        _add_table_sheet(var_code, ["metric", "value", "unit"], rows)

    elif job_type == "derived" and isinstance(result.get("timeseries"), list):
        ind_id = str(result.get("indicator_id") or "Derived_Indicator")
        var_a = str(result.get("input_a_variable") or "input_a")
        var_b = str(result.get("input_b_variable") or "input_b")
        unit = str(result.get("unit") or "")
        rows = [
            [
                r.get("start_date"),
                r.get("end_date"),
                r.get("number_of_days"),
                r.get("input_a_value", r.get("numerator")),
                r.get("input_b_value", r.get("denominator")),
                r.get("derived_value", r.get("value")),
            ]
            for r in result["timeseries"]
        ]
        _add_table_sheet(
            ind_id,
            ["start_date", "end_date", "number_of_days", var_a, var_b, f"{ind_id} ({unit})" if unit else ind_id],
            rows,
        )

    elif job_type == "custom_formula" and isinstance(result.get("timeseries"), list):
        src_vars = list(result.get("source_variables") or [])
        input_units = result.get("input_units") or {}
        unit = str(result.get("unit") or "")
        headers = ["start_date", "end_date", "number_of_days"]
        for sv in src_vars:
            su = input_units.get(sv, "")
            headers.append(f"{sv} ({su})" if su else sv)
        headers.append(f"result ({unit})" if unit else "result")
        rows = []
        for r in result["timeseries"]:
            inps = r.get("inputs") or {}
            row_vals = [r.get("start_date"), r.get("end_date"), r.get("number_of_days")]
            for sv in src_vars:
                row_vals.append(inps.get(sv))
            row_vals.append(r.get("value"))
            rows.append(row_vals)
        _add_table_sheet("Custom_Formula", headers, rows)

    elif job_type == "weakpoints" and isinstance(result.get("indicators"), dict):
        all_pzones: list[list[Any]] = []
        for ind_name, ind_data in result["indicators"].items():
            if not isinstance(ind_data, dict):
                continue
            unit = str(ind_data.get("unit") or "")
            unif_list = ind_data.get("uniformity") or []
            dekad_by_date = {d.get("start_date"): d for d in (ind_data.get("dekads") or [])}
            rows = []
            for u in unif_list:
                sd = u.get("start_date")
                dk = dekad_by_date.get(sd, {})
                rows.append(
                    [
                        sd,
                        u.get("end_date"),
                        u.get("number_of_days"),
                        u.get("mean"),
                        u.get("std"),
                        u.get("cu_pct"),
                        u.get("du_lq_pct"),
                        u.get("cv"),
                        u.get("valid_pixel_count"),
                        dk.get("weak_pixel_count"),
                        dk.get("zone_count"),
                    ]
                )
            _add_table_sheet(
                str(ind_name),
                [
                    "start_date",
                    "end_date",
                    "number_of_days",
                    f"mean ({unit})" if unit else "mean",
                    "std",
                    "cu_pct (%)",
                    "du_lq_pct (%)",
                    "cv",
                    "valid_pixel_count",
                    "weak_pixel_count",
                    "weak_zone_count",
                ],
                rows,
            )
            for pz in ind_data.get("persistent_zones") or []:
                all_pzones.append(
                    [
                        ind_name,
                        pz.get("start_date"),
                        pz.get("end_date"),
                        pz.get("consecutive_dekad_count"),
                        pz.get("pixel_count"),
                        pz.get("area_ha"),
                        pz.get("mean_value"),
                        pz.get("mean_z_score"),
                        pz.get("centroid_lon"),
                        pz.get("centroid_lat"),
                    ]
                )
        _add_table_sheet(
            "Persistent_Weak_Zones",
            [
                "indicator",
                "start_date",
                "end_date",
                "consecutive_dekads",
                "pixel_count",
                "area_ha",
                "mean_value",
                "mean_z_score",
                "centroid_lon",
                "centroid_lat",
            ],
            all_pzones,
        )

    elif job_type == "growth_stages" and isinstance(result.get("phases"), list):
        phase_rows = [
            [
                p.get("phase_label"),
                p.get("start_date"),
                p.get("end_date"),
                p.get("timestep_count"),
                p.get("total_days"),
                p.get("aeti_mean_rate_mm_day"),
                p.get("aeti_total_mm"),
                p.get("t_mean_rate_mm_day"),
                p.get("t_total_mm"),
                p.get("e_plus_i_total_mm"),
                p.get("t_over_aeti_pct"),
            ]
            for p in result["phases"]
        ]
        _add_table_sheet(
            "Growth_Stages",
            [
                "phase",
                "start_date",
                "end_date",
                "timesteps",
                "days",
                "aeti_mean (mm/day)",
                "aeti_total (mm)",
                "t_mean (mm/day)",
                "t_total (mm)",
                "e_plus_i_total (mm)",
                "t_over_aeti (%)",
            ],
            phase_rows,
        )
        if isinstance(result.get("timesteps"), list) and result["timesteps"]:
            ts_rows = [
                [
                    t.get("start_date"),
                    t.get("end_date"),
                    t.get("number_of_days"),
                    t.get("phase_id"),
                    t.get("aeti_rate_mm_day"),
                    t.get("aeti_total_mm"),
                    t.get("t_rate_mm_day"),
                    t.get("t_total_mm"),
                ]
                for t in result["timesteps"]
            ]
            _add_table_sheet(
                "Seasonal_Dekads",
                [
                    "start_date",
                    "end_date",
                    "days",
                    "phase",
                    "aeti_rate (mm/day)",
                    "aeti_total (mm)",
                    "t_rate (mm/day)",
                    "t_total (mm)",
                ],
                ts_rows,
            )

    elif job_type == "raster_stats":
        var_code = str(result.get("variable") or "WaPOR")
        raw_u = str(result.get("raw_unit") or result.get("unit") or "")
        cum_u = str(result.get("cumulative_unit") or raw_u)
        s = result.get("summary") or {}
        sum_rows = [
            ["variable", var_code, ""],
            ["stat", result.get("stat"), ""],
            ["stat_label", result.get("stat_label") or s.get("stat_label") or "", ""],
            ["mode", result.get("mode"), ""],
            ["date_range_start", s.get("date_range_start") or (result.get("actual_period") or {}).get("start") or "", ""],
            ["date_range_end", s.get("date_range_end") or (result.get("actual_period") or {}).get("end") or "", ""],
            ["sum_kind", result.get("sum_kind") or "", ""],
            ["computed_label", result.get("computed_label") or s.get("computed_label") or "", ""],
            ["valid_pixel_count", s.get("valid_pixel_count"), "pixels"],
            ["nodata_pixel_count", s.get("nodata_pixel_count"), "pixels"],
            ["total_study_area_pixels", s.get("total_study_area_pixels"), "pixels"],
            ["timesteps_count", s.get("timesteps_count") or s.get("dekad_count"), "timesteps"],
            ["dekad_count", s.get("dekad_count"), "dekads"],
            ["total_days", s.get("total_days"), "days"],
            ["spatial_min", s.get("spatial_min"), result.get("unit")],
            ["spatial_mean", s.get("spatial_mean"), result.get("unit")],
            ["spatial_max", s.get("spatial_max"), result.get("unit")],
            ["field_mean_cumulative_total", s.get("field_mean_cumulative_total"), cum_u],
            ["field_mean_raw_value_sum", s.get("field_mean_raw_value_sum"), raw_u],
        ]
        _add_table_sheet("Stats_Summary", ["metric", "value", "unit"], sum_rows)

        pseries = result.get("period_series") or []
        if isinstance(pseries, list) and pseries:
            p_rows = [
                [
                    r.get("start_date"),
                    r.get("end_date"),
                    r.get("number_of_days"),
                    r.get("valid_pixel_count"),
                    r.get("nodata_pixel_count"),
                    r.get("min"),
                    r.get("mean"),
                    r.get("max"),
                    r.get("sum"),
                    r.get("cumulative_total"),
                ]
                for r in pseries
            ]
            _add_table_sheet(
                "Period_Stats",
                [
                    "start_date",
                    "end_date",
                    "days",
                    "valid_pixels",
                    "nodata_pixels",
                    f"min ({raw_u})",
                    f"mean ({raw_u})",
                    f"max ({raw_u})",
                    f"raw_sum ({raw_u})",
                    f"cumulative_total ({cum_u})",
                ],
                p_rows,
            )

        buckets = result.get("period_buckets") or []
        if isinstance(buckets, list) and buckets:
            b_rows = [
                [
                    b.get("band_index"),
                    b.get("bucket_key"),
                    b.get("label"),
                    b.get("dekad_count"),
                    b.get("total_days"),
                    b.get("valid_pixel_count"),
                    b.get("nodata_pixel_count"),
                    b.get("spatial_min"),
                    b.get("spatial_mean"),
                    b.get("spatial_max"),
                ]
                for b in buckets
            ]
            _add_table_sheet(
                "Per_Pixel_Buckets",
                [
                    "band",
                    "bucket_key",
                    "label",
                    "dekads",
                    "days",
                    "valid_pixels",
                    "nodata_pixels",
                    f"min ({result.get('unit')})",
                    f"mean ({result.get('unit')})",
                    f"max ({result.get('unit')})",
                ],
                b_rows,
            )

    elif job_type == "pixel_inspect" and isinstance(result.get("pixels"), list):
        raw_u = str(result.get("raw_unit") or result.get("unit") or "")
        cum_u = str(result.get("cumulative_unit") or raw_u)
        px_sum_rows = []
        for px in result["pixels"]:
            st = px.get("stats") or {}
            px_sum_rows.append(
                [
                    px.get("pixel_id"),
                    px.get("row"),
                    px.get("col"),
                    px.get("lat"),
                    px.get("lon"),
                    st.get("valid_timesteps"),
                    st.get("nodata_timesteps"),
                    st.get("min"),
                    st.get("mean"),
                    st.get("max"),
                    st.get("sum_raw_values"),
                    st.get("cumulative_total"),
                    st.get("first_to_last_change"),
                ]
            )
            ts_rows = [
                [
                    t.get("start_date"),
                    t.get("end_date"),
                    t.get("number_of_days"),
                    t.get("value"),
                    t.get("dekad_total"),
                    t.get("delta_prev"),
                    t.get("pct_change_prev"),
                    t.get("is_nodata"),
                ]
                for t in (px.get("timeseries") or [])
            ]
            _add_table_sheet(
                f"Pixel_{px.get('pixel_id')}",
                [
                    "start_date",
                    "end_date",
                    "days",
                    f"value ({raw_u})",
                    f"step_total ({cum_u})",
                    "delta_prev",
                    "pct_change_prev (%)",
                    "is_nodata",
                ],
                ts_rows,
            )
        _add_table_sheet(
            "Pixel_Summary",
            [
                "pixel_id",
                "row",
                "col",
                "lat",
                "lon",
                "valid_timesteps",
                "nodata_timesteps",
                f"min ({raw_u})",
                f"mean ({raw_u})",
                f"max ({raw_u})",
                f"raw_sum ({raw_u})",
                f"cumulative_total ({cum_u})",
                "first_to_last_change",
            ],
            px_sum_rows,
        )

    elif job_type == "chart_all_pixels" and isinstance(result.get("aggregate_envelope"), list):
        raw_u = str(result.get("raw_unit") or result.get("unit") or "")
        env_rows = [
            [
                r.get("start_date"),
                r.get("end_date"),
                r.get("number_of_days"),
                r.get("valid_pixel_count"),
                r.get("nodata_pixel_count"),
                r.get("min"),
                r.get("p10"),
                r.get("p25"),
                r.get("mean"),
                r.get("p50"),
                r.get("p75"),
                r.get("p90"),
                r.get("max"),
            ]
            for r in result["aggregate_envelope"]
        ]
        _add_table_sheet(
            "All_Pixels_Envelope",
            [
                "start_date",
                "end_date",
                "days",
                "valid_pixels",
                "nodata_pixels",
                f"min ({raw_u})",
                "p10",
                "p25",
                f"mean ({raw_u})",
                "median",
                "p75",
                "p90",
                f"max ({raw_u})",
            ],
            env_rows,
        )

    elif job_type == "recommend" and isinstance(result.get("direct_variables"), list):
        rec_rows = [
            [
                v.get("variable") or v.get("code"),
                v.get("long_name"),
                v.get("level"),
                v.get("frequency"),
                v.get("unit"),
            ]
            for v in result["direct_variables"]
        ]
        _add_table_sheet("Direct_Variables", ["code", "long_name", "level", "frequency", "unit"], rec_rows)

    else:
        flat_rows = [[str(k), json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v] for k, v in result.items()]
        _add_table_sheet("Results", ["field", "value"], flat_rows)

    # 2. Dedicated Metadata Sheet (always included)
    reg = result.get("region") or result.get("study_area") or {}
    src_vars = meta.get("source_variables") or result.get("source_variables") or []
    meta_rows = [
        ["job_id", job_record.get("job_id")],
        ["job_type", job_type],
        ["mcp_tool", job_record.get("mcp_tool_name") or ""],
        ["user_prompt", job_record.get("user_prompt") or ""],
        ["dataset", meta.get("dataset") or result.get("variable") or result.get("indicator_name") or result.get("name") or "FAO WaPOR v3"],
        ["period_start", meta.get("period_start") or result.get("period_start") or ""],
        ["period_end", meta.get("period_end") or result.get("period_end") or ""],
        ["source_variables", ", ".join(str(v) for v in src_vars)],
        ["formula", meta.get("formula") or result.get("formula") or ""],
        ["formula_as_typed", result.get("formula_as_typed") or meta.get("formula") or result.get("formula") or ""],
        ["input_units", json.dumps(result.get("input_units"), ensure_ascii=False) if isinstance(result.get("input_units"), dict) else ""],
        ["is_derived", str(bool(meta.get("is_derived", result.get("is_derived", False))))],
        ["unit", meta.get("unit") or result.get("unit") or ""],
        ["area_ha", reg.get("area_ha") if isinstance(reg, dict) else ""],
        ["area_km2", reg.get("area_km2") if isinstance(reg, dict) else ""],
        ["centroid_lon", reg.get("centroid_lon") if isinstance(reg, dict) else ""],
        ["centroid_lat", reg.get("centroid_lat") if isinstance(reg, dict) else ""],
        ["l3_region_used", reg.get("l3_region_used") if isinstance(reg, dict) else ""],
        ["data_policy", "Strictly raw FAO WaPOR v3 data only; derived metrics explicitly labeled is_derived=True with visible formulas."],
        ["fao_attribution", FAO_ATTRIBUTION],
        ["exported_at_utc", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")],
    ]
    _add_table_sheet("Metadata", ["property", "value"], meta_rows)

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def build_job_map_layer(
    client: WaPORClient,
    job_record: dict[str, Any],
    result: dict[str, Any],
    geometry_wgs84: Polygon | MultiPolygon | None = None,
) -> dict[str, Any]:
    """Render EPSG:4326 RGBA PNG raster overlay + legend + GeoJSON vector overlays for Leaflet."""
    params = job_record.get("params") if isinstance(job_record.get("params"), dict) else {}
    geom = _resolve_geometry_fallback(geometry_wgs84, result, params)
    vector_fc = (
        export_job_geojson(job_record, result, geometry_wgs84=geom)
        if geom is not None
        else {"type": "FeatureCollection", "features": []}
    )

    raster_overlay: dict[str, Any] | None = None
    raster_info = _compute_job_raster_grid(client, job_record, result, geom)
    if raster_info is not None:
        arr = raster_info["data_2d"].astype(np.float32)
        src_crs = raster_info["crs"]
        src_transform = raster_info["transform"]
        h, w = arr.shape

        # Mask pixels outside study polygon cleanly before warping to EPSG:4326
        if geom is not None:
            geom_in_src = gpd.GeoSeries([geom], crs="EPSG:4326").to_crs(src_crs).iloc[0]
            outside = geometry_mask([mapping(geom_in_src)], out_shape=(h, w), transform=src_transform, all_touched=True)
            arr = np.where(outside, np.nan, arr)

        dst_crs = "EPSG:4326"
        if str(src_crs).upper() == "EPSG:4326":
            arr_4326 = arr
            dst_transform = src_transform
            dst_h, dst_w = h, w
        else:
            bounds = rasterio.transform.array_bounds(h, w, src_transform)
            dst_transform, dst_w, dst_h = calculate_default_transform(src_crs, dst_crs, w, h, *bounds)
            # Cap overlay resolution cleanly so large areas stay crisp and lightweight
            max_dim = 512
            if max(dst_w, dst_h) > max_dim:
                scale = max_dim / float(max(dst_w, dst_h))
                dst_w = max(1, int(round(dst_w * scale)))
                dst_h = max(1, int(round(dst_h * scale)))
                w_bounds = rasterio.warp.transform_bounds(src_crs, dst_crs, *bounds)
                dst_transform = rasterio.transform.from_bounds(*w_bounds, dst_w, dst_h)

            arr_4326 = np.full((dst_h, dst_w), np.nan, dtype=np.float32)
            reproject(
                source=arr,
                destination=arr_4326,
                src_transform=src_transform,
                src_crs=src_crs,
                dst_transform=dst_transform,
                dst_crs=dst_crs,
                src_nodata=np.nan,
                dst_nodata=np.nan,
                resampling=Resampling.nearest,
            )

        valid = np.isfinite(arr_4326)
        if np.any(valid):
            vmin = float(np.nanpercentile(arr_4326[valid], 2))
            vmax = float(np.nanpercentile(arr_4326[valid], 98))
            if abs(vmax - vmin) < 1e-9:
                vmin = float(np.nanmin(arr_4326[valid]))
                vmax = vmin + 1.0
            norm = np.clip((arr_4326 - vmin) / (vmax - vmin), 0.0, 1.0)
            cmap_obj = matplotlib.colormaps.get_cmap(raster_info["cmap"])
            rgba = (cmap_obj(np.where(valid, norm, 0.0)) * 255).astype(np.uint8)
            rgba[~valid, 3] = 0  # Fully transparent outside polygon / nodata
            rgba[valid, 3] = 220

            # Upscale tiny grids with nearest-neighbor so crisp 20m pixels render cleanly on Leaflet
            img = Image.fromarray(rgba, mode="RGBA")
            if min(dst_w, dst_h) < 180:
                factor = min(8, max(2, int(256 // max(1, min(dst_w, dst_h)))))
                img = img.resize((dst_w * factor, dst_h * factor), resample=Image.Resampling.NEAREST)

            png_buf = io.BytesIO()
            img.save(png_buf, format="PNG")
            b64_png = base64.b64encode(png_buf.getvalue()).decode("ascii")

            south, west, north, east = (
                rasterio.transform.array_bounds(dst_h, dst_w, dst_transform)[1],
                rasterio.transform.array_bounds(dst_h, dst_w, dst_transform)[0],
                rasterio.transform.array_bounds(dst_h, dst_w, dst_transform)[3],
                rasterio.transform.array_bounds(dst_h, dst_w, dst_transform)[2],
            )
            stops = [matplotlib.colors.to_hex(cmap_obj(x)) for x in (0.0, 0.25, 0.5, 0.75, 1.0)]
            raster_overlay = {
                "image_url": f"data:image/png;base64,{b64_png}",
                "bounds": [[round(south, 6), round(west, 6)], [round(north, 6), round(east, 6)]],
                "layer_name": raster_info["layer_name"],
                "unit": raster_info["unit"],
                "min_value": round(vmin, 3),
                "mid_value": round((vmin + vmax) / 2.0, 3),
                "max_value": round(vmax, 3),
                "mean_value": round(float(np.nanmean(arr_4326[valid])), 3),
                "color_stops": stops,
                "is_derived": bool(raster_info["is_derived"]),
                "source_variables": list(raster_info["source_variables"]),
                "formula": raster_info["formula"],
            }

    return {
        "job_id": job_record.get("job_id"),
        "job_type": job_record.get("job_type"),
        "raster_overlay": raster_overlay,
        "vector_geojson": vector_fc,
        "metadata": job_record.get("metadata") or {},
    }


# ---------------------------------------------------------------------------
# Multi-Area Batch Comparison & Combined Exports (GeoJSON, GeoTIFF, Excel)
# ---------------------------------------------------------------------------


def _extract_area_series(job_type: str, result: dict[str, Any]) -> list[tuple[str, str, float | None]]:
    """Extract normalized `(start_date, end_date, value)` series rows for cross-area comparison."""
    out: list[tuple[str, str, float | None]] = []
    if job_type == "timeseries" and isinstance(result.get("data"), list):
        for r in result["data"]:
            out.append((str(r.get("start_date") or ""), str(r.get("end_date") or ""), r.get("value")))
    elif job_type == "derived" and isinstance(result.get("timeseries"), list):
        for r in result["timeseries"]:
            val = r.get("derived_value") if r.get("derived_value") is not None else r.get("value")
            out.append((str(r.get("start_date") or ""), str(r.get("end_date") or ""), val))
    elif job_type == "custom_formula" and isinstance(result.get("timeseries"), list):
        for r in result["timeseries"]:
            out.append((str(r.get("start_date") or ""), str(r.get("end_date") or ""), r.get("value")))
    elif job_type == "growth_stages" and isinstance(result.get("timesteps"), list):
        for r in result["timesteps"]:
            out.append((str(r.get("start_date") or ""), str(r.get("end_date") or ""), r.get("aeti_total_mm")))
    elif job_type == "weakpoints" and isinstance(result.get("indicators"), dict) and result["indicators"]:
        first_ind = next(iter(result["indicators"].values()))
        if isinstance(first_ind, dict):
            for u in first_ind.get("uniformity") or []:
                out.append((str(u.get("start_date") or ""), str(u.get("end_date") or ""), u.get("cu_pct")))
    return out


def build_batch_comparison_summary(
    batch_id: str,
    entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Aggregate per-area results in a batch into a combined comparison table and aligned multi-area time series."""
    comparison_rows: list[dict[str, Any]] = []
    date_order: list[tuple[str, str]] = []
    seen_dates: set[tuple[str, str]] = set()
    per_area_series: dict[str, dict[tuple[str, str], float | None]] = {}
    area_names: list[str] = []

    shared_meta: dict[str, Any] = {}
    for idx, entry in enumerate(entries, start=1):
        job = entry["job"]
        res = entry.get("result") or {}
        area_name = str(job.get("area_name") or f"Area {idx}")
        # Disambiguate duplicate names cleanly
        unique_name = area_name
        suffix = 2
        while unique_name in per_area_series:
            unique_name = f"{area_name} ({suffix})"
            suffix += 1
        area_names.append(unique_name)

        meta = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
        if not shared_meta and meta:
            shared_meta = dict(meta)

        props = _extract_summary_props(job, res) if res else {}
        row = {
            "area_name": unique_name,
            "area_id": job.get("area_id"),
            "job_id": job.get("job_id"),
            "status": job.get("status"),
            "error": job.get("error"),
            "area_ha": props.get("area_ha"),
            "area_km2": props.get("area_km2"),
            "val_mean": props.get("val_mean"),
            "val_min": props.get("val_min"),
            "val_max": props.get("val_max"),
            "cum_total": props.get("cum_total"),
            "cum_unit": props.get("cum_unit"),
            "cu_pct": props.get("cu_pct"),
            "du_lq_pct": props.get("du_lq_pct"),
            "weak_zones": props.get("weak_zones"),
            "aeti_mm": props.get("aeti_mm"),
            "t_mm": props.get("t_mm"),
            "t_share_pct": props.get("t_share_pct"),
            "rec_ver": props.get("rec_ver"),
            "rec_lvl": props.get("rec_lvl"),
            "unit": props.get("unit") or meta.get("unit") or "",
            "dataset": props.get("dataset") or meta.get("dataset") or "",
            "formula": props.get("formula") or meta.get("formula") or "",
            "is_derived": bool(props.get("is_derived", meta.get("is_derived", False))),
        }
        comparison_rows.append(row)

        series_map: dict[tuple[str, str], float | None] = {}
        if job.get("status") == "completed" and res:
            for sd, ed, val in _extract_area_series(str(job.get("job_type") or ""), res):
                key = (sd, ed)
                if key not in seen_dates:
                    seen_dates.add(key)
                    date_order.append(key)
                series_map[key] = float(val) if val is not None else None
        per_area_series[unique_name] = series_map

    date_order.sort()
    combined_series: list[dict[str, Any]] = []
    for sd, ed in date_order:
        point: dict[str, Any] = {"start_date": sd, "end_date": ed, "values": {}}
        for nm in area_names:
            point["values"][nm] = per_area_series[nm].get((sd, ed))
        combined_series.append(point)

    return {
        "batch_id": batch_id,
        "area_names": area_names,
        "comparison_rows": comparison_rows,
        "combined_series": combined_series,
        "metadata": shared_meta,
    }


def export_batch_geojson(
    batch_id: str,
    entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Export ALL areas in a multi-area batch into one RFC 7946 WGS84 GeoJSON FeatureCollection."""
    all_features: list[dict[str, Any]] = []
    area_names: list[str] = []
    shared_meta: dict[str, Any] = {}

    for idx, entry in enumerate(entries, start=1):
        job = entry["job"]
        res = entry.get("result")
        geom = entry.get("geometry")
        if job.get("status") != "completed" or not isinstance(res, dict):
            continue
        area_name = str(job.get("area_name") or f"Area {idx}")
        area_names.append(area_name)
        if not shared_meta and isinstance(job.get("metadata"), dict):
            shared_meta = dict(job["metadata"])
        fc = export_job_geojson(job, res, geometry_wgs84=geom)
        for feat in fc.get("features") or []:
            props = dict(feat.get("properties") or {})
            props["batch_id"] = batch_id
            props["area_name"] = area_name
            props["area_id"] = job.get("area_id")
            all_features.append({**feat, "properties": props})

    if not all_features:
        raise ValueError(f"Batch '{batch_id}' has no completed area geometries available for GeoJSON export.")

    return {
        "type": "FeatureCollection",
        "name": f"wapor_batch_{batch_id}",
        "metadata": {
            "batch_id": batch_id,
            "area_count": len(area_names),
            "area_names": area_names,
            **shared_meta,
            "attribution": FAO_ATTRIBUTION,
        },
        "features": all_features,
    }


def export_batch_geotiff(
    client: WaPORClient,
    batch_id: str,
    entries: list[dict[str, Any]],
) -> tuple[bytes, str, str]:
    """Export ALL completed areas' rasters in a batch.

    Returns `(raw_bytes, media_type, filename)`.
    When areas share a regional extent (<= 5 deg span), merges all masked area rasters into ONE
    georeferenced GeoTIFF (`.tif`). For trans-continental areas (> 5 deg span), bundles each area's
    georeferenced `.tif` plus `METADATA.json` into a `.zip` archive to avoid giant empty ocean grids.
    """
    collected: list[dict[str, Any]] = []
    for idx, entry in enumerate(entries, start=1):
        job = entry["job"]
        res = entry.get("result")
        geom = entry.get("geometry")
        if job.get("status") != "completed" or not isinstance(res, dict):
            continue
        rinfo = _compute_job_raster_grid(client, job, res, geom)
        if rinfo is None:
            continue
        area_name = str(job.get("area_name") or f"Area_{idx}")
        arr = rinfo["data_2d"].astype(np.float32)
        src_crs = rinfo["crs"]
        src_tf = rinfo["transform"]
        h, w = arr.shape
        if geom is not None:
            geom_in_src = gpd.GeoSeries([geom], crs="EPSG:4326").to_crs(src_crs).iloc[0]
            outside = geometry_mask([mapping(geom_in_src)], out_shape=(h, w), transform=src_tf, all_touched=True)
            arr = np.where(outside, np.nan, arr)

        # Normalize to EPSG:4326 when combining multiple grids cleanly
        bounds_src = rasterio.transform.array_bounds(h, w, src_tf)
        bounds_4326 = rasterio.warp.transform_bounds(src_crs, "EPSG:4326", *bounds_src)
        collected.append(
            {
                "area_name": area_name,
                "arr": arr,
                "crs": str(src_crs),
                "transform": src_tf,
                "bounds_4326": bounds_4326,
                "info": rinfo,
            }
        )

    if not collected:
        raise ValueError(
            f"Batch '{batch_id}' has no spatial rasters available for GeoTIFF export. "
            "For custom formulas, run with mode='raster' to generate per-pixel GeoTIFFs."
        )

    min_x = min(item["bounds_4326"][0] for item in collected)
    min_y = min(item["bounds_4326"][1] for item in collected)
    max_x = max(item["bounds_4326"][2] for item in collected)
    max_y = max(item["bounds_4326"][3] for item in collected)
    span_x = max_x - min_x
    span_y = max_y - min_y

    first_info = collected[0]["info"]
    common_tags = {
        "BATCH_ID": batch_id,
        "AREA_NAMES": ", ".join(item["area_name"] for item in collected),
        "SOURCE_VARIABLES": ",".join(str(v) for v in first_info["source_variables"]),
        "FORMULA": str(first_info["formula"]),
        "IS_DERIVED": str(bool(first_info["is_derived"])).lower(),
        "UNIT": str(first_info["unit"]),
        "ATTRIBUTION": FAO_ATTRIBUTION,
    }

    # Merge into a single regional GeoTIFF when areas are within 5 deg and share/reproject cleanly
    same_crs = len({item["crs"] for item in collected}) == 1
    if span_x <= 5.0 and span_y <= 5.0:
        memfiles: list[MemoryFile] = []
        datasets: list[Any] = []
        try:
            target_crs = collected[0]["crs"] if same_crs else "EPSG:4326"
            for item in collected:
                arr_use = item["arr"]
                tf_use = item["transform"]
                if item["crs"] != target_crs:
                    h0, w0 = arr_use.shape
                    b0 = rasterio.transform.array_bounds(h0, w0, tf_use)
                    tf_use, nw, nh = calculate_default_transform(item["crs"], target_crs, w0, h0, *b0)
                    dst_arr = np.full((nh, nw), np.nan, dtype=np.float32)
                    reproject(
                        source=arr_use,
                        destination=dst_arr,
                        src_transform=item["transform"],
                        src_crs=item["crs"],
                        dst_transform=tf_use,
                        dst_crs=target_crs,
                        src_nodata=np.nan,
                        dst_nodata=np.nan,
                        resampling=Resampling.nearest,
                    )
                    arr_use = dst_arr
                mf = MemoryFile()
                with mf.open(
                    driver="GTiff",
                    height=arr_use.shape[0],
                    width=arr_use.shape[1],
                    count=1,
                    dtype="float32",
                    crs=target_crs,
                    transform=tf_use,
                    nodata=float("nan"),
                ) as ds_w:
                    ds_w.write(arr_use, 1)
                memfiles.append(mf)
                datasets.append(mf.open())

            u_left = min(ds.bounds.left for ds in datasets)
            u_bottom = min(ds.bounds.bottom for ds in datasets)
            u_right = max(ds.bounds.right for ds in datasets)
            u_top = max(ds.bounds.top for ds in datasets)
            min_res_x = min(abs(ds.transform.a) for ds in datasets if abs(ds.transform.a) > 0)
            min_res_y = min(abs(ds.transform.e) for ds in datasets if abs(ds.transform.e) > 0)
            est_mosaic_w = int(np.ceil((u_right - u_left) / min_res_x)) if min_res_x > 0 else 0
            est_mosaic_h = int(np.ceil((u_top - u_bottom) / min_res_y)) if min_res_y > 0 else 0

            if est_mosaic_w <= 4096 and est_mosaic_h <= 4096:
                mosaic, out_tf = rasterio_merge(datasets, nodata=float("nan"))
                if mosaic.shape[1] <= 4096 and mosaic.shape[2] <= 4096:
                    with MemoryFile() as out_mf:
                        with out_mf.open(
                            driver="GTiff",
                            height=mosaic.shape[1],
                            width=mosaic.shape[2],
                            count=1,
                            dtype="float32",
                            crs=target_crs,
                            transform=out_tf,
                            nodata=float("nan"),
                            compress="deflate",
                        ) as dst:
                            dst.write(mosaic[0].astype(np.float32), 1)
                            dst.update_tags(**common_tags)
                        return out_mf.read(), "image/tiff", f"wapor_batch_{batch_id}.tif"
        finally:
            for ds in datasets:
                ds.close()
            for mf in memfiles:
                mf.close()

    # Fallback for widely separated areas across continents: zip one georeferenced GeoTIFF per area
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        used_files: set[str] = set()
        for idx, item in enumerate(collected, start=1):
            safe_base = re.sub(r"[^a-zA-Z0-9_-]+", "_", item["area_name"]).strip("_") or f"area_{idx}"
            fname = f"{safe_base}.tif"
            n = 2
            while fname in used_files:
                fname = f"{safe_base}_{n}.tif"
                n += 1
            used_files.add(fname)
            arr_use = item["arr"].astype(np.float32)
            with MemoryFile() as mf:
                with mf.open(
                    driver="GTiff",
                    height=arr_use.shape[0],
                    width=arr_use.shape[1],
                    count=1,
                    dtype="float32",
                    crs=item["crs"],
                    transform=item["transform"],
                    nodata=float("nan"),
                    compress="deflate",
                ) as dst:
                    dst.write(arr_use, 1)
                    dst.update_tags(**common_tags, AREA_NAME=item["area_name"])
                zf.writestr(fname, mf.read())
        zf.writestr("METADATA.json", json.dumps(common_tags, indent=2, ensure_ascii=False))
    return zbuf.getvalue(), "application/zip", f"wapor_batch_{batch_id}_geotiffs.zip"


def export_batch_xlsx(
    batch_id: str,
    entries: list[dict[str, Any]],
) -> bytes:
    """Build a multi-area Excel workbook: Summary_All_Areas, Combined_Series (column per area),
    one detailed sheet per area, and a Metadata sheet."""
    summary = build_batch_comparison_summary(batch_id, entries)
    wb = Workbook()
    wb.remove(wb.active)
    used_names: set[str] = set()

    def _add_sheet(title: str, headers: list[str], rows: list[list[Any]]) -> None:
        ws = wb.create_sheet(title=_safe_sheet_name(title, used_names))
        _append_safe_xlsx_row(ws, headers)
        for r in rows:
            _append_safe_xlsx_row(ws, r)
        _style_header_row(ws)

    # 1. Summary_All_Areas (1 row per area)
    sum_rows = [
        [
            r["area_name"],
            r["job_id"],
            r["status"],
            r["area_ha"],
            r["val_mean"],
            r["val_min"],
            r["val_max"],
            r["cum_total"],
            r["cu_pct"],
            r["du_lq_pct"],
            r["weak_zones"],
            r["unit"],
            r["dataset"],
            r["formula"],
        ]
        for r in summary["comparison_rows"]
    ]
    _add_sheet(
        "Summary_All_Areas",
        [
            "area_name",
            "job_id",
            "status",
            "area_ha",
            "mean",
            "min",
            "max",
            "cumulative_total",
            "cu_pct (%)",
            "du_lq_pct (%)",
            "weak_zones",
            "unit",
            "dataset",
            "formula",
        ],
        sum_rows,
    )

    # 2. Combined_Series (aligned dates, one column per area)
    if summary["combined_series"]:
        unit_lbl = str((summary["metadata"] or {}).get("unit") or "")
        col_headers = ["start_date", "end_date"] + [
            f"{nm} ({unit_lbl})" if unit_lbl else nm for nm in summary["area_names"]
        ]
        comb_rows = [
            [pt["start_date"], pt["end_date"]] + [pt["values"].get(nm) for nm in summary["area_names"]]
            for pt in summary["combined_series"]
        ]
        _add_sheet("Combined_Series", col_headers, comb_rows)

    # 3. One dedicated sheet per area
    for idx, entry in enumerate(entries, start=1):
        job = entry["job"]
        res = entry.get("result") or {}
        area_name = summary["area_names"][idx - 1]
        job_type = str(job.get("job_type") or "")

        if job_type == "timeseries" and isinstance(res.get("data"), list):
            unit = str(res.get("unit") or "")
            rows = [
                [r.get("start_date"), r.get("end_date"), r.get("number_of_days"), r.get("value"), r.get("valid_pixel_count")]
                for r in res["data"]
            ]
            _add_sheet(
                area_name,
                ["start_date", "end_date", "number_of_days", f"value ({unit})" if unit else "value", "valid_pixel_count"],
                rows,
            )
        elif job_type == "derived" and isinstance(res.get("timeseries"), list):
            va = str(res.get("input_a_variable") or "input_a")
            vb = str(res.get("input_b_variable") or "input_b")
            unit = str(res.get("unit") or "")
            rows = [
                [
                    r.get("start_date"),
                    r.get("end_date"),
                    r.get("number_of_days"),
                    r.get("input_a_value", r.get("numerator")),
                    r.get("input_b_value", r.get("denominator")),
                    r.get("derived_value", r.get("value")),
                ]
                for r in res["timeseries"]
            ]
            _add_sheet(area_name, ["start_date", "end_date", "days", va, vb, f"derived ({unit})" if unit else "derived"], rows)
        elif job_type == "custom_formula" and isinstance(res.get("timeseries"), list):
            src_vars = list(res.get("source_variables") or [])
            input_units = res.get("input_units") or {}
            unit = str(res.get("unit") or "")
            hdrs = ["start_date", "end_date", "number_of_days"] + [
                f"{sv} ({input_units.get(sv, '')})" if input_units.get(sv) else sv for sv in src_vars
            ] + [f"result ({unit})" if unit else "result"]
            rows = []
            for r in res["timeseries"]:
                inps = r.get("inputs") or {}
                rows.append([r.get("start_date"), r.get("end_date"), r.get("number_of_days")] + [inps.get(sv) for sv in src_vars] + [r.get("value")])
            _add_sheet(area_name, hdrs, rows)
        elif job_type == "growth_stages" and isinstance(res.get("phases"), list):
            rows = [
                [
                    p.get("phase_label"),
                    p.get("start_date"),
                    p.get("end_date"),
                    p.get("total_days"),
                    p.get("aeti_total_mm"),
                    p.get("t_total_mm"),
                    p.get("t_over_aeti_pct"),
                ]
                for p in res["phases"]
            ]
            _add_sheet(area_name, ["phase", "start_date", "end_date", "days", "aeti_total (mm)", "t_total (mm)", "t_over_aeti (%)"], rows)
        elif job_type == "weakpoints" and isinstance(res.get("indicators"), dict) and res["indicators"]:
            first_ind = next(iter(res["indicators"].values()))
            rows = [
                [u.get("start_date"), u.get("end_date"), u.get("mean"), u.get("cu_pct"), u.get("du_lq_pct"), u.get("cv")]
                for u in (first_ind.get("uniformity") or [])
            ]
            _add_sheet(area_name, ["start_date", "end_date", "mean", "cu_pct (%)", "du_lq_pct (%)", "cv"], rows)
        else:
            flat_rows = [[str(k), json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v] for k, v in res.items()]
            _add_sheet(area_name, ["field", "value"], flat_rows)

    # 4. Metadata Sheet
    m = summary["metadata"] or {}
    meta_rows = [
        ["batch_id", batch_id],
        ["area_count", len(summary["area_names"])],
        ["areas", ", ".join(summary["area_names"])],
        ["job_type", entries[0]["job"].get("job_type") if entries else ""],
        ["dataset", m.get("dataset") or "FAO WaPOR v3"],
        ["period_start", m.get("period_start") or ""],
        ["period_end", m.get("period_end") or ""],
        ["source_variables", ", ".join(str(v) for v in (m.get("source_variables") or []))],
        ["formula", m.get("formula") or ""],
        ["is_derived", str(bool(m.get("is_derived", False)))],
        ["unit", m.get("unit") or ""],
        ["data_policy", "Strictly raw FAO WaPOR v3 data only; derived metrics explicitly labeled is_derived=True with visible formulas."],
        ["fao_attribution", FAO_ATTRIBUTION],
        ["exported_at_utc", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")],
    ]
    _add_sheet("Metadata", ["property", "value"], meta_rows)

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
