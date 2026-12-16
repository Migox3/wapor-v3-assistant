"""FastAPI backend for FAO WaPOR v3 Spatial Statistics, Recommendations, Derived Indicators,
Weak-Point Diagnostics, and Growth-Stage Analysis.

Shares the unified `wapor_core` package with `server.py` (MCP server).

Key security and reliability guarantees:
  1. Never accepts local filesystem paths from clients (`allow_file_paths=False` on all endpoints).
  2. Binds to `127.0.0.1` by default; requires `WAPOR_API_TOKEN` (Bearer token) when bound to a
     non-loopback address or whenever `WAPOR_API_TOKEN` is set.
  3. Provides async/background jobs (`/jobs`) with a step log accessible via both JSON polling
     (`GET /jobs/{job_id}`) and Server-Sent Events (`GET /jobs/{job_id}/events`), and exports
     results as JSON, CSV, or GeoTIFF (`GET /jobs/{job_id}/result?format=json|csv|geotiff`).
  4. Validates uploaded vector files (`.geojson`, `.zip` shapefile, `.gpkg`) for file size (<= 15 MB),
     file extension, CRS (auto-reprojected to `EPSG:4326`), and 2D polygonal validity.
  5. Guards `POST /cache/clear` with explicit `confirm=True`.
"""

from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hmac
import io
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
import uuid
import zipfile
from typing import Any, Literal

import db as wapor_db
import exports as wapor_exports
from geometry_tools import (
    detect_magic_wand_boundary,
    read_uploaded_vector_bytes,
    validate_study_geometry,
)
import suggestions as wapor_suggestions
from validation_module import (
    get_nearby_validation as _get_nearby_validation,
    list_references as _list_references,
    search_references as _search_references,
)
from wapor_client import get_effective_tls_ca_info
from wapor_core import (
    DERIVED_INDICATOR_SPECS,
    FormulaAdviceError,
    WaPORClient,
    WaPORError,
    WaPORValidationError,
    _geodesic_area_km2,
    chart_all_field_pixels,
    compare_field_pixels,
    compute_custom_formula,
    compute_pixel_vs_field_card,
    compute_raster_statistics,
    inspect_field_pixels,
    list_field_pixels,
    load_cached_raster_stack,
    load_crop_calendar,
    load_crop_reference,
    magic_select_connected_area,
    parse_variable_code,
    preview_custom_formula,
    query_field_pixels_nl,
    run_derived_indicators_analysis,
    run_field_crop_phenology_analysis,
    run_growth_stage_analysis,
    run_spatial_weakpoints_analysis,
)

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
import geopandas as gpd
import pandas as pd
import pyogrio
from pydantic import BaseModel, Field
from shapely.errors import ShapelyError
from shapely.geometry import GeometryCollection, MultiPolygon, Polygon, box, mapping, shape
from shapely.ops import unary_union

logger = logging.getLogger("wapor_mcp.api")
WEB_APP_DIR = Path(__file__).resolve().parent / "Apps" / "web"

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB max vector upload size
ALLOWED_UPLOAD_EXTENSIONS = (".geojson", ".json", ".kml", ".zip", ".gpkg")

DEFAULT_JOB_TTL_SECONDS = 3600.0  # Completed/failed jobs expire after 1 hour
DEFAULT_MAX_JOBS = 200  # Maximum total job records retained in RAM

DEFAULT_CORS_ORIGINS: tuple[str, ...] = (
    "http://localhost:8501",
    "http://127.0.0.1:8501",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
)

_CLIENT_LOCK = threading.Lock()
_API_CLIENT: WaPORClient | None = None

_JOBS_LOCK = threading.Lock()
_JOBS_STORE: dict[str, dict[str, Any]] = {}
_JOB_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wapor_job")


def get_cors_allowed_origins() -> list[str]:
    """Return configured CORS allowed origins from `WAPOR_CORS_ORIGINS`, defaulting to localhost."""
    raw = os.environ.get("WAPOR_CORS_ORIGINS", "").strip()
    if not raw:
        return list(DEFAULT_CORS_ORIGINS)
    origins = [item.strip() for item in raw.split(",") if item.strip()]
    return origins or list(DEFAULT_CORS_ORIGINS)


def _get_job_ttl_seconds() -> float:
    raw = os.environ.get("WAPOR_JOB_TTL_SECONDS", "").strip()
    if not raw:
        return DEFAULT_JOB_TTL_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_JOB_TTL_SECONDS


def _get_max_jobs() -> int:
    raw = os.environ.get("WAPOR_MAX_JOBS", "").strip()
    if not raw:
        return DEFAULT_MAX_JOBS
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_MAX_JOBS


def _prune_jobs_store_locked(
    now_ts: float | None = None,
    *,
    ttl_seconds: float | None = None,
    max_jobs: int | None = None,
) -> int:
    """Evict expired jobs (TTL) and enforce max job count so results cannot pile up in RAM.

    Caller MUST hold `_JOBS_LOCK`.
    """
    now = time.time() if now_ts is None else float(now_ts)
    ttl = _get_job_ttl_seconds() if ttl_seconds is None else max(0.0, float(ttl_seconds))
    cap = _get_max_jobs() if max_jobs is None else max(1, int(max_jobs))

    evicted = 0

    # 1. Evict completed/failed jobs past TTL
    expired_ids = [
        jid
        for jid, rec in _JOBS_STORE.items()
        if rec.get("status") in ("completed", "failed")
        and (now - float(rec.get("completed_at_ts") or rec.get("created_at_ts") or 0.0)) > ttl
    ]
    for jid in expired_ids:
        _JOBS_STORE.pop(jid, None)
        evicted += 1

    # 2. Enforce max_jobs cap across terminal jobs only (never orphan active queued/running jobs)
    while len(_JOBS_STORE) > cap:
        terminal = [
            (float(rec.get("completed_at_ts") or rec.get("created_at_ts") or 0.0), float(rec.get("created_at_ts") or 0.0), jid)
            for jid, rec in _JOBS_STORE.items()
            if rec.get("status") in ("completed", "failed")
        ]
        if not terminal:
            break
        terminal.sort()
        victim_id = terminal[0][2]
        _JOBS_STORE.pop(victim_id, None)
        evicted += 1

    return evicted


def prune_jobs_store(
    *,
    now_ts: float | None = None,
    ttl_seconds: float | None = None,
    max_jobs: int | None = None,
) -> int:
    """Thread-safe cleanup for `_JOBS_STORE` AND persisted DB `analysis_jobs` (TTL expiry + max count)."""
    now = time.time() if now_ts is None else float(now_ts)
    ttl = _get_job_ttl_seconds() if ttl_seconds is None else max(0.0, float(ttl_seconds))
    cap = _get_max_jobs() if max_jobs is None else max(1, int(max_jobs))
    with _JOBS_LOCK:
        mem_evicted = _prune_jobs_store_locked(now_ts=now, ttl_seconds=ttl, max_jobs=cap)
    try:
        db_evicted = wapor_db.prune_jobs_db(now_ts=now, ttl_seconds=ttl, max_jobs=cap)
        if db_evicted:
            with _JOBS_LOCK:
                for jid in db_evicted:
                    _JOBS_STORE.pop(jid, None)
    except Exception as exc:
        logger.warning("Could not prune persisted jobs in DB: %s", exc)
    return mem_evicted


def get_api_client() -> WaPORClient:
    """Return the shared FastAPI WaPORClient instance with `allow_file_paths=False`."""
    global _API_CLIENT
    with _CLIENT_LOCK:
        if _API_CLIENT is None:
            env_cache = os.environ.get("WAPOR_MCP_CACHE_DIR")
            cache_dir = Path(env_cache) if env_cache else (Path(__file__).resolve().parent / "cache")
            _API_CLIENT = WaPORClient(cache_dir=cache_dir, allow_file_paths=False)
        return _API_CLIENT


def set_api_client(client: WaPORClient | None) -> None:
    """Override or reset the active WaPORClient (used by automated tests)."""
    global _API_CLIENT
    with _CLIENT_LOCK:
        if client is not None:
            client.allow_file_paths = False
        _API_CLIENT = client


def _verify_auth_token(request: Request) -> None:
    """Enforce Bearer token auth whenever WAPOR_API_TOKEN is configured."""
    expected_token = os.environ.get("WAPOR_API_TOKEN", "").strip()
    if not expected_token:
        return
    auth_header = request.headers.get("Authorization", "")
    x_token = request.headers.get("X-API-Token", "")
    provided = ""
    if auth_header.lower().startswith("bearer "):
        provided = auth_header[7:].strip()
    elif x_token:
        provided = x_token.strip()
    if not hmac.compare_digest(provided.encode("utf-8"), expected_token.encode("utf-8")):
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: valid Bearer token (Authorization: Bearer <WAPOR_API_TOKEN>) is required.",
        )


def _reject_file_path_region(region: Any) -> list[float] | dict[str, Any]:
    """Ensure `region` is an inline GeoJSON dict or 4-float bbox, never a local file path."""
    if isinstance(region, str):
        stripped = region.strip()
        if stripped.startswith("[") or stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                return _reject_file_path_region(parsed)
            except json.JSONDecodeError as exc:
                raise WaPORValidationError(f"Invalid JSON in region parameter: {exc}") from exc
        raise WaPORValidationError(
            "Local filesystem paths are not accepted by the API. Provide an inline GeoJSON "
            "Polygon/MultiPolygon/Feature/FeatureCollection or a [xmin, ymin, xmax, ymax] bounding box."
        )
    if isinstance(region, (list, tuple)):
        return [float(x) for x in region]
    if isinstance(region, dict):
        return region
    raise WaPORValidationError(
        "Invalid region format: expected inline GeoJSON object or [xmin, ymin, xmax, ymax] bounding box."
    )


app = FastAPI(
    title="FAO WaPOR v3 Spatial Analytics & Diagnostics API",
    version="0.2.0",
    description=(
        "REST & SSE Job API backed by `wapor_core` (`WaPORClient` + `weakpoints.py`). "
        "Provides WaPOR v2/v3 catalog recommendations, time series, area summaries, derived fractions, "
        "spatial weak-point diagnostics, and growth-stage analysis."
    ),
    dependencies=[Depends(_verify_auth_token)],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_allowed_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Token"],
)


def _normalize_polygon_geojson(region: Any) -> tuple[Polygon | MultiPolygon, dict[str, Any], float, float, list[float]]:
    """Validate an inline GeoJSON or bbox and return `(geom, geojson_dict, area_km2, area_ha, bbox)`."""
    safe = _reject_file_path_region(region)
    if isinstance(safe, list):
        if len(safe) != 4:
            raise WaPORValidationError("Bounding box must have 4 numeric values: [xmin, ymin, xmax, ymax].")
        xmin, ymin, xmax, ymax = [float(x) for x in safe]
        if xmin >= xmax or ymin >= ymax:
            raise WaPORValidationError("Bounding box must satisfy xmin < xmax and ymin < ymax.")
        geom: Polygon | MultiPolygon = box(xmin, ymin, xmax, ymax)
    else:
        gtype = safe.get("type")
        if gtype == "FeatureCollection":
            feats = safe.get("features") or []
            polys = [shape(f["geometry"]) for f in feats if f.get("geometry")]
            geom = unary_union(polys) if polys else Polygon()
        elif gtype == "Feature":
            geom = shape(safe.get("geometry") or {})
        else:
            geom = shape(safe)
        if not geom.is_valid:
            geom = geom.buffer(0)
        if isinstance(geom, GeometryCollection):
            polys = [g for g in geom.geoms if isinstance(g, (Polygon, MultiPolygon)) and not g.is_empty]
            geom = unary_union(polys) if polys else Polygon()
        if geom.is_empty or not isinstance(geom, (Polygon, MultiPolygon)):
            raise WaPORValidationError("Area geometry must be a valid non-empty Polygon or MultiPolygon.")

    xmin, ymin, xmax, ymax = geom.bounds
    if xmin < -180.0 or xmax > 180.0 or ymin < -90.0 or ymax > 90.0:
        raise WaPORValidationError(f"Coordinates {[xmin, ymin, xmax, ymax]} fall outside valid WGS84 bounds.")
    area_km2 = _geodesic_area_km2(geom)
    return (
        geom,
        mapping(geom),
        round(area_km2, 4),
        round(area_km2 * 100.0, 2),
        [round(float(v), 6) for v in geom.bounds],
    )


@app.exception_handler(FormulaAdviceError)
async def _handle_formula_advice_error(_: Request, exc: FormulaAdviceError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "error": "formula_advice",
            "advice": exc.advice,
            "code": exc.advice["code"],
            "reason": exc.advice["reason"],
            "suggestion": exc.advice["suggestion"],
            "detail": str(exc),
        },
    )


@app.exception_handler(WaPORValidationError)
async def _handle_validation_error(_: Request, exc: WaPORValidationError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": "validation_error", "detail": str(exc)})


@app.exception_handler(WaPORError)
async def _handle_wapor_error(_: Request, exc: WaPORError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"error": "wapor_data_error", "detail": str(exc)})


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class RegionRecommendRequest(BaseModel):
    region: list[float] | dict[str, Any] | str = Field(..., description="Inline GeoJSON or [xmin, ymin, xmax, ymax] bbox")
    start: str | None = Field(None, description="Optional start date YYYY-MM-DD")
    end: str | None = Field(None, description="Optional end date YYYY-MM-DD")


class TimeseriesRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    variable: str = "L3-AETI-D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    stat: str = "mean"
    l3_region: str | None = None
    convert_dekad_to_total: bool = False
    include_validation: bool = True
    force_refresh: bool = False


class AreaSummaryRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    variable: str = "L3-AETI-D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    l3_region: str | None = None
    include_validation: bool = True
    force_refresh: bool = False


class DerivedIndicatorRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    indicator_id: str = "T_OVER_AETI"
    level: str = "L3"
    frequency: str = "D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    l3_region: str | None = None


class CustomFormulaPreviewRequest(BaseModel):
    formula: str = Field(..., min_length=1)
    aliases: dict[str, str] | None = None
    level: str = "L3"
    frequency: str = "D"


class CustomFormulaRequest(BaseModel):
    region: list[float] | dict[str, Any] | str | None = None
    area_id: str | None = None
    formula: str = Field(..., min_length=1)
    aliases: dict[str, str] | None = None
    level: str = "L3"
    frequency: str = "D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    l3_region: str | None = None
    mask_rules: dict[str, Any] | None = None
    mode: Literal["timeseries", "raster"] = "timeseries"


class WeakpointsRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    variable: str = "L3-AETI-D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    l3_region: str | None = None
    inward_buffer_m: float | None = None
    include_t_fraction: bool = True


class GrowthStagesRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    level: str = "L3"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    l3_region: str | None = None


class MagicSelectRequest(BaseModel):
    lon: float
    lat: float
    variable: str | None = None
    start: str = "2024-03-01"
    end: str = "2024-04-30"
    relative_tolerance_pct: float | None = None
    search_radius_m: float = Field(1500.0, gt=0.0, le=25000.0)


class MagicWandRequest(BaseModel):
    lon: float
    lat: float
    tolerance_pct: float = Field(15.0, ge=2.0, le=60.0)
    source: Literal["auto", "osm", "pixel"] = "auto"
    variable: str | None = None
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    search_radius_m: float = Field(1500.0, gt=0.0, le=25000.0)


class GeometryValidateRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    level: str = "L3"
    auto_repair: bool = False


class AreaUpdateRequest(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    description: str | None = None
    region: list[float] | dict[str, Any] | str | None = None


class CacheClearRequest(BaseModel):
    confirm: bool = False


class JobCreateRequest(BaseModel):
    job_type: Literal[
        "timeseries",
        "area_summary",
        "recommend",
        "derived",
        "custom_formula",
        "raster_stats",
        "pixel_inspect",
        "pixel_nl_query",
        "chart_all_pixels",
        "crop_phenology",
        "weakpoints",
        "growth_stages",
        "magic_select",
        "list_variables",
        "list_l3_regions",
        "get_dataset_info",
        "get_nearby_validation",
        "list_references",
        "search_references",
    ]
    params: dict[str, Any] = Field(default_factory=dict)
    area_id: str | None = None
    user_prompt: str | None = None
    mcp_tool_name: str | None = None


class RasterStatsRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    variable: str = "L3-AETI-D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    stat: Literal["max", "mean", "min", "sum", "cumulative_total", "all"] = "mean"
    mode: Literal["per_pixel", "per_period", "per_pixel_per_period", "whole_selected_period"] = "per_pixel"
    period_group: Literal["dekad", "month", "whole_period"] = "dekad"
    period_filter: list[str] | str | None = None
    l3_region: str | None = None
    area_id: str | None = None
    user_prompt: str | None = None


class PixelListRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    variable: str = "L3-AETI-D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    l3_region: str | None = None
    page: int = Field(1, ge=1)
    page_size: int = Field(60, ge=1, le=500)
    only_valid: bool = False


class PixelInspectRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    variable: str = "L3-AETI-D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    pixel_ids: list[int] | None = None
    lon: float | None = None
    lat: float | None = None
    extra_variables: list[str] | None = None
    month_filter: str | None = None
    l3_region: str | None = None


class ChartAllPixelsRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    variable: str = "L3-AETI-D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    display_mode: Literal["auto", "all", "sample", "page", "selected"] = "auto"
    page: int = Field(1, ge=1)
    page_size: int = Field(25, ge=1, le=200)
    max_lines: int = Field(25, ge=1, le=200)
    selected_pixel_ids: list[int] | None = None
    l3_region: str | None = None


class PixelCompareRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    variable: str = "L3-AETI-D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    metric: str = "mean"
    mode: str = "whole_selected_period"
    field_name: str | None = None
    min_valid_timesteps: int | None = Field(None, ge=1)
    l3_region: str | None = None


class PixelVsFieldRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    variable: str = "L3-AETI-D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    pixel_id: int | None = Field(None, ge=1)
    lon: float | None = None
    lat: float | None = None
    metric: str = "mean"
    mode: str = "whole_selected_period"
    field_name: str | None = None
    min_valid_timesteps: int | None = Field(None, ge=1)
    l3_region: str | None = None


class PixelNLQueryRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    variable: str = "L3-AETI-D"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    query_kind: Literal["highest", "lowest", "range"] = "highest"
    metric: str = "mean"
    mode: str = "whole_selected_period"
    range_min: float | None = None
    range_max: float | None = None
    field_name: str | None = None
    min_valid_timesteps: int | None = Field(None, ge=1)
    overrides_applied: list[str] | None = None
    l3_region: str | None = None


class CropPhenologyRequest(BaseModel):
    region: list[float] | dict[str, Any] | str
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    level: str = "L3"
    field_key: str | None = None
    field_name: str | None = None
    l3_region: str | None = None
    include_kc_ret_check: bool = False
    kc_ret_crop_id: str | None = None


class FieldCropConfirmRequest(BaseModel):
    crop_name: str = Field("", max_length=160)
    crop_id: str | None = Field(None, max_length=64)
    confirmation_status: Literal["confirmed", "other", "unknown"] = "confirmed"
    area_id: str | None = None
    field_name: str | None = Field(None, max_length=200)
    notes: str | None = Field(None, max_length=500)


class AreaCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str | None = None
    region: list[float] | dict[str, Any] | str
    source_crs: str = "EPSG:4326"


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1)
    suggestion_id: str | None = None
    area_id: str | None = None
    region: list[float] | dict[str, Any] | str | None = None
    level: str = "L3"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    session_id: str = "default"
    active_variable: str | None = None
    active_stat: str | None = None
    active_mode: str | None = None
    field_key: str | None = None
    field_name: str | None = None
    loaded_variables: list[str] | None = None


class BatchAreaItem(BaseModel):
    area_id: str | None = None
    name: str = Field(..., min_length=1, max_length=200)
    region: list[float] | dict[str, Any] | str | None = None


class BatchAnalysisRequest(BaseModel):
    areas: list[BatchAreaItem] = Field(..., min_length=1, max_length=50)
    job_type: Literal[
        "timeseries",
        "area_summary",
        "recommend",
        "derived",
        "custom_formula",
        "raster_stats",
        "pixel_inspect",
        "pixel_nl_query",
        "chart_all_pixels",
        "crop_phenology",
        "weakpoints",
        "growth_stages",
    ] | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    message: str | None = None
    suggestion_id: str | None = None
    level: str = "L3"
    start: str = "2024-11-21"
    end: str = "2025-05-31"
    user_prompt: str | None = None
    mcp_tool_name: str | None = None


# ---------------------------------------------------------------------------
# 1. Catalog & Upload Endpoints
# ---------------------------------------------------------------------------


@app.get("/health")
def health_check() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "wapor-v3-api",
        "allow_file_paths": False,
        "auth_required": bool(os.environ.get("WAPOR_API_TOKEN", "").strip()),
        "tls_ca": get_effective_tls_ca_info(),
    }


@app.get("/variables")
def api_list_variables(
    level: str | None = None,
    frequency: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    return get_api_client().list_variables(level=level, frequency=frequency, search=search)


@app.get("/l3-regions")
def api_list_l3_regions(
    lon: float | None = None,
    lat: float | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    if (lon is None) != (lat is None):
        raise WaPORValidationError("Provide both 'lon' and 'lat' together when filtering Level-3 regions by point.")
    pt = [lon, lat] if (lon is not None and lat is not None) else None
    return get_api_client().list_l3_regions(bbox_or_point=pt, search=search)


@app.get("/dataset-info/{variable}")
def api_get_dataset_info(variable: str, l3_region: str | None = None) -> dict[str, Any]:
    return get_api_client().get_dataset_info(variable=variable, l3_region=l3_region)


@app.get("/derived-indicators")
def api_list_derived_indicators() -> dict[str, Any]:
    return {"count": len(DERIVED_INDICATOR_SPECS), "indicators": list(DERIVED_INDICATOR_SPECS.values())}


@app.post("/upload-vector")
async def api_upload_vector(
    file: UploadFile = File(...),
    level: str = Query("L3", description="Target WaPOR resolution level for size validation (L1, L2, L3)"),
) -> dict[str, Any]:
    """Validate an uploaded .geojson, .kml, .zip shapefile, or .gpkg, reproject to EPSG:4326, and return inline GeoJSON."""
    filename = file.filename or "uploaded_area"
    raw_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    parsed = read_uploaded_vector_bytes(filename, raw_bytes, max_bytes=MAX_UPLOAD_BYTES)
    validation = validate_study_geometry(parsed["geometry"], level=level, auto_repair=False)
    return {**parsed, "validation": validation}


# ---------------------------------------------------------------------------
# 2. Direct Synchronous Analysis Endpoints
# ---------------------------------------------------------------------------


@app.post("/recommend")
def api_recommend(req: RegionRecommendRequest) -> dict[str, Any]:
    safe_reg = _reject_file_path_region(req.region)
    return get_api_client().recommend_for_area(region=safe_reg, start=req.start, end=req.end, allow_file_paths=False)


@app.post("/timeseries")
def api_timeseries(req: TimeseriesRequest) -> dict[str, Any]:
    safe_reg = _reject_file_path_region(req.region)
    return get_api_client().get_timeseries(
        region=safe_reg,
        variable=req.variable,
        start=req.start,
        end=req.end,
        stat=req.stat,
        l3_region=req.l3_region,
        convert_dekad_to_total=req.convert_dekad_to_total,
        include_validation=req.include_validation,
        force_refresh=req.force_refresh,
        allow_file_paths=False,
    )


@app.post("/area-summary")
def api_area_summary(req: AreaSummaryRequest) -> dict[str, Any]:
    safe_reg = _reject_file_path_region(req.region)
    return get_api_client().get_area_summary(
        region=safe_reg,
        variable=req.variable,
        start=req.start,
        end=req.end,
        l3_region=req.l3_region,
        include_validation=req.include_validation,
        force_refresh=req.force_refresh,
        allow_file_paths=False,
    )


@app.post("/analyze/derived")
def api_analyze_derived(req: DerivedIndicatorRequest) -> dict[str, Any]:
    safe_reg = _reject_file_path_region(req.region)
    return run_derived_indicators_analysis(
        get_api_client(),
        region=safe_reg,
        indicator_id=req.indicator_id,
        level=req.level,
        frequency=req.frequency,
        start=req.start,
        end=req.end,
        l3_region=req.l3_region,
        allow_file_paths=False,
    )


@app.post("/analyze/formula/parse")
def api_parse_custom_formula(req: CustomFormulaPreviewRequest) -> dict[str, Any]:
    """Validate & parse a custom formula (or natural-language math phrase) before execution."""
    return preview_custom_formula(
        get_api_client(),
        formula=req.formula,
        aliases=req.aliases,
        level=req.level,
        frequency=req.frequency,
    )


@app.post("/analyze/formula")
def api_analyze_custom_formula(req: CustomFormulaRequest) -> dict[str, Any]:
    """Validate a custom AST formula and launch a tracked DB-persisted job using the existing job flow."""
    # Validate upfront so syntax/security/variable advice returns immediately with HTTP 400 {code, reason, suggestion}
    preview = preview_custom_formula(
        get_api_client(),
        formula=req.formula,
        aliases=req.aliases,
        level=req.level,
        frequency=req.frequency,
    )

    resolved_region: list[float] | dict[str, Any] | None = None
    if req.region is not None:
        resolved_region = _reject_file_path_region(req.region)
    elif req.area_id:
        with wapor_db.get_db_session() as session:
            area = session.get(wapor_db.StudyArea, req.area_id)
            if area is None:
                raise HTTPException(status_code=404, detail=f"Area '{req.area_id}' not found.")
            resolved_region = area.geometry_geojson

    if resolved_region is None:
        raise FormulaAdviceError(
            "MISSING_STUDY_AREA",
            "No study area polygon or bounding box was provided.",
            "Draw, upload, or select a study area on the map (or pass 'region' / 'area_id') before running a formula.",
        )

    params = {
        "region": resolved_region,
        "formula": preview["formula_normalized"],
        "formula_as_typed": req.formula,
        "aliases": req.aliases,
        "level": req.level,
        "frequency": req.frequency,
        "start": req.start,
        "end": req.end,
        "l3_region": req.l3_region,
        "mask_rules": req.mask_rules,
        "mode": req.mode,
    }
    job_info = _submit_tracked_job(
        job_type="custom_formula",
        params=params,
        area_id=req.area_id,
        user_prompt=req.formula.strip(),
        mcp_tool_name="compute_custom_formula",
    )
    return {**job_info, "parsed_preview": preview}


@app.post("/analyze/weakpoints")
def api_analyze_weakpoints(req: WeakpointsRequest) -> dict[str, Any]:
    safe_reg = _reject_file_path_region(req.region)
    return run_spatial_weakpoints_analysis(
        get_api_client(),
        region=safe_reg,
        variable=req.variable,
        start=req.start,
        end=req.end,
        l3_region=req.l3_region,
        inward_buffer_m=req.inward_buffer_m,
        include_t_fraction=req.include_t_fraction,
        allow_file_paths=False,
    )


@app.post("/analyze/growth-stages")
def api_analyze_growth_stages(req: GrowthStagesRequest) -> dict[str, Any]:
    safe_reg = _reject_file_path_region(req.region)
    return run_growth_stage_analysis(
        get_api_client(),
        region=safe_reg,
        level=req.level,
        start=req.start,
        end=req.end,
        l3_region=req.l3_region,
        allow_file_paths=False,
    )


@app.post("/magic-select")
def api_magic_select(req: MagicSelectRequest) -> dict[str, Any]:
    return magic_select_connected_area(
        get_api_client(),
        lon=req.lon,
        lat=req.lat,
        variable=req.variable,
        start=req.start,
        end=req.end,
        relative_tolerance_pct=req.relative_tolerance_pct,
        search_radius_m=req.search_radius_m,
    )


@app.post("/magic-wand")
def api_magic_wand(req: MagicWandRequest) -> dict[str, Any]:
    """Automatic parcel/field boundary preview via OSM Overpass or WaPOR satellite pixel-similarity."""
    return detect_magic_wand_boundary(
        get_api_client(),
        lon=req.lon,
        lat=req.lat,
        tolerance_pct=req.tolerance_pct,
        source=req.source,
        variable=req.variable,
        start=req.start,
        end=req.end,
        search_radius_m=req.search_radius_m,
    )


@app.post("/areas/validate")
def api_validate_area_geometry(req: GeometryValidateRequest) -> dict[str, Any]:
    """Validate study-area topology (self-intersections) and size vs WaPOR L1/L2/L3 caps."""
    safe_reg = _reject_file_path_region(req.region)
    return validate_study_geometry(safe_reg, level=req.level, auto_repair=req.auto_repair)


@app.get("/cache")
def api_cache_status(action: Literal["status", "list"] = "status") -> dict[str, Any]:
    return get_api_client().manage_cache(action=action, confirm=False)


@app.post("/cache/clear")
def api_cache_clear(req: CacheClearRequest) -> dict[str, Any]:
    return get_api_client().manage_cache(action="clear", confirm=req.confirm)


# ---------------------------------------------------------------------------
# 3. Web UI Static Serving, MCP Suggestions, Saved Study Areas & Chat Assistant
# ---------------------------------------------------------------------------


_NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


@app.get("/", include_in_schema=False)
def serve_web_app() -> Response:
    """Serve the WaPOR Chat + Map Assistant web interface."""
    index_file = WEB_APP_DIR / "index.html"
    if index_file.is_file():
        return FileResponse(index_file, media_type="text/html", headers=_NO_CACHE_HEADERS)
    return JSONResponse(
        {
            "service": "wapor-v3-api",
            "docs": "/docs",
            "suggestions": "/suggestions",
            "equations": "/equations",
            "chat": "/chat",
            "areas": "/areas",
        }
    )


@app.get("/field-view", include_in_schema=False)
def serve_field_view() -> Response:
    """Serve the dedicated field-scoped view page for a single selected study area."""
    fv_file = WEB_APP_DIR / "field_view.html"
    if fv_file.is_file():
        return FileResponse(fv_file, media_type="text/html", headers=_NO_CACHE_HEADERS)
    raise HTTPException(status_code=404, detail="Field view page not found.")


@app.get("/static/{asset_path:path}", include_in_schema=False)
def serve_web_asset(asset_path: str) -> Response:
    """Serve static JS/CSS assets from Apps/web with strict path-traversal containment."""
    root_resolved = WEB_APP_DIR.resolve()
    target = (root_resolved / asset_path).resolve()
    if not target.is_relative_to(root_resolved) or not target.is_file():
        raise HTTPException(status_code=404, detail="Static asset not found.")
    return FileResponse(target, headers=_NO_CACHE_HEADERS)


@app.get("/suggestions")
def api_get_suggestions(
    q: str = Query("", description="Partial user text for live autocomplete"),
    level: str = Query("L3", description="Preferred WaPOR level (L1, L2, L3)"),
    limit: int = Query(10, ge=1, le=30),
    has_area: bool = Query(False, description="Whether a study area is currently selected"),
    loaded_variable: str | None = Query(None, description="Currently loaded WaPOR layer code (e.g. L3-AETI-D)"),
) -> dict[str, Any]:
    """Return live autocomplete suggestions derived directly from registered MCP server tools and DB equations."""
    items = wapor_suggestions.search_suggestions(
        q,
        preferred_level=level,
        limit=limit,
        has_area=has_area,
        loaded_variable=loaded_variable,
    )
    return {
        "query": q,
        "level": level.upper(),
        "has_area": has_area,
        "loaded_variable": loaded_variable,
        "count": len(items),
        "suggestions": items,
    }


@app.post("/analyze/stats")
def api_analyze_stats(req: RasterStatsRequest) -> dict[str, Any]:
    """Launch a tracked background job computing per-pixel, per-period, or per-pixel-per-period raster statistics."""
    safe_reg = _reject_file_path_region(req.region)
    params = {
        "region": safe_reg,
        "variable": req.variable,
        "start": req.start,
        "end": req.end,
        "stat": req.stat,
        "mode": req.mode,
        "period_group": req.period_group,
        "period_filter": req.period_filter,
        "l3_region": req.l3_region,
    }
    return _submit_tracked_job(
        job_type="raster_stats",
        params=params,
        area_id=req.area_id,
        user_prompt=req.user_prompt or f"{req.stat} {req.mode} ({req.variable})",
        mcp_tool_name="get_timeseries",
    )


@app.post("/pixels/list")
def api_list_pixels(req: PixelListRequest) -> dict[str, Any]:
    """Return deterministic numbered pixels (`1..N`) inside the selected study area."""
    safe_reg = _reject_file_path_region(req.region)
    return list_field_pixels(
        get_api_client(),
        region=safe_reg,
        variable=req.variable,
        start=req.start,
        end=req.end,
        l3_region=req.l3_region,
        page=req.page,
        page_size=req.page_size,
        only_valid=req.only_valid,
        allow_file_paths=False,
    )


@app.post("/pixels/inspect")
def api_inspect_pixels(req: PixelInspectRequest) -> dict[str, Any]:
    """Inspect one or more deterministic numbered pixels by click `(lon, lat)` or explicit `pixel_ids`."""
    safe_reg = _reject_file_path_region(req.region)
    return inspect_field_pixels(
        get_api_client(),
        region=safe_reg,
        variable=req.variable,
        start=req.start,
        end=req.end,
        pixel_ids=req.pixel_ids,
        lon=req.lon,
        lat=req.lat,
        extra_variables=req.extra_variables,
        month_filter=req.month_filter,
        l3_region=req.l3_region,
        allow_file_paths=False,
    )


@app.post("/pixels/chart-all")
def api_chart_all_pixels(req: ChartAllPixelsRequest) -> dict[str, Any]:
    """Return all-pixel aggregate envelopes + paged/sampled individual pixel trajectories across the field."""
    safe_reg = _reject_file_path_region(req.region)
    return chart_all_field_pixels(
        get_api_client(),
        region=safe_reg,
        variable=req.variable,
        start=req.start,
        end=req.end,
        display_mode=req.display_mode,
        page=req.page,
        page_size=req.page_size,
        max_lines=req.max_lines,
        selected_pixel_ids=req.selected_pixel_ids,
        l3_region=req.l3_region,
        allow_file_paths=False,
    )


@app.post("/pixels/compare")
def api_compare_pixels(req: PixelCompareRequest) -> dict[str, Any]:
    """Compare and rank all valid pixels inside the selected field on one chosen metric with explicit tie and NoData handling."""
    safe_reg = _reject_file_path_region(req.region)
    return compare_field_pixels(
        get_api_client(),
        region=safe_reg,
        variable=req.variable,
        start=req.start,
        end=req.end,
        metric=req.metric,
        mode=req.mode,
        field_name=req.field_name,
        min_valid_timesteps=req.min_valid_timesteps,
        l3_region=req.l3_region,
        allow_file_paths=False,
    )


@app.post("/pixels/vs-field")
def api_pixel_vs_field(req: PixelVsFieldRequest) -> dict[str, Any]:
    """Compare a selected pixel against field mean, highest, lowest, and rank on the exact same scope."""
    safe_reg = _reject_file_path_region(req.region)
    return compute_pixel_vs_field_card(
        get_api_client(),
        region=safe_reg,
        variable=req.variable,
        start=req.start,
        end=req.end,
        pixel_id=req.pixel_id,
        lon=req.lon,
        lat=req.lat,
        metric=req.metric,
        mode=req.mode,
        field_name=req.field_name,
        min_valid_timesteps=req.min_valid_timesteps,
        l3_region=req.l3_region,
        allow_file_paths=False,
    )


@app.post("/pixels/query")
def api_pixel_nl_query(req: PixelNLQueryRequest) -> dict[str, Any]:
    """Execute a natural-language pixel query (`highest`, `lowest`, or inclusive `range`) using shared ranking rules."""
    safe_reg = _reject_file_path_region(req.region)
    return query_field_pixels_nl(
        get_api_client(),
        region=safe_reg,
        variable=req.variable,
        start=req.start,
        end=req.end,
        query_kind=req.query_kind,
        metric=req.metric,
        mode=req.mode,
        range_min=req.range_min,
        range_max=req.range_max,
        field_name=req.field_name,
        min_valid_timesteps=req.min_valid_timesteps,
        overrides_applied=req.overrides_applied,
        l3_region=req.l3_region,
        allow_file_paths=False,
    )


@app.get("/crop-reference")
def api_get_crop_reference() -> dict[str, Any]:
    """Return the bundled static FAO crop reference table and offline GIEWS crop calendar metadata."""
    return {
        "evidence_type": "FAO reference",
        "crop_reference": load_crop_reference(),
        "crop_calendar_summary": {
            "source": load_crop_calendar().get("source"),
            "countries": [c["country"] for c in (load_crop_calendar().get("countries") or [])],
            "bundled_static": True,
        },
    }


@app.post("/analyze/crop-phenology")
def api_analyze_crop_phenology(req: CropPhenologyRequest) -> dict[str, Any]:
    """Run derived NPP phenology, overlap-day seasonal AETI accumulation, offline crop calendar, and confirmation-gated crop suggestion."""
    safe_reg = _reject_file_path_region(req.region)
    res = run_field_crop_phenology_analysis(
        get_api_client(),
        region=safe_reg,
        start=req.start,
        end=req.end,
        level=req.level,
        field_name=req.field_name,
        l3_region=req.l3_region,
        include_kc_ret_check=req.include_kc_ret_check,
        kc_ret_crop_id=req.kc_ret_crop_id,
        allow_file_paths=False,
    )
    if req.field_key:
        res["confirmed_crop"] = wapor_db.get_field_crop_confirmation(req.field_key)
    return res


@app.get("/fields/{field_key}/crop")
def api_get_field_crop(field_key: str) -> dict[str, Any]:
    """Retrieve the user-confirmed crop label stored for a field, if any."""
    rec = wapor_db.get_field_crop_confirmation(field_key)
    return {"field_key": field_key, "confirmed_crop": rec}


@app.post("/fields/{field_key}/crop")
def api_save_field_crop(field_key: str, req: FieldCropConfirmRequest) -> dict[str, Any]:
    """Persist an explicit user-confirmed crop choice (ranked candidate, 'other' free text, or 'unknown') for a field."""
    try:
        saved = wapor_db.save_field_crop_confirmation(
            field_key=field_key,
            crop_name=req.crop_name,
            crop_id=req.crop_id,
            confirmation_status=req.confirmation_status,
            area_id=req.area_id,
            field_name=req.field_name,
            notes=req.notes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"saved": True, "confirmed_crop": saved}


class EquationCreateRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=32)
    name: str = Field(..., min_length=2, max_length=200)
    category: str = Field("Custom Equation", max_length=100)
    formula_display: str = Field(..., min_length=2, max_length=300)
    formula_engine: str | None = Field(None, max_length=300)
    required_wapor_vars: list[str] = Field(default_factory=list)
    parameters: list[dict[str, Any]] = Field(default_factory=list)
    unit: str = Field("dimensionless", max_length=64)
    description: str = Field(..., min_length=4, max_length=2000)
    interpretation: str = Field("", max_length=2000)
    source_citation: str = Field(..., min_length=3, max_length=1000)
    source_notes: str | None = Field(None, max_length=1000)
    computable_mode: str = Field("formula", max_length=32)
    mcp_tool: str = Field("compute_custom_formula", max_length=128)
    keywords: list[str] = Field(default_factory=list)
    priority: int = Field(75, ge=1, le=100)


@app.get("/equations")
def api_list_equations(
    q: str | None = Query(None, description="Optional search text across equations, codes, and sources"),
    category: str | None = Query(None, description="Optional category filter"),
) -> dict[str, Any]:
    """Return all agro-hydrological equations stored in the database with explanations and citations."""
    items = wapor_db.list_equations(query=q, category=category)
    return {"count": len(items), "equations": items}


@app.get("/equations/{code_or_id}")
def api_get_equation(code_or_id: str) -> dict[str, Any]:
    """Retrieve one equation's full formula, parameter specs, explanation, and authoritative source."""
    item = wapor_db.get_equation(code_or_id)
    if item is None:
        raise HTTPException(status_code=404, detail=f"Equation '{code_or_id}' not found.")
    return item


@app.post("/equations")
def api_upsert_equation(req: EquationCreateRequest) -> dict[str, Any]:
    """Persist a new or updated equation into the database so it immediately appears in chat suggestions."""
    saved = wapor_db.upsert_equation(req.model_dump())
    return {"saved": True, "equation": saved}


@app.get("/sample-areas")
def api_sample_areas() -> dict[str, Any]:
    """Provide quick-start sample polygons (any user polygon on Earth is supported)."""
    samples = [
        {
            "id": "sample_east_nile",
            "name": "East Nile Delta Irrigated Farm (Egypt, L3 ENO)",
            "description": "41 ha irrigated circular parcel inside FAO WaPOR v3 20 m L3 region ENO.",
            "geometry": mapping(box(32.049, 30.602, 32.057, 30.609)),
        },
        {
            "id": "sample_bekaa",
            "name": "Bekaa Valley Agricultural Block (Lebanon, L3 BKA)",
            "description": "Irrigated parcel inside FAO WaPOR v3 20 m L3 region BKA.",
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [35.910, 33.800],
                        [35.924, 33.800],
                        [35.924, 33.812],
                        [35.910, 33.812],
                        [35.910, 33.800],
                    ]
                ],
            },
        },
        {
            "id": "sample_awash",
            "name": "Awash River Basin Scheme (Ethiopia, L3 AWA)",
            "description": "Irrigated farmland inside FAO WaPOR v3 20 m L3 region AWA.",
            "geometry": mapping(box(39.920, 8.750, 39.935, 8.764)),
        },
    ]
    return {"count": len(samples), "samples": samples}


@app.get("/areas")
def api_list_areas() -> dict[str, Any]:
    """List all persisted user study areas from the database."""
    with wapor_db.get_db_session() as session:
        rows = session.query(wapor_db.StudyArea).order_by(wapor_db.StudyArea.created_at.desc()).all()
        items = [r.to_dict() for r in rows]
    return {"count": len(items), "areas": items}


@app.post("/areas")
def api_create_area(req: AreaCreateRequest) -> dict[str, Any]:
    """Validate and persist a user study area polygon in the database."""
    geom, geojson_dict, area_km2, area_ha, bbox = _normalize_polygon_geojson(req.region)
    centroid = geom.centroid
    now = datetime.now(timezone.utc)
    area_id = uuid.uuid4().hex[:16]
    with wapor_db.get_db_session() as session:
        row = wapor_db.StudyArea(
            id=area_id,
            name=req.name.strip(),
            description=(req.description or "").strip() or None,
            geometry_geojson=geojson_dict,
            bbox_wgs84=bbox,
            centroid_lon=round(float(centroid.x), 6),
            centroid_lat=round(float(centroid.y), 6),
            area_km2=area_km2,
            area_ha=area_ha,
            source_crs=req.source_crs or "EPSG:4326",
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        out = row.to_dict()
    return out


@app.patch("/areas/{area_id}")
def api_update_area(area_id: str, req: AreaUpdateRequest) -> dict[str, Any]:
    """Rename a saved study area or update its edited polygon geometry."""
    with wapor_db.get_db_session() as session:
        row = session.get(wapor_db.StudyArea, area_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Area '{area_id}' not found.")
        if req.name is not None:
            row.name = req.name.strip()
        if req.description is not None:
            row.description = req.description.strip() or None
        if req.region is not None:
            geom, geojson_dict, area_km2, area_ha, bbox = _normalize_polygon_geojson(req.region)
            centroid = geom.centroid
            row.geometry_geojson = geojson_dict
            row.bbox_wgs84 = bbox
            row.centroid_lon = round(float(centroid.x), 6)
            row.centroid_lat = round(float(centroid.y), 6)
            row.area_km2 = area_km2
            row.area_ha = area_ha
        row.updated_at = datetime.now(timezone.utc)
        session.flush()
        return row.to_dict()


@app.delete("/areas/{area_id}")
def api_delete_area(area_id: str) -> dict[str, Any]:
    """Delete a persisted study area by ID."""
    with wapor_db.get_db_session() as session:
        row = session.get(wapor_db.StudyArea, area_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Area '{area_id}' not found.")
        session.delete(row)
    return {"deleted": True, "area_id": area_id}


# ---------------------------------------------------------------------------
# 4. Background Jobs with DB Persistence, Step Logs (Polling + SSE) & Exports
# ---------------------------------------------------------------------------


def _export_urls_for_job(job_id: str) -> dict[str, str]:
    return {
        "json": f"/jobs/{job_id}/result?format=json",
        "csv": f"/jobs/{job_id}/result?format=csv",
        "geojson": f"/jobs/{job_id}/result?format=geojson",
        "shapefile": f"/jobs/{job_id}/result?format=shapefile",
        "geotiff": f"/jobs/{job_id}/result?format=geotiff",
        "xlsx": f"/jobs/{job_id}/result?format=xlsx",
        "map_layer": f"/jobs/{job_id}/map-layer",
    }


def _persist_new_job_db(record: dict[str, Any]) -> None:
    meta = wapor_db.extract_job_metadata(record["job_type"], record["params"], None)
    now = datetime.now(timezone.utc)
    try:
        with wapor_db.get_db_session() as session:
            area_id = record.get("area_id")
            if area_id and session.get(wapor_db.StudyArea, area_id) is None:
                area_id = None
            session.add(
                wapor_db.AnalysisJob(
                    job_id=record["job_id"],
                    batch_id=record.get("batch_id"),
                    area_id=area_id,
                    area_name=record.get("area_name"),
                    job_type=record["job_type"],
                    user_prompt=record.get("user_prompt"),
                    mcp_tool_name=record.get("mcp_tool_name"),
                    status=record["status"],
                    params_json=record["params"],
                    steps_json=list(record["steps"]),
                    result_json=record.get("result"),
                    error=record.get("error"),
                    dataset=meta["dataset"],
                    period_start=meta["period_start"],
                    period_end=meta["period_end"],
                    source_variables_json=meta["source_variables"],
                    formula=meta["formula"],
                    is_derived=meta["is_derived"],
                    unit=meta["unit"],
                    created_at=now,
                    created_at_ts=float(record["created_at_ts"]),
                )
            )
    except Exception as exc:
        logger.warning("Failed to persist new job %s in DB: %s", record["job_id"], exc)


def _sync_job_to_db(job_id: str, snapshot: dict[str, Any] | None = None) -> None:
    if snapshot is not None:
        snap = snapshot
    else:
        with _JOBS_LOCK:
            rec = _JOBS_STORE.get(job_id)
            if rec is None:
                return
            snap = {
                "job_type": rec["job_type"],
                "status": rec["status"],
                "params": rec["params"],
                "steps": list(rec["steps"]),
                "result": rec.get("result"),
                "error": rec.get("error"),
                "completed_at_ts": rec.get("completed_at_ts"),
            }
    meta = wapor_db.extract_job_metadata(snap["job_type"], snap["params"], snap["result"])
    try:
        with wapor_db.get_db_session() as session:
            row = session.get(wapor_db.AnalysisJob, job_id)
            if row is None:
                return
            row.status = snap["status"]
            row.steps_json = snap["steps"]
            row.result_json = snap["result"]
            row.error = snap["error"]
            row.dataset = meta["dataset"]
            row.period_start = meta["period_start"]
            row.period_end = meta["period_end"]
            row.source_variables_json = meta["source_variables"]
            row.formula = meta["formula"]
            row.is_derived = meta["is_derived"]
            row.unit = meta["unit"]
            if snap["completed_at_ts"] is not None:
                row.completed_at_ts = float(snap["completed_at_ts"])
                row.completed_at = datetime.fromtimestamp(float(snap["completed_at_ts"]), tz=timezone.utc)
    except Exception as exc:
        logger.warning("Failed to sync job %s to DB: %s", job_id, exc)


def _get_job_record(job_id: str, *, prune: bool = True) -> dict[str, Any] | None:
    """Look up a job from in-memory store (after optional TTL prune) or fallback to persisted DB."""
    if prune:
        prune_jobs_store()
    with _JOBS_LOCK:
        rec = _JOBS_STORE.get(job_id)
        if rec is not None:
            meta = wapor_db.extract_job_metadata(rec["job_type"], rec.get("params") or {}, rec.get("result"))
            return {**rec, "metadata": meta}
    try:
        with wapor_db.get_db_session() as session:
            row = session.get(wapor_db.AnalysisJob, job_id)
            if row is None:
                return None
            return {
                "job_id": row.job_id,
                "batch_id": row.batch_id,
                "area_id": row.area_id,
                "area_name": row.area_name,
                "job_type": row.job_type,
                "user_prompt": row.user_prompt,
                "mcp_tool_name": row.mcp_tool_name,
                "status": row.status,
                "created_at_utc": wapor_db._fmt_dt(row.created_at),
                "created_at_ts": row.created_at_ts,
                "completed_at_utc": wapor_db._fmt_dt(row.completed_at),
                "completed_at_ts": row.completed_at_ts,
                "params": row.params_json or {},
                "steps": list(row.steps_json or []),
                "error": row.error,
                "result": row.result_json,
                "metadata": {
                    "dataset": row.dataset,
                    "period_start": row.period_start,
                    "period_end": row.period_end,
                    "source_variables": list(row.source_variables_json or []),
                    "formula": row.formula,
                    "is_derived": bool(row.is_derived),
                    "unit": row.unit,
                },
            }
    except Exception as exc:
        logger.warning("Failed to query job %s from DB: %s", job_id, exc)
        return None


def _append_job_step(job_id: str, message: str) -> None:
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _JOBS_LOCK:
        job = _JOBS_STORE.get(job_id)
        if job is not None:
            job["steps"].append({"step": len(job["steps"]) + 1, "timestamp_utc": now_utc, "message": message})
    _sync_job_to_db(job_id)


def _execute_job_worker(job_id: str, job_type: str, params: dict[str, Any]) -> None:
    with _JOBS_LOCK:
        if job_id not in _JOBS_STORE:
            return
        _JOBS_STORE[job_id]["status"] = "running"
    _append_job_step(job_id, f"Started job '{job_type}'.")

    client = get_api_client()
    try:
        if "region" in params and params["region"] is not None:
            params = {**params, "region": _reject_file_path_region(params["region"])}

        if job_type == "timeseries":
            _append_job_step(job_id, f"Fetching raw WaPOR v3 time series for {params.get('variable')}...")
            res = client.get_timeseries(
                region=params["region"],
                variable=params["variable"],
                start=params["start"],
                end=params["end"],
                stat=params.get("stat", "mean"),
                l3_region=params.get("l3_region"),
                convert_dekad_to_total=bool(params.get("convert_dekad_to_total", False)),
                allow_file_paths=False,
            )
        elif job_type == "area_summary":
            _append_job_step(job_id, f"Computing raw WaPOR v3 area summary for {params.get('variable')}...")
            res = client.get_area_summary(
                region=params["region"],
                variable=params["variable"],
                start=params["start"],
                end=params["end"],
                l3_region=params.get("l3_region"),
                allow_file_paths=False,
            )
        elif job_type == "recommend":
            _append_job_step(job_id, "Querying live WaPOR v2/v3 catalogs and evaluating area coverage...")
            res = client.recommend_for_area(
                region=params["region"],
                start=params.get("start"),
                end=params.get("end"),
                allow_file_paths=False,
            )
        elif job_type == "derived":
            res = run_derived_indicators_analysis(
                client,
                region=params["region"],
                indicator_id=params.get("indicator_id", "T_OVER_AETI"),
                level=params.get("level", "L3"),
                frequency=params.get("frequency", "D"),
                start=params["start"],
                end=params["end"],
                l3_region=params.get("l3_region"),
                allow_file_paths=False,
                step_logger=lambda msg: _append_job_step(job_id, msg),
            )
        elif job_type == "custom_formula":
            res = compute_custom_formula(
                client,
                region=params["region"],
                formula=str(params["formula"]),
                aliases=params.get("aliases"),
                level=params.get("level", "L3"),
                frequency=params.get("frequency", "D"),
                start=params["start"],
                end=params["end"],
                l3_region=params.get("l3_region"),
                mask_rules=params.get("mask_rules"),
                mode=params.get("mode", "timeseries"),
                allow_file_paths=False,
                step_logger=lambda msg: _append_job_step(job_id, msg),
            )
        elif job_type == "raster_stats":
            res = compute_raster_statistics(
                client,
                region=params["region"],
                variable=params.get("variable", "L3-AETI-D"),
                start=params["start"],
                end=params["end"],
                stat=params.get("stat", "mean"),
                mode=params.get("mode", "per_pixel"),
                period_group=params.get("period_group", "dekad"),
                period_filter=params.get("period_filter"),
                l3_region=params.get("l3_region"),
                allow_file_paths=False,
                step_logger=lambda msg: _append_job_step(job_id, msg),
            )
        elif job_type == "pixel_inspect":
            res = inspect_field_pixels(
                client,
                region=params["region"],
                variable=params.get("variable", "L3-AETI-D"),
                start=params["start"],
                end=params["end"],
                pixel_ids=params.get("pixel_ids"),
                lon=params.get("lon"),
                lat=params.get("lat"),
                extra_variables=params.get("extra_variables"),
                month_filter=params.get("month_filter"),
                l3_region=params.get("l3_region"),
                allow_file_paths=False,
                step_logger=lambda msg: _append_job_step(job_id, msg),
            )
        elif job_type == "pixel_nl_query":
            res = query_field_pixels_nl(
                client,
                region=params["region"],
                variable=params.get("variable", "L3-AETI-D"),
                start=params["start"],
                end=params["end"],
                query_kind=params.get("query_kind", "highest"),
                metric=params.get("metric", "mean"),
                mode=params.get("mode", "whole_selected_period"),
                range_min=params.get("range_min"),
                range_max=params.get("range_max"),
                field_name=params.get("field_name"),
                min_valid_timesteps=params.get("min_valid_timesteps"),
                overrides_applied=params.get("overrides_applied"),
                l3_region=params.get("l3_region"),
                allow_file_paths=False,
                step_logger=lambda msg: _append_job_step(job_id, msg),
            )
        elif job_type == "crop_phenology":
            res = run_field_crop_phenology_analysis(
                client,
                region=params["region"],
                start=params["start"],
                end=params["end"],
                level=params.get("level", "L3"),
                field_name=params.get("field_name"),
                l3_region=params.get("l3_region"),
                include_kc_ret_check=bool(params.get("include_kc_ret_check", False)),
                kc_ret_crop_id=params.get("kc_ret_crop_id"),
                allow_file_paths=False,
                step_logger=lambda msg: _append_job_step(job_id, msg),
            )
            fkey = params.get("field_key")
            if fkey:
                res["confirmed_crop"] = wapor_db.get_field_crop_confirmation(str(fkey))
        elif job_type == "chart_all_pixels":
            res = chart_all_field_pixels(
                client,
                region=params["region"],
                variable=params.get("variable", "L3-AETI-D"),
                start=params["start"],
                end=params["end"],
                display_mode=params.get("display_mode", "auto"),
                page=int(params.get("page", 1)),
                page_size=int(params.get("page_size", 25)),
                max_lines=int(params.get("max_lines", 25)),
                selected_pixel_ids=params.get("selected_pixel_ids"),
                l3_region=params.get("l3_region"),
                allow_file_paths=False,
                step_logger=lambda msg: _append_job_step(job_id, msg),
            )
        elif job_type == "weakpoints":
            res = run_spatial_weakpoints_analysis(
                client,
                region=params["region"],
                variable=params.get("variable", "L3-AETI-D"),
                start=params["start"],
                end=params["end"],
                l3_region=params.get("l3_region"),
                inward_buffer_m=params.get("inward_buffer_m"),
                include_t_fraction=bool(params.get("include_t_fraction", True)),
                allow_file_paths=False,
                step_logger=lambda msg: _append_job_step(job_id, msg),
            )
        elif job_type == "growth_stages":
            res = run_growth_stage_analysis(
                client,
                region=params["region"],
                level=params.get("level", "L3"),
                start=params["start"],
                end=params["end"],
                l3_region=params.get("l3_region"),
                allow_file_paths=False,
                step_logger=lambda msg: _append_job_step(job_id, msg),
            )
        elif job_type == "magic_select":
            _append_job_step(job_id, f"Running pixel-similarity magic selection around ({params.get('lon')}, {params.get('lat')})...")
            res = magic_select_connected_area(
                client,
                lon=float(params["lon"]),
                lat=float(params["lat"]),
                variable=params.get("variable"),
                start=params.get("start", "2024-03-01"),
                end=params.get("end", "2024-04-30"),
                relative_tolerance_pct=params.get("relative_tolerance_pct"),
            )
        elif job_type == "list_variables":
            _append_job_step(job_id, "Listing verified raw FAO WaPOR v3 catalog variables...")
            res = client.list_variables(
                level=params.get("level"),
                frequency=params.get("frequency"),
                search=params.get("search"),
            )
        elif job_type == "list_l3_regions":
            _append_job_step(job_id, "Listing FAO WaPOR v3 20 m Level-3 regions...")
            res = client.list_l3_regions(search=params.get("search"))
        elif job_type == "get_dataset_info":
            var_c = params.get("variable", "L3-AETI-D")
            _append_job_step(job_id, f"Inspecting live FAO GISMGR 2.0 metadata for '{var_c}'...")
            res = client.get_dataset_info(variable=var_c, l3_region=params.get("l3_region"))
        elif job_type == "get_nearby_validation":
            _append_job_step(job_id, "Searching nearest published FAO WaPOR validation studies...")
            res = _get_nearby_validation(
                region=params["region"],
                variable=params.get("variable", "L3-AETI-D"),
                max_distance_km=float(params.get("max_distance_km", 500.0)),
                top_k=int(params.get("top_k", 3)),
                allow_file_paths=False,
            )
        elif job_type == "list_references":
            _append_job_step(job_id, "Loading official FAO reference manifest...")
            res = _list_references()
        elif job_type == "search_references":
            _append_job_step(job_id, f"Searching FAO WaPOR & FAO-56 documentation for '{params.get('query', '')}'...")
            res = _search_references(query=str(params.get("query") or "evapotranspiration"), top_k=int(params.get("top_k", 4)))
        else:
            raise WaPORValidationError(f"Unsupported job_type '{job_type}'.")

        _append_job_step(job_id, "Job completed successfully.")
        now_ts = time.time()
        done_snap: dict[str, Any] | None = None
        with _JOBS_LOCK:
            if job_id in _JOBS_STORE:
                _JOBS_STORE[job_id]["status"] = "completed"
                _JOBS_STORE[job_id]["completed_at_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                _JOBS_STORE[job_id]["completed_at_ts"] = now_ts
                _JOBS_STORE[job_id]["result"] = res
                done_snap = {
                    "job_type": job_type,
                    "status": "completed",
                    "params": params,
                    "steps": list(_JOBS_STORE[job_id]["steps"]),
                    "result": res,
                    "error": None,
                    "completed_at_ts": now_ts,
                }
        _sync_job_to_db(job_id, snapshot=done_snap or {
            "job_type": job_type,
            "status": "completed",
            "params": params,
            "steps": [],
            "result": res,
            "error": None,
            "completed_at_ts": now_ts,
        })
        prune_jobs_store(now_ts=now_ts)
    except FormulaAdviceError as exc:
        advice_json = json.dumps(exc.advice, ensure_ascii=False)
        _append_job_step(job_id, f"Advice ({exc.advice['code']}): {exc.advice['reason']}")
        now_ts = time.time()
        fail_snap: dict[str, Any] | None = None
        with _JOBS_LOCK:
            if job_id in _JOBS_STORE:
                _JOBS_STORE[job_id]["status"] = "failed"
                _JOBS_STORE[job_id]["completed_at_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                _JOBS_STORE[job_id]["completed_at_ts"] = now_ts
                _JOBS_STORE[job_id]["error"] = advice_json
                _JOBS_STORE[job_id]["error_advice"] = exc.advice
                fail_snap = {
                    "job_type": job_type,
                    "status": "failed",
                    "params": params,
                    "steps": list(_JOBS_STORE[job_id]["steps"]),
                    "result": None,
                    "error": advice_json,
                    "completed_at_ts": now_ts,
                }
        _sync_job_to_db(job_id, snapshot=fail_snap or {
            "job_type": job_type,
            "status": "failed",
            "params": params,
            "steps": [],
            "result": None,
            "error": advice_json,
            "completed_at_ts": now_ts,
        })
        prune_jobs_store(now_ts=now_ts)
    except Exception as exc:
        _append_job_step(job_id, f"Job failed: {exc}")
        now_ts = time.time()
        err_snap: dict[str, Any] | None = None
        with _JOBS_LOCK:
            if job_id in _JOBS_STORE:
                _JOBS_STORE[job_id]["status"] = "failed"
                _JOBS_STORE[job_id]["completed_at_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                _JOBS_STORE[job_id]["completed_at_ts"] = now_ts
                _JOBS_STORE[job_id]["error"] = str(exc)
                err_snap = {
                    "job_type": job_type,
                    "status": "failed",
                    "params": params,
                    "steps": list(_JOBS_STORE[job_id]["steps"]),
                    "result": None,
                    "error": str(exc),
                    "completed_at_ts": now_ts,
                }
        _sync_job_to_db(job_id, snapshot=err_snap or {
            "job_type": job_type,
            "status": "failed",
            "params": params,
            "steps": [],
            "result": None,
            "error": str(exc),
            "completed_at_ts": now_ts,
        })
        prune_jobs_store(now_ts=now_ts)


def _submit_tracked_job(
    *,
    job_type: str,
    params: dict[str, Any],
    area_id: str | None = None,
    area_name: str | None = None,
    batch_id: str | None = None,
    user_prompt: str | None = None,
    mcp_tool_name: str | None = None,
) -> dict[str, Any]:
    if "region" in params and params["region"] is not None:
        _reject_file_path_region(params["region"])

    job_id = uuid.uuid4().hex[:16]
    now_ts = time.time()
    created_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = {
        "job_id": job_id,
        "batch_id": batch_id,
        "area_id": area_id,
        "area_name": area_name,
        "job_type": job_type,
        "user_prompt": user_prompt,
        "mcp_tool_name": mcp_tool_name,
        "status": "queued",
        "created_at_utc": created_utc,
        "created_at_ts": now_ts,
        "completed_at_utc": None,
        "completed_at_ts": None,
        "params": params,
        "steps": [{"step": 1, "timestamp_utc": created_utc, "message": "Job queued."}],
        "error": None,
        "result": None,
    }
    with _JOBS_LOCK:
        _JOBS_STORE[job_id] = record
        _prune_jobs_store_locked(now_ts=now_ts)
    _persist_new_job_db(record)
    _JOB_EXECUTOR.submit(_execute_job_worker, job_id, job_type, params)
    return {
        "job_id": job_id,
        "batch_id": batch_id,
        "area_id": area_id,
        "area_name": area_name,
        "job_type": job_type,
        "mcp_tool_name": mcp_tool_name,
        "status": "queued",
        "poll_url": f"/jobs/{job_id}",
        "events_sse_url": f"/jobs/{job_id}/events",
        "result_url": f"/jobs/{job_id}/result",
        "map_layer_url": f"/jobs/{job_id}/map-layer",
        "exports": _export_urls_for_job(job_id),
    }


@app.post("/jobs")
def api_create_job(req: JobCreateRequest) -> dict[str, Any]:
    """Create a tracked, DB-persisted analysis job with a real-time step log."""
    params = dict(req.params)
    if req.area_id and "region" not in params:
        with wapor_db.get_db_session() as session:
            area = session.get(wapor_db.StudyArea, req.area_id)
            if area is None:
                raise HTTPException(status_code=404, detail=f"Area '{req.area_id}' not found.")
            params["region"] = area.geometry_geojson
    return _submit_tracked_job(
        job_type=req.job_type,
        params=params,
        area_id=req.area_id,
        user_prompt=req.user_prompt,
        mcp_tool_name=req.mcp_tool_name,
    )


@app.get("/jobs")
def api_list_jobs(
    area_id: str | None = None,
    limit: int = Query(30, ge=1, le=200),
) -> dict[str, Any]:
    """List recent persisted analysis jobs with provenance metadata and export links."""
    prune_jobs_store()
    with wapor_db.get_db_session() as session:
        q = session.query(wapor_db.AnalysisJob).order_by(wapor_db.AnalysisJob.created_at_ts.desc())
        if area_id:
            q = q.filter(wapor_db.AnalysisJob.area_id == area_id)
        rows = q.limit(limit).all()
        items = [{**r.to_status_dict(), "exports": _export_urls_for_job(r.job_id)} for r in rows]
    return {"count": len(items), "jobs": items}


@app.get("/jobs/{job_id}")
def api_get_job_status(job_id: str) -> dict[str, Any]:
    job = _get_job_record(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    return {
        "job_id": job["job_id"],
        "batch_id": job.get("batch_id"),
        "area_id": job.get("area_id"),
        "area_name": job.get("area_name"),
        "job_type": job["job_type"],
        "user_prompt": job.get("user_prompt"),
        "mcp_tool_name": job.get("mcp_tool_name"),
        "status": job["status"],
        "created_at_utc": job["created_at_utc"],
        "completed_at_utc": job["completed_at_utc"],
        "steps": list(job["steps"]),
        "error": job["error"],
        "has_result": job["result"] is not None,
        "metadata": job.get("metadata") or {},
        "exports": _export_urls_for_job(job_id),
    }


@app.get("/jobs/{job_id}/events")
async def api_stream_job_events(job_id: str) -> StreamingResponse:
    """Stream real-time job step logs via Server-Sent Events (SSE)."""
    if _get_job_record(job_id) is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")

    async def _event_generator():
        sent_idx = 0
        while True:
            job = _get_job_record(job_id, prune=False)
            if job is None:
                break
            steps = list(job["steps"])
            status = job["status"]
            error = job["error"]

            while sent_idx < len(steps):
                payload = json.dumps({"type": "step", "job_id": job_id, **steps[sent_idx]})
                yield f"data: {payload}\n\n"
                sent_idx += 1

            if status in ("completed", "failed"):
                final_payload = json.dumps({"type": "done", "job_id": job_id, "status": status, "error": error})
                yield f"data: {final_payload}\n\n"
                break
            await asyncio.sleep(0.1)

    return StreamingResponse(_event_generator(), media_type="text/event-stream")


def _resolve_job_geometry(job: dict[str, Any]) -> Polygon | MultiPolygon | None:
    reg_raw = (job.get("params") or {}).get("region")
    if reg_raw is not None:
        try:
            geom, _, _, _, _ = _normalize_polygon_geojson(reg_raw)
            return geom
        except WaPORValidationError:
            pass
    area_id = job.get("area_id")
    if area_id:
        with wapor_db.get_db_session() as session:
            area = session.get(wapor_db.StudyArea, area_id)
            if area is not None and isinstance(area.geometry_geojson, dict):
                try:
                    g = shape(area.geometry_geojson)
                    if isinstance(g, (Polygon, MultiPolygon)) and not g.is_empty:
                        return g
                except (ValueError, TypeError, KeyError, ShapelyError):
                    pass
    return None


@app.get("/jobs/{job_id}/map-layer")
def api_get_job_map_layer(
    job_id: str,
    band_index: int | None = Query(None, ge=1, description="Optional 1-based band index for multiband stats rasters"),
) -> dict[str, Any]:
    """Return rendered EPSG:4326 PNG raster overlay, legend, and vector overlays for the map."""
    job = _get_job_record(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    if job["status"] == "failed":
        raise HTTPException(status_code=422, detail=f"Job '{job_id}' failed: {job['error']}")
    if job["status"] != "completed" or job["result"] is None:
        raise HTTPException(status_code=409, detail=f"Job '{job_id}' is still '{job['status']}'.")
    geom = _resolve_job_geometry(job)
    job_eff = dict(job)
    if band_index is not None:
        job_eff["params"] = {**(job.get("params") or {}), "_band_index": band_index}
    return wapor_exports.build_job_map_layer(get_api_client(), job_eff, job["result"], geometry_wgs84=geom)


@app.get("/jobs/{job_id}/result")
def api_get_job_result(
    job_id: str,
    format: Literal["json", "csv", "geojson", "shapefile", "geotiff", "xlsx"] = Query("json"),
) -> Response:
    """Download completed job result as JSON, CSV, GeoJSON, Shapefile (.zip), GeoTIFF, or Excel (.xlsx)."""
    job = _get_job_record(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    status = job["status"]
    err = job["error"]
    res = job["result"]

    if status == "failed":
        raise HTTPException(status_code=422, detail=f"Job '{job_id}' failed: {err}")
    if status != "completed" or res is None:
        raise HTTPException(status_code=409, detail=f"Job '{job_id}' is still '{status}'.")

    if format == "json":
        return JSONResponse(content=res)

    if format == "csv":
        if "data" in res and isinstance(res["data"], list):
            df = pd.DataFrame(res["data"])
        elif res.get("mode") == "whole_selected_period" and isinstance(res.get("summary"), dict):
            df = pd.DataFrame([res["summary"]])
        elif "period_series" in res and isinstance(res["period_series"], list) and res["period_series"]:
            df = pd.DataFrame(res["period_series"])
        elif "aggregate_envelope" in res and isinstance(res["aggregate_envelope"], list):
            df = pd.DataFrame(res["aggregate_envelope"])
        elif "matched_pixels" in res and isinstance(res["matched_pixels"], list) and res["matched_pixels"]:
            df = pd.DataFrame(res["matched_pixels"])
        elif "pixels" in res and isinstance(res["pixels"], list) and res["pixels"] and isinstance(res["pixels"][0].get("timeseries"), list):
            flat_px = []
            for p in res["pixels"]:
                for t in p.get("timeseries") or []:
                    flat_px.append({"pixel_id": p["pixel_id"], "row": p["row"], "col": p["col"], **t})
            df = pd.DataFrame(flat_px)
        elif "timeseries" in res and isinstance(res["timeseries"], list):
            df = pd.DataFrame(res["timeseries"])
        elif "phases" in res and isinstance(res["phases"], list):
            df = pd.DataFrame(res["phases"])
        elif "direct_variables" in res and isinstance(res["direct_variables"], list):
            df = pd.DataFrame(res["direct_variables"])
        else:
            df = pd.DataFrame([res])
        csv_bytes = df.to_csv(index=False).encode("utf-8")
        return Response(
            content=csv_bytes,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="wapor_{job_id}.csv"'},
        )

    geom = _resolve_job_geometry(job)

    if format == "geojson":
        try:
            fc = wapor_exports.export_job_geojson(job, res, geometry_wgs84=geom)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=json.dumps(fc, indent=2, ensure_ascii=False).encode("utf-8"),
            media_type="application/geo+json",
            headers={"Content-Disposition": f'attachment; filename="wapor_{job_id}.geojson"'},
        )

    if format == "shapefile":
        try:
            zip_bytes = wapor_exports.export_job_shapefile_zip(job, res, geometry_wgs84=geom)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="wapor_{job_id}_shapefile.zip"'},
        )

    if format == "xlsx":
        xlsx_bytes = wapor_exports.export_job_xlsx(job, res)
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="wapor_{job_id}.xlsx"'},
        )

    # format == "geotiff"
    try:
        tif_bytes, filename = wapor_exports.export_job_geotiff(get_api_client(), job, res, geometry_wgs84=geom)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=tif_bytes,
        media_type="image/tiff",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _export_urls_for_batch(batch_id: str) -> dict[str, str]:
    return {
        "geojson": f"/batches/{batch_id}/export?format=geojson",
        "geotiff": f"/batches/{batch_id}/export?format=geotiff",
        "xlsx": f"/batches/{batch_id}/export?format=xlsx",
    }


def _collect_batch_entries(batch_id: str) -> list[dict[str, Any]]:
    """Collect all child job records + resolved geometries belonging to `batch_id`."""
    prune_jobs_store()
    by_id: dict[str, dict[str, Any]] = {}
    with _JOBS_LOCK:
        for jid, rec in _JOBS_STORE.items():
            if rec.get("batch_id") == batch_id:
                meta = wapor_db.extract_job_metadata(rec["job_type"], rec.get("params") or {}, rec.get("result"))
                by_id[jid] = {**rec, "metadata": meta}

    try:
        with wapor_db.get_db_session() as session:
            rows = (
                session.query(wapor_db.AnalysisJob)
                .filter(wapor_db.AnalysisJob.batch_id == batch_id)
                .order_by(wapor_db.AnalysisJob.created_at_ts.asc())
                .all()
            )
            for row in rows:
                if row.job_id not in by_id:
                    by_id[row.job_id] = {
                        "job_id": row.job_id,
                        "batch_id": row.batch_id,
                        "area_id": row.area_id,
                        "area_name": row.area_name,
                        "job_type": row.job_type,
                        "user_prompt": row.user_prompt,
                        "mcp_tool_name": row.mcp_tool_name,
                        "status": row.status,
                        "created_at_utc": wapor_db._fmt_dt(row.created_at),
                        "created_at_ts": row.created_at_ts,
                        "completed_at_utc": wapor_db._fmt_dt(row.completed_at),
                        "completed_at_ts": row.completed_at_ts,
                        "params": row.params_json or {},
                        "steps": list(row.steps_json or []),
                        "error": row.error,
                        "result": row.result_json,
                        "metadata": {
                            "dataset": row.dataset,
                            "period_start": row.period_start,
                            "period_end": row.period_end,
                            "source_variables": list(row.source_variables_json or []),
                            "formula": row.formula,
                            "is_derived": bool(row.is_derived),
                            "unit": row.unit,
                        },
                    }
    except Exception as exc:
        logger.warning("Failed to query batch %s from DB: %s", batch_id, exc)

    ordered = sorted(by_id.values(), key=lambda r: float(r.get("created_at_ts") or 0.0))
    return [
        {
            "job": job,
            "result": job.get("result"),
            "geometry": _resolve_job_geometry(job),
        }
        for job in ordered
    ]


@app.post("/analyze/batch")
def api_analyze_batch(req: BatchAnalysisRequest) -> dict[str, Any]:
    """Run one analysis (built-in indicator or custom formula) across multiple selected areas — one job per area."""
    job_type = req.job_type
    base_params = dict(req.params)
    mcp_tool_name = req.mcp_tool_name
    user_prompt = req.user_prompt or req.message
    matched_intent: dict[str, Any] | None = None
    correction_note: str | None = None

    if job_type is None:
        if not req.message:
            raise WaPORValidationError("Provide either 'job_type' + 'params' or a chat 'message' to run a batch.")
        routed = wapor_suggestions.analyze_open_chat_message(
            req.message,
            suggestion_id=req.suggestion_id,
            preferred_level=req.level,
            start=req.start,
            end=req.end,
            has_area=True,
        )
        if routed["reply_mode"] in ("direct_reply", "need_area"):
            return {
                "reply_mode": routed["reply_mode"],
                "title": routed.get("title") or "WaPOR Assistant",
                "assistant_message": routed.get("assistant_message") or "",
                "correction_note": routed.get("correction_note"),
                "out_of_scope_id": routed.get("out_of_scope_id"),
                "ui_action": routed.get("ui_action"),
                "matched_intent": routed.get("matched_intent"),
                "suggested_actions": routed.get("suggested_actions") or [],
            }
        matched_intent = routed["intent"]
        correction_note = routed.get("correction_note")
        job_type = matched_intent["job_type"]
        allowed_batch_types = {
            "timeseries",
            "area_summary",
            "recommend",
            "derived",
            "custom_formula",
            "weakpoints",
            "growth_stages",
        }
        if job_type not in allowed_batch_types:
            raise WaPORValidationError(
                f"Chat message resolved to non-spatial tool '{job_type}', which is not a multi-area batch analysis. "
                f"Supported batch analyses: {', '.join(sorted(allowed_batch_types))}."
            )
        base_params = {**matched_intent["params"], **base_params}
        mcp_tool_name = mcp_tool_name or matched_intent["mcp_tool"]

    parsed_preview: dict[str, Any] | None = None
    if job_type == "custom_formula":
        formula_raw = str(base_params.get("formula") or req.message or "").strip()
        if not formula_raw:
            raise FormulaAdviceError(
                "EMPTY_FORMULA",
                "Formula is empty.",
                "Enter a formula using raw WaPOR v3 variables, e.g. 'T / AETI' or 'AETI / RET'.",
            )
        parsed_preview = preview_custom_formula(
            get_api_client(),
            formula=formula_raw,
            aliases=base_params.get("aliases"),
            level=str(base_params.get("level") or req.level or "L3"),
            frequency=str(base_params.get("frequency") or "D"),
        )
        base_params["formula"] = parsed_preview["formula_normalized"]
        base_params["formula_as_typed"] = formula_raw
        base_params.setdefault("level", req.level)
        base_params.setdefault("frequency", "D")
        base_params.setdefault("start", req.start)
        base_params.setdefault("end", req.end)
        base_params.setdefault("mode", "timeseries")
        mcp_tool_name = mcp_tool_name or "compute_custom_formula"
    else:
        base_params.setdefault("start", req.start)
        base_params.setdefault("end", req.end)

    # Resolve & validate every area before spawning jobs
    resolved_areas: list[tuple[str | None, str, list[float] | dict[str, Any]]] = []
    for item in req.areas:
        reg: list[float] | dict[str, Any] | None = None
        if item.region is not None:
            reg = _reject_file_path_region(item.region)
        elif item.area_id:
            with wapor_db.get_db_session() as session:
                area_row = session.get(wapor_db.StudyArea, item.area_id)
                if area_row is None:
                    raise HTTPException(status_code=404, detail=f"Area '{item.area_id}' not found.")
                reg = area_row.geometry_geojson
        if reg is None:
            raise WaPORValidationError(f"Area '{item.name}' must provide either 'region' or a valid saved 'area_id'.")
        resolved_areas.append((item.area_id, item.name.strip(), reg))

    batch_id = uuid.uuid4().hex[:16]
    launched_jobs: list[dict[str, Any]] = []
    for area_id, area_name, reg in resolved_areas:
        per_area_params = {**base_params, "region": reg}
        info = _submit_tracked_job(
            job_type=job_type,
            params=per_area_params,
            area_id=area_id,
            area_name=area_name,
            batch_id=batch_id,
            user_prompt=user_prompt,
            mcp_tool_name=mcp_tool_name,
        )
        launched_jobs.append(info)

    return {
        "reply_mode": "batch",
        "batch_id": batch_id,
        "job_type": job_type,
        "mcp_tool_name": mcp_tool_name,
        "area_count": len(launched_jobs),
        "job_ids": [j["job_id"] for j in launched_jobs],
        "jobs": launched_jobs,
        "poll_url": f"/batches/{batch_id}",
        "exports": _export_urls_for_batch(batch_id),
        "matched_intent": matched_intent,
        "parsed_preview": parsed_preview,
        "correction_note": correction_note,
    }


@app.get("/batches/{batch_id}")
def api_get_batch_status(batch_id: str) -> dict[str, Any]:
    """Aggregate live status, combined comparison table, per-area map URLs, and combined export links for a batch."""
    entries = _collect_batch_entries(batch_id)
    if not entries:
        raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found.")

    statuses = [e["job"]["status"] for e in entries]
    if any(s in ("queued", "running") for s in statuses):
        overall = "running" if any(s == "running" for s in statuses) else "queued"
    elif all(s == "completed" for s in statuses):
        overall = "completed"
    elif all(s == "failed" for s in statuses):
        overall = "failed"
    else:
        overall = "partial"

    summary = wapor_exports.build_batch_comparison_summary(batch_id, entries)
    job_cards = [
        {
            "job_id": e["job"]["job_id"],
            "area_id": e["job"].get("area_id"),
            "area_name": e["job"].get("area_name"),
            "job_type": e["job"]["job_type"],
            "status": e["job"]["status"],
            "error": e["job"].get("error"),
            "has_result": e["job"].get("result") is not None,
            "map_layer_url": f"/jobs/{e['job']['job_id']}/map-layer",
            "exports": _export_urls_for_job(e["job"]["job_id"]),
            "steps": list(e["job"].get("steps") or []),
        }
        for e in entries
    ]
    return {
        "batch_id": batch_id,
        "status": overall,
        "job_type": entries[0]["job"]["job_type"],
        "mcp_tool_name": entries[0]["job"].get("mcp_tool_name"),
        "area_count": len(entries),
        "completed_count": sum(1 for s in statuses if s == "completed"),
        "failed_count": sum(1 for s in statuses if s == "failed"),
        "jobs": job_cards,
        "area_names": summary["area_names"],
        "comparison_rows": summary["comparison_rows"],
        "combined_series": summary["combined_series"],
        "metadata": summary["metadata"],
        "exports": _export_urls_for_batch(batch_id),
    }


@app.get("/batches/{batch_id}/export")
def api_export_batch(
    batch_id: str,
    format: Literal["geojson", "geotiff", "xlsx"] = Query("xlsx"),
) -> Response:
    """Download combined multi-area results for ALL areas in a batch (GeoJSON, GeoTIFF, or Excel)."""
    entries = _collect_batch_entries(batch_id)
    if not entries:
        raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found.")

    if any(e["job"]["status"] in ("queued", "running") for e in entries):
        raise HTTPException(status_code=409, detail=f"Batch '{batch_id}' is still running.")

    completed = [e for e in entries if e["job"]["status"] == "completed" and e["result"] is not None]
    if not completed:
        raise HTTPException(status_code=422, detail=f"Batch '{batch_id}' has no completed jobs to export.")

    if format == "geojson":
        try:
            fc = wapor_exports.export_batch_geojson(batch_id, completed)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=json.dumps(fc, indent=2, ensure_ascii=False).encode("utf-8"),
            media_type="application/geo+json",
            headers={"Content-Disposition": f'attachment; filename="wapor_batch_{batch_id}.geojson"'},
        )

    if format == "xlsx":
        xlsx_bytes = wapor_exports.export_batch_xlsx(batch_id, entries)
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="wapor_batch_{batch_id}.xlsx"'},
        )

    # format == "geotiff"
    try:
        raw_bytes, media_type, fname = wapor_exports.export_batch_geotiff(get_api_client(), batch_id, completed)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=raw_bytes,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.post("/chat")
def api_chat(req: ChatRequest) -> dict[str, Any]:
    """Open interactive chat endpoint: answers questions, corrects typos & out-of-scope requests,
    guides missing-area steps, persists messages, and launches tracked MCP-backed jobs."""
    area_id = req.area_id
    resolved_region: list[float] | dict[str, Any] | None = None
    resolved_field_name: str | None = req.field_name
    resolved_field_key: str | None = req.field_key or area_id
    if req.region is not None:
        resolved_region = _reject_file_path_region(req.region)
    elif area_id:
        with wapor_db.get_db_session() as session:
            area = session.get(wapor_db.StudyArea, area_id)
            if area is None:
                raise HTTPException(status_code=404, detail=f"Saved study area '{area_id}' not found.")
            resolved_region = area.geometry_geojson
            if not resolved_field_name:
                resolved_field_name = area.name

    routed = wapor_suggestions.analyze_open_chat_message(
        req.message,
        suggestion_id=req.suggestion_id,
        preferred_level=req.level,
        start=req.start,
        end=req.end,
        has_area=(resolved_region is not None),
        active_variable=req.active_variable,
        active_stat=req.active_stat,
        active_mode=req.active_mode,
        field_key=resolved_field_key,
        field_name=resolved_field_name,
        loaded_variables=req.loaded_variables,
    )

    now = datetime.now(timezone.utc)
    user_msg_id = uuid.uuid4().hex[:16]
    asst_msg_id = uuid.uuid4().hex[:16]

    # Direct conversational reply, out-of-scope correction, or missing-area guidance (no failed job!)
    if routed["reply_mode"] in ("direct_reply", "need_area"):
        asst_text = str(routed.get("assistant_message") or "")
        try:
            with wapor_db.get_db_session() as session:
                valid_area_id = area_id if (area_id and session.get(wapor_db.StudyArea, area_id) is not None) else None
                session.add(
                    wapor_db.ChatMessage(
                        id=user_msg_id,
                        session_id=req.session_id,
                        area_id=valid_area_id,
                        job_id=None,
                        role="user",
                        content=req.message.strip(),
                        metadata_json={"suggestion_id": req.suggestion_id, "reply_mode": routed["reply_mode"]},
                        created_at=now,
                    )
                )
                session.add(
                    wapor_db.ChatMessage(
                        id=asst_msg_id,
                        session_id=req.session_id,
                        area_id=valid_area_id,
                        job_id=None,
                        role="assistant",
                        content=asst_text,
                        metadata_json={
                            "reply_mode": routed["reply_mode"],
                            "title": routed.get("title"),
                            "out_of_scope_id": routed.get("out_of_scope_id"),
                            "correction_note": routed.get("correction_note"),
                        },
                        created_at=now,
                    )
                )
        except Exception as exc:
            logger.warning("Failed to persist direct chat messages: %s", exc)

        return {
            "reply_mode": routed["reply_mode"],
            "title": routed.get("title") or "WaPOR Assistant",
            "evidence_type": routed.get("evidence_type") or "WaPOR observation",
            "clarifying_question": bool(routed.get("clarifying_question", False)),
            "no_verified_ranges": bool(routed.get("no_verified_ranges", False)),
            "crop_id": routed.get("crop_id"),
            "sources": routed.get("sources") or [],
            "user_message_id": user_msg_id,
            "assistant_message_id": asst_msg_id,
            "assistant_message": asst_text,
            "correction_note": routed.get("correction_note"),
            "out_of_scope_id": routed.get("out_of_scope_id"),
            "ui_action": routed.get("ui_action"),
            "matched_intent": routed.get("matched_intent"),
            "equation_info": routed.get("equation_info"),
            "suggested_actions": routed.get("suggested_actions") or [],
        }

    intent = routed["intent"]
    correction_note = routed.get("correction_note")

    params = dict(intent["params"])
    if intent["job_type"] in ("pixel_nl_query", "crop_phenology"):
        if resolved_field_name and not params.get("field_name"):
            params["field_name"] = resolved_field_name
        if intent["job_type"] == "crop_phenology" and resolved_field_key and not params.get("field_key"):
            params["field_key"] = resolved_field_key
    if intent["job_type"] == "custom_formula":
        formula_preview = preview_custom_formula(
            get_api_client(),
            formula=str(params.get("formula") or req.message),
            aliases=params.get("aliases"),
            level=str(params.get("level") or req.level or "L3"),
            frequency=str(params.get("frequency") or "D"),
        )
        params["formula"] = formula_preview["formula_normalized"]
        params["formula_as_typed"] = formula_preview["formula_as_typed"]
        intent["source_variables"] = formula_preview["source_variables"]
        intent["formula"] = formula_preview["formula_normalized"]
    if resolved_region is not None and intent["requires_area"]:
        params["region"] = resolved_region

    job_info = _submit_tracked_job(
        job_type=intent["job_type"],
        params=params,
        area_id=area_id,
        user_prompt=req.message.strip(),
        mcp_tool_name=intent["mcp_tool"],
    )

    corr_prefix = f"*{correction_note}* — " if correction_note else ""
    assistant_intro = (
        f"{corr_prefix}Running **{intent['label']}** via MCP tool `{intent['mcp_tool']}`. "
        f"{intent['one_line_explanation']}"
    )
    try:
        with wapor_db.get_db_session() as session:
            valid_area_id = area_id if (area_id and session.get(wapor_db.StudyArea, area_id) is not None) else None
            session.add(
                wapor_db.ChatMessage(
                    id=user_msg_id,
                    session_id=req.session_id,
                    area_id=valid_area_id,
                    job_id=job_info["job_id"],
                    role="user",
                    content=req.message.strip(),
                    metadata_json={"suggestion_id": req.suggestion_id},
                    created_at=now,
                )
            )
            session.add(
                wapor_db.ChatMessage(
                    id=asst_msg_id,
                    session_id=req.session_id,
                    area_id=valid_area_id,
                    job_id=job_info["job_id"],
                    role="assistant",
                    content=assistant_intro,
                    metadata_json={
                        "mcp_tool": intent["mcp_tool"],
                        "job_type": intent["job_type"],
                        "is_derived": intent["is_derived"],
                        "source_variables": intent["source_variables"],
                        "formula": intent["formula"],
                        "correction_note": correction_note,
                    },
                    created_at=now,
                )
            )
    except Exception as exc:
        logger.warning("Failed to persist chat messages for job %s: %s", job_info["job_id"], exc)

    return {
        "reply_mode": "job",
        "user_message_id": user_msg_id,
        "assistant_message_id": asst_msg_id,
        "assistant_message": assistant_intro,
        "correction_note": correction_note,
        "matched_intent": intent,
        **job_info,
    }


@app.get("/chat/history")
def api_chat_history(
    session_id: str = Query("default"),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    """Return persisted chat messages for a session."""
    with wapor_db.get_db_session() as session:
        rows = (
            session.query(wapor_db.ChatMessage)
            .filter(wapor_db.ChatMessage.session_id == session_id)
            .order_by(wapor_db.ChatMessage.created_at.asc())
            .limit(limit)
            .all()
        )
        items = [r.to_dict() for r in rows]
    return {"session_id": session_id, "count": len(items), "messages": items}


# ---------------------------------------------------------------------------
# CLI Entrypoint (127.0.0.1 default; token required otherwise)
# ---------------------------------------------------------------------------


def _is_loopback(host: str) -> bool:
    return host.strip().lower() in ("127.0.0.1", "localhost", "::1")


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Run the FAO WaPOR v3 FastAPI Backend.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080).")
    parser.add_argument(
        "--api-token",
        default=None,
        help="Bearer API token (required when --host is not 127.0.0.1/localhost; or set WAPOR_API_TOKEN).",
    )
    args = parser.parse_args(argv)

    if args.api_token:
        os.environ["WAPOR_API_TOKEN"] = args.api_token.strip()

    token = os.environ.get("WAPOR_API_TOKEN", "").strip()
    if not _is_loopback(args.host) and not token:
        raise SystemExit(
            f"Security error: binding FastAPI server to non-loopback host '{args.host}' requires "
            "an API token. Pass --api-token <TOKEN> or set environment variable WAPOR_API_TOKEN."
        )

    tls_info = get_effective_tls_ca_info()
    print(
        f"[WaPOR TLS] verify=ON | effective_ca_bundle={tls_info.get('effective_ca_bundle')} "
        f"| origin={tls_info.get('source_origin')} | remediation={tls_info.get('remediation')}"
    )
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
