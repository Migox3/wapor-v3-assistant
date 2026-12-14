"""Automated tests for TLS CA Windows non-ASCII fix, masked per-pixel/per-period statistics engine,
deterministic stable pixel IDs & inspector, chart-all-pixels, context suggestions, and Field View."""

from __future__ import annotations

import ast
import io
import json
import os
from pathlib import Path
import shutil

import certifi
from fastapi.testclient import TestClient
import numpy as np
from openpyxl import load_workbook
import pytest
import rasterio
from rasterio.transform import Affine
from shapely.geometry import box, mapping

import api as wapor_api
import db as wapor_db
from wapor_client import WaPORClient, _configure_tls_ca_bundle, get_effective_tls_ca_info
from wapor_core.statistics import (
    build_study_area_pixel_grid,
    chart_all_field_pixels,
    compute_masked_cube_stats,
    compute_raster_statistics,
    inspect_field_pixels,
)
from weakpoints import CachedRasterStack, load_cached_raster_stack

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_synthetic_cached_stack(
    cache_dir: Path,
    *,
    cache_key: str,
    variable: str,
    cube_raw_int16: np.ndarray,
    transform: Affine,
    crs: str,
    bands: list[dict],
    bbox_wgs84: list[float],
    scale: float = 0.1,
    nodata: float = -9999.0,
    l3_region: str | None = "TEST",
) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    tif_path = cache_dir / f"{cache_key}.tif"
    meta_path = cache_dir / f"{cache_key}.meta.json"
    t_len, h, w = cube_raw_int16.shape
    with rasterio.open(
        tif_path,
        "w",
        driver="GTiff",
        height=h,
        width=w,
        count=t_len,
        dtype="int16",
        crs=crs,
        transform=transform,
        nodata=nodata,
    ) as dst:
        dst.scales = tuple([scale] * t_len)
        dst.offsets = tuple([0.0] * t_len)
        for i in range(t_len):
            dst.write(cube_raw_int16[i].astype(np.int16), i + 1)

    meta_path.write_text(
        json.dumps(
            {
                "cache_key": cache_key,
                "variable": variable,
                "l3_region_used": l3_region,
                "requested_period": {
                    "start": bands[0]["start_date"],
                    "end": bands[-1]["end_date"],
                },
                "bbox_wgs84": bbox_wgs84,
                "download_date": "2026-12-14T10:00:00Z",
                "bands": bands,
            }
        ),
        encoding="utf-8",
    )
    return tif_path


@pytest.fixture()
def isolated_stats_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_url = f"sqlite:///{(tmp_path / 'stats_test.db').as_posix()}"
    monkeypatch.setenv("WAPOR_DATABASE_URL", db_url)
    monkeypatch.delenv("WAPOR_API_TOKEN", raising=False)
    wapor_db.reset_db_engine(db_url)
    with wapor_api._JOBS_LOCK:
        wapor_api._JOBS_STORE.clear()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    client_obj = WaPORClient(cache_dir=cache_dir, allow_file_paths=False)
    wapor_api.set_api_client(client_obj)
    try:
        yield TestClient(wapor_api.app), client_obj, cache_dir
    finally:
        wapor_api.set_api_client(None)
        if wapor_db._ENGINE is not None:
            wapor_db._ENGINE.dispose()


# ---------------------------------------------------------------------------
# 1. TLS CA Bundle Non-ASCII & Stale Path Protection (TLS Verify Strictly ON)
# ---------------------------------------------------------------------------


def test_tls_ca_bundle_handles_non_ascii_and_stale_paths_with_verify_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_stats_api
) -> None:
    """Verify non-ASCII Windows CA paths and stale env paths remediate cleanly with TLS verify ON."""
    test_client, _, _ = isolated_stats_api
    arabic_dir = tmp_path / "Amal" / "اختبار_عربي" / "مشروع"
    arabic_dir.mkdir(parents=True, exist_ok=True)
    arabic_ca = arabic_dir / "cacert.pem"
    shutil.copy2(certifi.where(), arabic_ca)

    for k in ("GDAL_HTTP_CAINFO", "CURL_CA_BUNDLE", "GDAL_CURL_CA_BUNDLE", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GDAL_CURL_CA_BUNDLE", str(arabic_ca))
    monkeypatch.setenv("CURL_CA_BUNDLE", str(arabic_ca))

    info = _configure_tls_ca_bundle(sync_gdal=True)
    assert info["tls_verification_enabled"] is True
    assert info["effective_exists"] is True
    assert os.environ.get("GDAL_HTTP_UNSAFESSL") in (None, "", "NO")
    if os.name == "nt":
        assert info["effective_is_ascii"] is True
        assert info["remediation"] in ("staged_ascii_copy", "windows_8dot3_short_path")
        assert Path(info["effective_ca_bundle"]).read_bytes() == Path(certifi.where()).read_bytes()

    # Stale nonexistent env var path must be replaced with valid certifi bundle
    stale_path = str(tmp_path / "deleted_old_venv" / "cacert.pem")
    for k in ("GDAL_HTTP_CAINFO", "CURL_CA_BUNDLE", "GDAL_CURL_CA_BUNDLE", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        monkeypatch.setenv(k, stale_path)
    info_stale = _configure_tls_ca_bundle(sync_gdal=True)
    assert info_stale["tls_verification_enabled"] is True
    assert info_stale["effective_exists"] is True
    assert len(info_stale["stale_env_vars_replaced"]) >= 1
    assert info_stale["source_origin"] == "certifi"

    # /health reports runtime TLS CA diagnostic info
    r_health = test_client.get("/health")
    assert r_health.status_code == 200
    h = r_health.json()
    assert h["tls_ca"]["tls_verification_enabled"] is True
    assert h["tls_ca"]["effective_exists"] is True
    assert get_effective_tls_ca_info()["tls_verification_enabled"] is True


# ---------------------------------------------------------------------------
# 2. Masked Statistics Engine: Known Small Raster, NoData Exclusion & Units
# ---------------------------------------------------------------------------


def test_masked_stats_exact_math_nodata_exclusion_and_unit_correct_cumulative(
    tmp_path: Path,
) -> None:
    """Verify exact max/mean/min/sum & unit-correct cumulative_total with NoData & outside-polygon masking."""
    # Brand-new polygon in Northern Morocco (NOT a Pivot area): covers middle 2x2 cells of a 4x4 grid
    # 4x4 grid: lon [-5.500, -5.496], lat [35.100, 35.104], pixel size = 0.001 deg
    tf = Affine(0.001, 0.0, -5.500, 0.0, -0.001, 35.104)
    # Study area strictly inside rows 1..2, cols 1..2 (centers at -5.4985..-5.4975, 35.1015..35.1025)
    study_poly = box(-5.4989, 35.1011, -5.4971, 35.1029)
    bbox = list(study_poly.bounds)

    # 3 dekads: 10d, 10d, 11d (total 31 days) in mm/day (scale=0.1 -> int16 raw = value * 10)
    # Outside cells get huge sentinel 999 (99.9 mm/day) to prove strict study-area masking!
    cube_int = np.full((3, 4, 4), 999, dtype=np.int16)
    # Inside 2x2 cells:
    #   (r=1,c=1) Pixel #1: [2.0, 4.0, 6.0] -> mean=4.0, min=2.0, max=6.0, raw_sum=12.0, cum=2*10+4*10+6*11 = 126.0 mm
    #   (r=1,c=2) Pixel #2: [1.0, NoData, 5.0] -> mean=3.0 (NOT 2.0!), min=1.0, max=5.0, raw_sum=6.0, cum=1*10+5*11 = 65.0 mm
    #   (r=2,c=1) Pixel #3: [NoData, NoData, NoData] -> 100% NoData! Must stay NaN (NEVER 0.0!)
    #   (r=2,c=2) Pixel #4: [3.0, 3.0, 3.0] -> mean=3.0, min=3.0, max=3.0, raw_sum=9.0, cum=3*31 = 93.0 mm
    cube_int[:, 1, 1] = [20, 40, 60]
    cube_int[:, 1, 2] = [10, -9999, 50]
    cube_int[:, 2, 1] = [-9999, -9999, -9999]
    cube_int[:, 2, 2] = [30, 30, 30]

    bands = [
        {"start_date": "2025-05-01", "end_date": "2025-05-10", "number_of_days": 10},
        {"start_date": "2025-05-11", "end_date": "2025-05-20", "number_of_days": 10},
        {"start_date": "2025-06-01", "end_date": "2025-06-11", "number_of_days": 11},
    ]
    cache_dir = tmp_path / "stats_exact_cache"
    _seed_synthetic_cached_stack(
        cache_dir,
        cache_key="L3-AETI-D_2025-05-01_2025-06-11_morocco",
        variable="L3-AETI-D",
        cube_raw_int16=cube_int,
        transform=tf,
        crs="EPSG:4326",
        bands=bands,
        bbox_wgs84=bbox,
        scale=0.1,
    )
    client = WaPORClient(cache_dir=cache_dir, allow_file_paths=False)

    # A) Pure array check: verify NoData stays NaN, outside cells excluded
    stk = load_cached_raster_stack("L3-AETI-D", cache_dir=cache_dir, geometry=study_poly, start="2025-05-01", end="2025-06-11")
    grid = build_study_area_pixel_grid(stk, study_poly)
    assert grid["total_study_area_pixels"] == 4
    assert grid["total_valid_pixels"] == 3
    assert grid["nodata_only_pixels"] == 1

    raw_stats = compute_masked_cube_stats(grid["masked_cube"], [10, 10, 11], is_daily_rate=True, inside_mask=grid["inside_mask"])
    px = raw_stats["per_pixel"]
    assert np.isnan(px["mean"][0, 0])  # outside polygon strictly masked
    assert np.isnan(px["sum"][2, 1])   # 100% NoData pixel inside polygon is NaN, NEVER 0.0!
    assert np.isnan(px["cumulative_total"][2, 1])
    assert abs(px["max"][1, 1] - 6.0) < 1e-4
    assert abs(px["mean"][1, 2] - 3.0) < 1e-4  # (1+5)/2 = 3.0, NOT (1+0+5)/3 = 2.0!
    assert abs(px["sum"][1, 1] - 12.0) < 1e-4
    assert abs(px["cumulative_total"][1, 1] - 126.0) < 1e-4
    assert abs(px["cumulative_total"][1, 2] - 65.0) < 1e-4
    assert abs(px["cumulative_total"][2, 2] - 93.0) < 1e-4

    # B) Per-pixel cumulative total vs simple raw sum via compute_raster_statistics
    res_cum = compute_raster_statistics(
        client, region=mapping(study_poly), variable="L3-AETI-D", start="2025-05-01", end="2025-06-11",
        stat="cumulative_total", mode="per_pixel",
    )
    assert res_cum["is_derived"] is True
    assert res_cum["unit"] == "mm"
    assert res_cum["sum_kind"] == "unit_correct_cumulative_total"
    assert res_cum["summary"]["valid_pixel_count"] == 3
    assert res_cum["summary"]["nodata_pixel_count"] == 1
    assert abs(res_cum["summary"]["spatial_min"] - 65.0) < 1e-3
    assert abs(res_cum["summary"]["spatial_max"] - 126.0) < 1e-3
    assert abs(res_cum["summary"]["spatial_mean"] - ((126.0 + 65.0 + 93.0) / 3.0)) < 1e-3
    with rasterio.open(res_cum["raster_path"]) as src:
        assert src.tags()["IS_DERIVED"] == "true"
        arr = src.read(1)
        assert np.isnan(arr[2, 1])
        assert np.isnan(arr[0, 0])
        assert abs(arr[1, 1] - 126.0) < 1e-3

    res_raw_sum = compute_raster_statistics(
        client, region=mapping(study_poly), variable="L3-AETI-D", start="2025-05-01", end="2025-06-11",
        stat="sum", mode="per_pixel",
    )
    assert res_raw_sum["sum_kind"] == "raw_stored_value_sum"
    assert res_raw_sum["unit"] == "mm/day"
    assert abs(res_raw_sum["summary"]["spatial_max"] - 12.0) < 1e-3
    assert abs(res_raw_sum["summary"]["spatial_min"] - 6.0) < 1e-3

    # C) Per-period stats (dekad-by-dekad across valid pixels)
    res_per = compute_raster_statistics(
        client, region=mapping(study_poly), variable="L3-AETI-D", start="2025-05-01", end="2025-06-11",
        stat="mean", mode="per_period", period_group="dekad",
    )
    ps = res_per["period_series"]
    assert len(ps) == 3
    # Dekad 1: valid pixels [2.0, 1.0, 3.0] -> valid=3, nodata=1, mean=2.0, min=1.0, max=3.0, sum=6.0, cum_total=20.0 mm
    assert ps[0]["valid_pixel_count"] == 3 and ps[0]["nodata_pixel_count"] == 1
    assert abs(ps[0]["mean"] - 2.0) < 1e-4 and abs(ps[0]["cumulative_total"] - 20.0) < 1e-4
    # Dekad 2: valid pixels [4.0, 3.0] -> valid=2, nodata=2, mean=3.5, cum_total=35.0 mm
    assert ps[1]["valid_pixel_count"] == 2 and ps[1]["nodata_pixel_count"] == 2
    assert abs(ps[1]["mean"] - 3.5) < 1e-4 and abs(ps[1]["cumulative_total"] - 35.0) < 1e-4
    # Dekad 3 (11 days): valid pixels [6.0, 5.0, 3.0] -> mean=14/3=4.6667, cum_total=14/3*11=51.3333 mm
    assert ps[2]["valid_pixel_count"] == 3 and abs(ps[2]["cumulative_total"] - (14.0 / 3.0 * 11.0)) < 1e-3

    # D) Per-pixel per-period (monthly buckets: May=2 dekads, June=1 dekad)
    res_both = compute_raster_statistics(
        client, region=mapping(study_poly), variable="L3-AETI-D", start="2025-05-01", end="2025-06-11",
        stat="cumulative_total", mode="per_pixel_per_period", period_group="month",
    )
    assert len(res_both["period_buckets"]) == 2
    assert res_both["period_buckets"][0]["bucket_key"] == "2025-05"
    assert res_both["period_buckets"][1]["bucket_key"] == "2025-06"
    with rasterio.open(res_both["raster_path"]) as src:
        assert src.count == 2
        # Band 1 (May): Pixel (1,1)=2*10+4*10=60.0, Pixel (1,2)=1*10=10.0, Pixel (2,2)=3*20=60.0
        b1 = src.read(1)
        assert abs(b1[1, 1] - 60.0) < 1e-3
        assert abs(b1[1, 2] - 10.0) < 1e-3
        assert np.isnan(b1[2, 1])
        # Band 2 (June, 11d): Pixel (1,1)=6*11=66.0, Pixel (1,2)=5*11=55.0
        b2 = src.read(2)
        assert abs(b2[1, 1] - 66.0) < 1e-3
        assert abs(b2[1, 2] - 55.0) < 1e-3


# ---------------------------------------------------------------------------
# 3. Deterministic Stable Pixel IDs Across Dates, Reloads & Restarts
# ---------------------------------------------------------------------------


def test_deterministic_pixel_ids_stable_across_dates_reloads_and_restarts(tmp_path: Path) -> None:
    """Verify pixel #IDs stay identical across different dates, reloads, and extra outer padding."""
    study_poly = box(-5.4989, 35.1011, -5.4971, 35.1029)
    bbox = list(study_poly.bounds)

    # Reload 1: 4x4 grid, Dec 2024 dates
    tf1 = Affine(0.001, 0.0, -5.500, 0.0, -0.001, 35.104)
    c1 = np.full((2, 4, 4), 25, dtype=np.int16)
    c1[0, 1, 1] = 15
    c1[1, 1, 1] = 35
    c1[0, 1, 2] = 42
    c1[1, 1, 2] = 48
    cache1 = tmp_path / "restart_1"
    _seed_synthetic_cached_stack(
        cache1,
        cache_key="L3-AETI-D_2024-12-01_2024-12-20_r1",
        variable="L3-AETI-D",
        cube_raw_int16=c1,
        transform=tf1,
        crs="EPSG:4326",
        bands=[
            {"start_date": "2024-12-01", "end_date": "2024-12-10", "number_of_days": 10},
            {"start_date": "2024-12-11", "end_date": "2024-12-20", "number_of_days": 10},
        ],
        bbox_wgs84=bbox,
    )

    # Reload 2 (new app process / fresh WaPORClient): 6x6 grid with 1 extra outer padded row/col, March 2025 dates
    tf2 = Affine(0.001, 0.0, -5.501, 0.0, -0.001, 35.105)
    c2 = np.full((2, 6, 6), 30, dtype=np.int16)
    c2[0, 2, 2] = 51  # exact same physical cell as (1,1) in grid 1!
    c2[1, 2, 2] = 61
    c2[0, 2, 3] = 72  # exact same physical cell as (1,2) in grid 1!
    c2[1, 2, 3] = 82
    cache2 = tmp_path / "restart_2"
    _seed_synthetic_cached_stack(
        cache2,
        cache_key="L3-AETI-D_2025-03-01_2025-03-20_r2",
        variable="L3-AETI-D",
        cube_raw_int16=c2,
        transform=tf2,
        crs="EPSG:4326",
        bands=[
            {"start_date": "2025-03-01", "end_date": "2025-03-10", "number_of_days": 10},
            {"start_date": "2025-03-11", "end_date": "2025-03-20", "number_of_days": 10},
        ],
        bbox_wgs84=bbox,
    )

    client1 = WaPORClient(cache_dir=cache1, allow_file_paths=False)
    client2 = WaPORClient(cache_dir=cache2, allow_file_paths=False)

    rep1 = inspect_field_pixels(
        client1, region=mapping(study_poly), variable="L3-AETI-D", start="2024-12-01", end="2024-12-20", pixel_ids=[1, 2]
    )
    rep2 = inspect_field_pixels(
        client2, region=mapping(study_poly), variable="L3-AETI-D", start="2025-03-01", end="2025-03-20", pixel_ids=[1, 2]
    )

    # Pixel #1 and Pixel #2 must resolve to the EXACT same (lon, lat) coordinates across reloads & dates!
    assert rep1["pixels"][0]["lon"] == rep2["pixels"][0]["lon"]
    assert rep1["pixels"][0]["lat"] == rep2["pixels"][0]["lat"]
    assert rep1["pixels"][1]["lon"] == rep2["pixels"][1]["lon"]
    assert rep1["pixels"][1]["lat"] == rep2["pixels"][1]["lat"]
    assert rep1["grid_fingerprint"] == rep2["grid_fingerprint"]
    # And values match the respective dates' cells, with period-over-period change computed
    assert rep1["pixels"][0]["timeseries"][0]["value"] == 1.5
    assert rep1["pixels"][0]["timeseries"][1]["delta_prev"] == 2.0
    assert rep2["pixels"][0]["timeseries"][0]["value"] == 5.1
    assert rep2["pixels"][1]["timeseries"][1]["value"] == 8.2

    # Clicking Pixel #2's lon/lat on Reload 2 resolves to deterministic pixel_id == 2
    click_rep = inspect_field_pixels(
        client2,
        region=mapping(study_poly),
        variable="L3-AETI-D",
        start="2025-03-01",
        end="2025-03-20",
        lon=rep1["pixels"][1]["lon"],
        lat=rep1["pixels"][1]["lat"],
    )
    assert click_rep["pixels"][0]["pixel_id"] == 2


# ---------------------------------------------------------------------------
# 4. Chat NLP, Context Suggestions, Chart All Pixels & Field View on New Polygon
# ---------------------------------------------------------------------------


def test_chat_stats_pixel_queries_chart_all_pixels_and_field_view_on_new_polygon(
    isolated_stats_api,
) -> None:
    """Prove natural-language stats, pixel # chat, chart-all-pixels, exports, and Field View work on a brand-new polygon."""
    api, _, cache_dir = isolated_stats_api

    # Brand-new polygon in Kenya (12x12 grid, 10x12 = 120 valid pixels + 10 NoData-only pixels inside polygon!)
    tf = Affine(0.001, 0.0, 36.800, 0.0, -0.001, -1.180)
    study_poly = box(36.8002, -1.1918, 36.8118, -1.1802)  # covers 12x12 = 144 cells -> let's make 130 valid + 14 NoData-only
    bbox = list(study_poly.bounds)
    rng = np.random.default_rng(42)
    cube = rng.integers(15, 65, size=(4, 12, 12), dtype=np.int16)
    # Plant 14 NoData-only pixels inside the study area
    cube[:, 0, 0:10] = -9999
    cube[:, 1, 0:4] = -9999
    bands = [
        {"start_date": "2025-05-01", "end_date": "2025-05-10", "number_of_days": 10},
        {"start_date": "2025-05-11", "end_date": "2025-05-20", "number_of_days": 10},
        {"start_date": "2025-06-01", "end_date": "2025-06-10", "number_of_days": 10},
        {"start_date": "2025-06-11", "end_date": "2025-06-20", "number_of_days": 10},
    ]
    _seed_synthetic_cached_stack(
        cache_dir,
        cache_key="L3-AETI-D_2025-05-01_2025-06-20_kenya",
        variable="L3-AETI-D",
        cube_raw_int16=cube,
        transform=tf,
        crs="EPSG:4326",
        bands=bands,
        bbox_wgs84=bbox,
    )

    # 1. Context-aware autocomplete suggestions surface stats + pixel analyses once area & layer are loaded
    r_sug = api.get("/suggestions", params={"q": "", "level": "L3", "has_area": "true", "loaded_variable": "L3-AETI-D", "limit": 15})
    assert r_sug.status_code == 200
    labels = [s["label"].lower() for s in r_sug.json()["suggestions"]]
    assert any("maximum per pixel" in l for l in labels)
    assert any("cumulative total per pixel" in l for l in labels)
    assert any("average per dekad" in l for l in labels)
    assert any("chart all pixels" in l for l in labels)

    def _run_chat_job(prompt: str) -> tuple[str, dict, dict]:
        r = api.post(
            "/chat",
            json={
                "message": prompt,
                "region": mapping(study_poly),
                "level": "L3",
                "start": "2025-05-01",
                "end": "2025-06-20",
                "active_variable": "L3-AETI-D",
            },
        )
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["reply_mode"] == "job", d
        jid = d["job_id"]
        sse = api.get(f"/jobs/{jid}/events")
        assert '"status": "completed"' in sse.text, sse.text
        res = api.get(f"/jobs/{jid}/result", params={"format": "json"}).json()
        return jid, d, res

    # 2. "show the maximum per pixel for the whole season" -> per_pixel max + map layer + GeoTIFF + Excel
    jid_max, d_max, res_max = _run_chat_job("show the maximum per pixel for the whole season")
    assert d_max["job_type"] == "raster_stats"
    assert res_max["stat"] == "max" and res_max["mode"] == "per_pixel"
    assert res_max["is_derived"] is True
    assert res_max["summary"]["valid_pixel_count"] == 130
    assert res_max["summary"]["nodata_pixel_count"] == 14
    ml_max = api.get(f"/jobs/{jid_max}/map-layer").json()
    assert ml_max["raster_overlay"] is not None
    assert ml_max["raster_overlay"]["is_derived"] is True
    r_tif = api.get(f"/jobs/{jid_max}/result", params={"format": "geotiff"})
    assert r_tif.status_code == 200 and len(r_tif.content) > 200
    r_xlsx = api.get(f"/jobs/{jid_max}/result", params={"format": "xlsx"})
    assert r_xlsx.status_code == 200
    wb = load_workbook(io.BytesIO(r_xlsx.content))
    assert {"Stats_Summary", "Period_Stats", "Metadata"}.issubset(set(wb.sheetnames))

    # 3. "average per dekad across my field" -> per_period mean
    _, d_per, res_per = _run_chat_job("average per dekad across my field")
    assert d_per["job_type"] == "raster_stats"
    assert res_per["stat"] == "mean" and res_per["mode"] == "per_period"
    assert len(res_per["period_series"]) == 4

    # 4. "cumulative total per pixel per month" -> per_pixel_per_period monthly multiband map switcher
    jid_mon, d_mon, res_mon = _run_chat_job("cumulative total per pixel per month")
    assert d_mon["job_type"] == "raster_stats"
    assert res_mon["stat"] == "cumulative_total" and res_mon["mode"] == "per_pixel_per_period"
    assert len(res_mon["period_buckets"]) == 2
    ml_b2 = api.get(f"/jobs/{jid_mon}/map-layer", params={"band_index": 2}).json()
    assert ml_b2["raster_overlay"] is not None and "2025-06" in ml_b2["raster_overlay"]["layer_name"]

    # 5. Pixel # chat queries: NoData pixel #15 honestly reports 0 valid; valid pixels #18 & #20 compare cleanly
    _, d_p15, res_p15 = _run_chat_job("chart pixel 15")
    assert d_p15["job_type"] == "pixel_inspect"
    assert [p["pixel_id"] for p in res_p15["pixels"]] == [15]
    assert res_p15["pixels"][0]["stats"]["valid_timesteps"] == 0
    assert res_p15["pixels"][0]["stats"]["nodata_timesteps"] == 4

    _, d_cmp, res_cmp = _run_chat_job("compare pixel 18 and pixel 20")
    assert d_cmp["job_type"] == "pixel_inspect"
    assert [p["pixel_id"] for p in res_cmp["pixels"]] == [18, 20]
    assert "Mean difference" in res_cmp["conversational_summary"]

    _, d_jun, res_jun = _run_chat_job("what happened at pixel 18 in June")
    assert d_jun["job_type"] == "pixel_inspect"
    assert res_jun["month_filter"] == "June"
    assert len(res_jun["pixels"][0]["timeseries"]) == 2
    assert all(t["month"] == "2025-06" for t in res_jun["pixels"][0]["timeseries"])

    # 6. "Chart all pixels" covers ALL 130 valid pixels with transparent sampling & paging controls
    r_all = api.post(
        "/pixels/chart-all",
        json={
            "region": mapping(study_poly),
            "variable": "L3-AETI-D",
            "start": "2025-05-01",
            "end": "2025-06-20",
            "display_mode": "auto",
            "max_lines": 15,
        },
    )
    assert r_all.status_code == 200
    all_d = r_all.json()
    assert all_d["total_valid_pixels"] == 130
    assert all_d["nodata_only_pixels"] == 14
    assert all_d["displayed_pixel_count"] == 15
    assert all_d["display_mode"] == "sample"
    assert "130" in all_d["sampling_note"] and "15" in all_d["sampling_note"]
    assert all(row["valid_pixel_count"] == 130 for row in all_d["aggregate_envelope"])

    r_page2 = api.post(
        "/pixels/chart-all",
        json={
            "region": mapping(study_poly),
            "variable": "L3-AETI-D",
            "start": "2025-05-01",
            "end": "2025-06-20",
            "display_mode": "page",
            "page": 2,
            "page_size": 20,
        },
    )
    assert r_page2.status_code == 200
    p2 = r_page2.json()
    assert p2["page"] == 2 and p2["displayed_pixel_count"] == 20
    assert p2["total_valid_pixels"] == 130

    # 7. Field-Scoped View page, main app launch button, static JS, AST safety & raw policy audit
    r_fv = api.get("/field-view")
    assert r_fv.status_code == 200
    fv_html = r_fv.text
    for marker in ("Field View", "Stats Engine", "Pixel Inspector", "Chart All Pixels", "Field Chat", "field_view.js"):
        assert marker in fv_html

    r_root = api.get("/")
    assert r_root.status_code == 200
    assert "Open field view" in r_root.text
    assert "pixel_inspector.js" in r_root.text
    assert api.get("/static/pixel_inspector.js").status_code == 200
    assert api.get("/static/field_view.js").status_code == 200

    # Verify zero eval/exec/compile, zero bare/broad except, and zero forbidden post-processed tokens
    stat_src = (REPO_ROOT / "wapor_core" / "statistics.py").read_text(encoding="utf-8")
    tree = ast.parse(stat_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in ("eval", "exec", "compile")
        if isinstance(node, ast.ExceptHandler):
            assert node.type is not None
            if isinstance(node.type, ast.Name):
                assert node.type.id != "Exception"
    for target in (
        REPO_ROOT / "wapor_core" / "statistics.py",
        REPO_ROOT / "Apps" / "web" / "pixel_inspector.js",
        REPO_ROOT / "Apps" / "web" / "field_view.js",
        REPO_ROOT / "Apps" / "web" / "field_view.html",
    ):
        txt = target.read_text(encoding="utf-8")
        for forbidden in ("EXCLUDED_NON_RAW", "aeti_tot_corr", "t_tot_corr", "agbp_kg_ha", "GDAL_HTTP_UNSAFESSL"):
            assert forbidden not in txt, f"Forbidden token {forbidden} in {target.name}"
