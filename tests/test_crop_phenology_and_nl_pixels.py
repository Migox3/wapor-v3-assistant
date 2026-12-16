"""Comprehensive verification tests for all 12 acceptance checks of the WaPOR v3 Assistant extension:

1. TLS certificate handling (verify strictly ON, no UNSAFESSL bypass)
2. Metadata-driven NoData & scale factor (non--9999 NoData read from raster metadata), stable IDs, shared ranking rules
3. English natural-language pixel chat queries (highest/lowest, query-only overrides without mutating UI, ambiguity prompt)
4. Inclusive range highlight command (0.3-0.6 inclusive endpoints, NoData excluded, match count + units)
5. Clickable pixel comparison screen & raised 3D visual-only selected pixel highlight (coordinates unchanged)
6. Selected pixel vs field statistics on exact same scope (percent diff = 'N/A' when field mean is 0)
7. Versioned static data/crop_reference.json (winter wheat + grain maize, citations, qualifiers, no GDD/NPP/AETI ranges)
8. English crop season-length Q&A + offline GIEWS Crop Calendar (covered vs uncovered country)
9. Confirmation-gated crop suggestion (ranking with evidence, skip when inadequate coverage/region, DB persistence)
10. Seasonal AETI accumulation in mm (overlap-day rate*days, NoData gap excluded, partial-season label, no full total)
11. Honest 'no verified transferable ranges in the checked sources' answer + optional Kc x RET (off by default, never classifies)
12. Strict evidence-type labels ('FAO reference', 'WaPOR observation', 'Derived signal') + AST safety check
"""

from __future__ import annotations

import ast
import json
import os
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient
from rasterio.transform import from_origin

import api as wapor_api
import db as wapor_db
from wapor_client import WaPORClient, get_effective_tls_ca_info
from wapor_core import (
    answer_crop_reference_question,
    compare_field_pixels,
    compute_npp_phenology,
    compute_pixel_vs_field_card,
    compute_seasonal_aeti_mm,
    load_crop_calendar,
    load_crop_reference,
    lookup_crop_calendar_for_geometry,
    rank_valid_items,
    run_field_crop_phenology_analysis,
    suggest_crops_from_phenology,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
VALID_EVIDENCE_TYPES = {"FAO reference", "WaPOR observation", "Derived signal"}


# ---------------------------------------------------------------------------
# Synthetic Cached Raster Stack Helpers (Non--9999 Metadata NoData & Scale!)
# ---------------------------------------------------------------------------


def _write_cached_multiband_stack(
    cache_dir: Path,
    *,
    cache_key: str,
    variable: str,
    cube_raw: np.ndarray,
    bands: list[dict[str, Any]],
    origin_lon: float = 35.85,
    origin_lat: float = 33.85,
    px_deg: float = 0.001,
    nodata_val: float | int = 255,
    scale_factor: float = 0.05,
    offset: float = 0.1,
    l3_region: str | None = "BKA",
) -> tuple[Path, dict[str, Any]]:
    """Write a cached multiband GeoTIFF + meta JSON with explicit non--9999 NoData, scale, and offset."""
    arr = np.asarray(cube_raw)
    t_len, h, w = arr.shape
    transform = from_origin(origin_lon, origin_lat, px_deg, px_deg)
    bbox_wgs84 = [origin_lon, origin_lat - h * px_deg, origin_lon + w * px_deg, origin_lat]
    poly = {
        "type": "Polygon",
        "coordinates": [[
            [bbox_wgs84[0], bbox_wgs84[1]],
            [bbox_wgs84[2], bbox_wgs84[1]],
            [bbox_wgs84[2], bbox_wgs84[3]],
            [bbox_wgs84[0], bbox_wgs84[3]],
            [bbox_wgs84[0], bbox_wgs84[1]],
        ]],
    }
    tif_path = cache_dir / f"{cache_key}.tif"
    meta_path = cache_dir / f"{cache_key}.meta.json"
    with rasterio.open(
        tif_path,
        "w",
        driver="GTiff",
        height=h,
        width=w,
        count=t_len,
        dtype=arr.dtype,
        crs="EPSG:4326",
        transform=transform,
        nodata=nodata_val,
    ) as dst:
        dst.scales = tuple([float(scale_factor)] * t_len)
        dst.offsets = tuple([float(offset)] * t_len)
        for i in range(t_len):
            dst.write(arr[i], i + 1)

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
                "download_date": "2026-12-16T10:00:00Z",
                "bands": bands,
            }
        ),
        encoding="utf-8",
    )
    return tif_path, poly


@pytest.fixture()
def isolated_ext_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_url = f"sqlite:///{(tmp_path / 'ext_test.db').as_posix()}"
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


def _wait_for_job(client: TestClient, job_id: str, timeout_s: float = 10.0) -> dict[str, Any]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r = client.get(f"/jobs/{job_id}")
        assert r.status_code == 200
        body = r.json()
        if body["status"] in ("completed", "failed"):
            return body
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not finish within {timeout_s}s")


# ---------------------------------------------------------------------------
# Acceptance Check 1: TLS CA Bundle Verification Strictly ON
# ---------------------------------------------------------------------------


def test_check01_tls_verification_strictly_on_no_bypass():
    info = get_effective_tls_ca_info()
    assert info["tls_verification_enabled"] is True
    assert info["effective_exists"] is True
    assert info["effective_ca_bundle"] and Path(info["effective_ca_bundle"]).is_file()
    assert os.environ.get("GDAL_HTTP_UNSAFESSL", "").upper() != "YES"
    for fname in ("wapor_client.py", "weakpoints.py", "api.py"):
        src = (PROJECT_ROOT / fname).read_text(encoding="utf-8")
        assert "verify=False" not in src
        assert 'GDAL_HTTP_UNSAFESSL"] = "YES"' not in src


# ---------------------------------------------------------------------------
# Acceptance Check 2: Metadata-Driven NoData & Scale, Stable IDs, Shared Ranking
# ---------------------------------------------------------------------------


def test_check02_metadata_nodata_scale_and_shared_ranking(isolated_ext_api):
    """Non--9999 NoData (uint8 255) & custom scale=0.05, offset=0.1 read strictly from raster metadata."""
    _, client_obj, cache_dir = isolated_ext_api
    # 2x3 grid -> 6 pixels:
    #   Pixel #1 (0,0): DN=10 -> 0.1 + 10*0.05 = 0.60 across both dekads
    #   Pixel #2 (0,1): DN=10 -> 0.60 (tied highest with Pixel #1!)
    #   Pixel #3 (0,2): DN=4  -> 0.1 + 4*0.05 = 0.30
    #   Pixel #4 (1,0): DN=7  -> 0.1 + 7*0.05 = 0.45
    #   Pixel #5 (1,1): DN=2  -> 0.1 + 2*0.05 = 0.20 (lowest)
    #   Pixel #6 (1,2): DN=255 -> NoData (MUST be excluded, NEVER treated as 0 or 12.85!)
    dn_grid = np.array([[10, 10, 4], [7, 2, 255]], dtype=np.uint8)
    cube = np.stack([dn_grid, dn_grid], axis=0)
    bands = [
        {"band_index": 1, "start_date": "2024-12-01", "end_date": "2024-12-10", "number_of_days": 10},
        {"band_index": 2, "start_date": "2024-12-11", "end_date": "2024-12-20", "number_of_days": 10},
    ]
    _, poly = _write_cached_multiband_stack(
        cache_dir,
        cache_key="chk02_aeti_meta",
        variable="L3-AETI-D",
        cube_raw=cube,
        bands=bands,
        nodata_val=255,
        scale_factor=0.05,
        offset=0.1,
    )

    cmp1 = compare_field_pixels(client_obj, region=poly, variable="L3-AETI-D", start="2024-12-01", end="2024-12-20", metric="mean")
    cmp2 = compare_field_pixels(client_obj, region=poly, variable="L3-AETI-D", start="2024-12-01", end="2024-12-20", metric="mean")

    # Stable deterministic grid fingerprint & IDs across reloads
    assert cmp1["grid_fingerprint"] == cmp2["grid_fingerprint"]
    assert [p["pixel_id"] for p in cmp1["ranked_pixels"]] == [p["pixel_id"] for p in cmp2["ranked_pixels"]]

    # Pixel #6 (DN=255) excluded via per-layer metadata NoData (never treated as 0 or 12.85!)
    assert cmp1["counts"]["compared_pixel_count"] == 5
    assert cmp1["counts"]["excluded_nodata_count"] == 1
    assert [p["pixel_id"] for p in cmp1["excluded_pixels"]] == [6]

    # Exact metadata-scaled values: 0.60, 0.60, 0.45, 0.30, 0.20 -> mean = 0.43
    assert cmp1["all_pixels_average"] == pytest.approx(0.43, abs=1e-4)
    assert cmp1["highest_is_tied"] is True
    assert sorted(p["pixel_id"] for p in cmp1["highest_pixels"]) == [1, 2]
    assert all(p["rank"] == 1 and p["value"] == pytest.approx(0.6, abs=1e-4) for p in cmp1["highest_pixels"])
    assert [p["pixel_id"] for p in cmp1["lowest_pixels"]] == [5]
    assert cmp1["lowest_pixels"][0]["value"] == pytest.approx(0.2, abs=1e-4)
    assert cmp1["evidence_type"] == "Derived signal"

    # Shared ranking rule unit check (ties share same rank, next rank skips to 1 + count_above)
    ranked_shared = rank_valid_items([
        {"id": "a", "score": 10.0},
        {"id": "b", "score": 10.0},
        {"id": "c", "score": 5.0},
    ], value_key="score", tie_break_key="id")
    assert ranked_shared["highest_is_tied"] is True
    assert [x["rank"] for x in ranked_shared["ranked"]] == [1, 1, 3]


# ---------------------------------------------------------------------------
# Acceptance Checks 3 & 4: Natural-Language Pixel Chat + Inclusive 0.3–0.6 Range
# ---------------------------------------------------------------------------


def test_check03_and_check04_nl_pixel_chat_overrides_ambiguity_and_range(isolated_ext_api):
    """Test Sections 3 & 4 end-to-end through POST /chat:
    - 'Which pixel has the highest average actual evapotranspiration?' overrides UI stat & layer for this query only.
    - 'Which pixel has the lowest value?' uses UI defaults.
    - 'Highlight the pixels whose value is between 0.3 and 0.6' matches inclusive [0.3, 0.6] with NoData excluded.
    - Ambiguous pixel question asks one short clarifying question instead of guessing.
    """
    client, _, cache_dir = isolated_ext_api
    # Pixels (scale=0.01, offset=0.0, nodata=255):
    #   #1: d1=0.60, d2=0.60 -> mean=0.60, max=0.60 (inclusive upper bound 0.60!)
    #   #2: d1=0.20, d2=1.00 -> mean=0.60, max=1.00 (highest on max=1.00, in [0.3,0.6] on mean=0.60!)
    #   #3: d1=0.30, d2=0.30 -> mean=0.30, max=0.30 (inclusive lower bound 0.30!)
    #   #4: d1=0.45, d2=0.45 -> mean=0.45, max=0.45 (strictly inside [0.3, 0.6])
    #   #5: d1=0.29, d2=0.29 -> mean=0.29, max=0.29 (outside below 0.30 -> lowest!)
    #   #6: d1=0.61, d2=0.61 -> mean=0.61, max=0.61 (outside above 0.60 -> highest on mean!)
    #   #7, #8: DN=255 -> NoData (MUST be excluded everywhere!)
    d1 = np.array([[60, 20, 30, 45], [29, 61, 255, 255]], dtype=np.uint8)
    d2 = np.array([[60, 100, 30, 45], [29, 61, 255, 255]], dtype=np.uint8)
    bands = [
        {"band_index": 1, "start_date": "2024-12-01", "end_date": "2024-12-10", "number_of_days": 10},
        {"band_index": 2, "start_date": "2024-12-11", "end_date": "2024-12-20", "number_of_days": 10},
    ]
    _, poly = _write_cached_multiband_stack(
        cache_dir,
        cache_key="chk03_aeti",
        variable="L3-AETI-D",
        cube_raw=np.stack([d1, d2], axis=0),
        bands=bands,
        nodata_val=255,
        scale_factor=0.01,
        offset=0.0,
    )

    # 1. Explicit override query: UI selector is active_stat='max', active_variable='L3-T-D',
    #    but query asks for 'highest average actual evapotranspiration' -> MUST rank by MEAN of L3-AETI-D!
    #    On max, Pixel #2 (1.00) would win; on mean, Pixel #6 (0.61) MUST win!
    r1 = client.post("/chat", json={
        "message": "Which pixel has the highest average actual evapotranspiration?",
        "region": poly,
        "level": "L3",
        "start": "2024-12-01",
        "end": "2024-12-20",
        "active_variable": "L3-T-D",
        "active_stat": "max",
        "field_name": "Test Field",
    })
    assert r1.status_code == 200
    d_r1 = r1.json()
    assert d_r1["reply_mode"] == "job"
    assert d_r1["job_type"] == "pixel_nl_query"
    done1 = _wait_for_job(client, d_r1["job_id"])
    assert done1["status"] == "completed"
    res1 = client.get(f"/jobs/{d_r1['job_id']}/result?format=json").json()
    assert res1["variable"] == "L3-AETI-D"
    assert res1["metric"] == "mean"
    assert [p["pixel_id"] for p in res1["matched_pixels"]] == [6]
    assert res1["matched_pixels"][0]["value"] == pytest.approx(0.61, abs=1e-4)
    assert res1["unit"] == "mm/day"
    assert any("mean" in o for o in res1["overrides_applied"])
    assert "L3-AETI-D" in res1["conversational_summary"]
    assert res1["evidence_type"] == "Derived signal"

    # 2. Default-scoped query: 'Which pixel has the lowest value?' with UI active_stat='max'
    r2 = client.post("/chat", json={
        "message": "Which pixel has the lowest value?",
        "region": poly,
        "level": "L3",
        "start": "2024-12-01",
        "end": "2024-12-20",
        "active_variable": "L3-AETI-D",
        "active_stat": "max",
        "field_name": "Test Field",
    })
    assert r2.status_code == 200
    d_r2 = r2.json()
    assert d_r2["job_type"] == "pixel_nl_query"
    done2 = _wait_for_job(client, d_r2["job_id"])
    assert done2["status"] == "completed"
    res2 = client.get(f"/jobs/{d_r2['job_id']}/result?format=json").json()
    assert res2["metric"] == "max"
    assert [p["pixel_id"] for p in res2["matched_pixels"]] == [5]
    assert res2["matched_pixels"][0]["value"] == pytest.approx(0.29, abs=1e-4)

    # 3. Acceptance Check 4: Inclusive range 0.3 to 0.6 on mean -> matches #1 (0.60), #2 (0.60), #3 (0.30), #4 (0.45)
    #    Excludes #5 (0.29), #6 (0.61), and NoData (#7, #8)!
    r3 = client.post("/chat", json={
        "message": "Highlight the pixels whose value is between 0.3 and 0.6",
        "region": poly,
        "level": "L3",
        "start": "2024-12-01",
        "end": "2024-12-20",
        "active_variable": "L3-AETI-D",
        "active_stat": "mean",
        "field_name": "Test Field",
    })
    assert r3.status_code == 200
    d_r3 = r3.json()
    assert d_r3["job_type"] == "pixel_nl_query"
    done3 = _wait_for_job(client, d_r3["job_id"])
    assert done3["status"] == "completed"
    res3 = client.get(f"/jobs/{d_r3['job_id']}/result?format=json").json()
    assert res3["query_kind"] == "range"
    assert res3["matched_count"] == 4
    assert sorted(p["pixel_id"] for p in res3["matched_pixels"]) == [1, 2, 3, 4]
    assert res3["unit"] == "mm/day"
    assert res3["highlight_color"] == "#F59E0B"
    assert "0.3" in res3["conversational_summary"] and "0.6" in res3["conversational_summary"]
    assert "mm/day" in res3["conversational_summary"]

    # 4. Ambiguous pixel query asks ONE short clarifying question instead of guessing
    r4 = client.post("/chat", json={
        "message": "Which pixel is best?",
        "region": poly,
        "level": "L3",
        "start": "2024-12-01",
        "end": "2024-12-20",
        "active_variable": "L3-AETI-D",
    })
    assert r4.status_code == 200
    d_r4 = r4.json()
    assert d_r4["reply_mode"] == "direct_reply"
    assert d_r4["clarifying_question"] is True
    assert "?" in d_r4["assistant_message"]


# ---------------------------------------------------------------------------
# Acceptance Check 5: Clickable Pixel UX & Raised 3D Overlay (No Coord Shift)
# ---------------------------------------------------------------------------


def test_check05_clickable_comparison_ux_and_raised_3d_overlay_assets():
    fv_html = (PROJECT_ROOT / "Apps" / "web" / "field_view.html").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "Apps" / "web" / "styles.css").read_text(encoding="utf-8")
    px_js = (PROJECT_ROOT / "Apps" / "web" / "pixel_inspector.js").read_text(encoding="utf-8")

    assert "Click any pixel to see its data" in fv_html
    assert ".pixel-clickable-hover" in css and "cursor: pointer" in css
    assert ".pixel-hover-outline" in css
    assert ".pixel-selected-3d-rect" in css
    assert "transform-origin: center" in css
    assert "drop-shadow" in css
    assert "scale(" in css
    assert "L.rectangle(px.cell_bounds_wgs84" in px_js
    assert "pixel-selected-3d-rect" in px_js


# ---------------------------------------------------------------------------
# Acceptance Check 6: Selected Pixel vs Field Statistics & Zero-Mean N/A
# ---------------------------------------------------------------------------


def test_check06_selected_pixel_vs_field_stats_and_zero_mean_na(isolated_ext_api):
    client, client_obj, cache_dir = isolated_ext_api
    bands = [{"band_index": 1, "start_date": "2024-12-01", "end_date": "2024-12-10", "number_of_days": 10}]

    # Raster A: positive values with 1 non--9999 NoData pixel (-999.0)
    grid_pos = np.array([[[4.0, 2.0], [1.0, -999.0]]], dtype=np.float32)
    _, poly_a = _write_cached_multiband_stack(
        cache_dir,
        cache_key="chk06_pos",
        variable="L3-AETI-D",
        cube_raw=grid_pos,
        bands=bands,
        origin_lon=35.85,
        origin_lat=33.85,
        nodata_val=-999.0,
        scale_factor=1.0,
        offset=0.0,
    )

    cmp_a = compare_field_pixels(client_obj, region=poly_a, variable="L3-AETI-D", start="2024-12-01", end="2024-12-10", metric="mean")
    vs_a = compute_pixel_vs_field_card(client_obj, region=poly_a, variable="L3-AETI-D", start="2024-12-01", end="2024-12-10", pixel_id=1, metric="mean")

    assert vs_a["field_mean"] == cmp_a["all_pixels_average"]
    assert vs_a["field_highest"] == cmp_a["highest_pixels"][0]["value"]
    assert vs_a["field_lowest"] == cmp_a["lowest_pixels"][0]["value"]
    assert vs_a["pixel_id"] == 1
    assert vs_a["pixel_value"] == pytest.approx(4.0, abs=1e-4)
    assert "in the top" in vs_a["rank_label"]
    assert vs_a["unit"] == "mm/day"
    assert vs_a["diff_from_mean_abs"] == pytest.approx(4.0 - (7.0 / 3.0), abs=1e-3)
    assert isinstance(vs_a["diff_from_mean_pct"], float)

    # Raster B (different location so cache keys don't overlap): Field mean is EXACTLY ZERO (-1.0, 0.0, +1.0, NoData)
    grid_zero = np.array([[[-1.0, 0.0], [1.0, -999.0]]], dtype=np.float32)
    _, poly_b = _write_cached_multiband_stack(
        cache_dir,
        cache_key="chk06_zero",
        variable="L3-AETI-D",
        cube_raw=grid_zero,
        bands=bands,
        origin_lon=36.05,
        origin_lat=33.95,
        nodata_val=-999.0,
        scale_factor=1.0,
        offset=0.0,
    )

    resp = client.post("/pixels/vs-field", json={
        "region": poly_b,
        "variable": "L3-AETI-D",
        "start": "2024-12-01",
        "end": "2024-12-10",
        "pixel_id": 3,
        "metric": "mean",
        "field_name": "Zero Mean Field",
    })
    assert resp.status_code == 200
    vs_zero = resp.json()
    assert vs_zero["field_mean"] == pytest.approx(0.0, abs=1e-6)
    assert vs_zero["diff_from_mean_abs"] == pytest.approx(1.0, abs=1e-4)
    assert vs_zero["diff_from_mean_pct"] == "N/A"
    assert vs_zero["diff_from_mean_pct_display"] == "N/A"


# ---------------------------------------------------------------------------
# Acceptance Check 7: Bundled Static data/crop_reference.json
# ---------------------------------------------------------------------------


def test_check07_bundled_crop_reference_schema_citations_and_no_calibration_params(isolated_ext_api):
    client, _, _ = isolated_ext_api
    ref_path = PROJECT_ROOT / "data" / "crop_reference.json"
    assert ref_path.is_file()
    ref = load_crop_reference()
    assert ref["schema_version"]
    assert ref["data_version"]
    assert ref["evidence_type"] == "FAO reference"
    assert ref["bundled_static"] is True
    crops = {c["id"]: c for c in ref["crops"]}
    assert "winter_wheat" in crops and "grain_maize" in crops

    # Verify Winter wheat seeded FAO-56 values
    ww = crops["winter_wheat"]
    ww_totals = {r["region"]: r["total_days"] for r in ww["season_length"]}
    assert ww_totals["Mediterranean region"] == 240
    assert ww_totals["California, USA"] == 180
    assert ww_totals["Idaho, USA"] == 335
    med = next(r for r in ww["season_length"] if r["region"] == "Mediterranean region")
    assert med["stages_days"] == {"initial": 30, "development": 140, "mid_season": 40, "late_season": 30}
    assert ww["crop_coefficients"]["kc_mid"] == pytest.approx(1.15)
    assert ww["crop_coefficients"]["kc_ini_frozen_soils"] == pytest.approx(0.4)
    assert ww["crop_coefficients"]["kc_ini_non_frozen_soils"] == pytest.approx(0.7)

    # Verify Grain maize seeded FAO-56 values
    mz = crops["grain_maize"]
    assert mz["indicative_total_days_range"]["min"] == 125
    assert mz["indicative_total_days_range"]["max"] == 180
    assert mz["crop_coefficients"]["kc_mid"] == pytest.approx(1.20)
    assert mz["crop_coefficients"]["kc_end_high_moisture"] == pytest.approx(0.60)
    assert mz["crop_coefficients"]["kc_end_dry_grain"] == pytest.approx(0.35)

    # Every row carries its own citation URL + region/planting qualifier; zero GDD / NPP / AETI range fields in crop data!
    forbidden_keys = {"gdd", "growing_degree_days", "thermal_time", "base_temp", "typical_npp", "typical_aeti", "npp_range", "aeti_range"}
    for crop in ref["crops"]:
        crop_keys_lower = {k.lower() for k in crop.keys()}
        assert not (crop_keys_lower & forbidden_keys)
        for row in crop["season_length"]:
            assert not ({k.lower() for k in row.keys()} & forbidden_keys)
            assert row["region"] and row["planting_period"]
            assert row["source"]["title"] and row["source"]["url"].startswith("https://www.fao.org/")
        assert crop["crop_coefficients"]["source"]["url"].startswith("https://www.fao.org/")

    r = client.get("/crop-reference")
    assert r.status_code == 200
    assert r.json()["evidence_type"] == "FAO reference"
    assert len(r.json()["crop_reference"]["crops"]) >= 2


# ---------------------------------------------------------------------------
# Acceptance Check 8: English Crop Q&A + Offline GIEWS Crop Calendar
# ---------------------------------------------------------------------------


def test_check08_crop_season_questions_and_giews_calendar(isolated_ext_api):
    client, _, _ = isolated_ext_api

    r_wheat = client.post("/chat", json={"message": "How many days is the winter wheat growing season?"})
    assert r_wheat.status_code == 200
    dw = r_wheat.json()
    assert dw["reply_mode"] == "direct_reply"
    assert dw["evidence_type"] == "FAO reference"
    assert "[FAO reference]" in dw["assistant_message"]
    assert "240 days" in dw["assistant_message"]
    assert "Mediterranean" in dw["assistant_message"]
    assert "180" in dw["assistant_message"] and "335" in dw["assistant_message"]
    assert "FAO Irrigation and Drainage Paper 56" in dw["assistant_message"]

    r_maize = client.post("/chat", json={"message": "How long is the maize season?"})
    assert r_maize.status_code == 200
    dm = r_maize.json()
    assert dm["reply_mode"] == "direct_reply"
    assert dm["evidence_type"] == "FAO reference"
    assert "125" in dm["assistant_message"] and "180" in dm["assistant_message"]
    assert "FAO Irrigation and Drainage Paper 56" in dm["assistant_message"]

    cal_data = load_crop_calendar()
    assert cal_data["source"]["url"] == "https://cropcalendar.apps.fao.org/home"
    bekaa_poly = {
        "type": "Polygon",
        "coordinates": [[[35.85, 33.84], [35.86, 33.84], [35.86, 33.85], [35.85, 33.85], [35.85, 33.84]]],
    }
    cal_lb = lookup_crop_calendar_for_geometry(bekaa_poly)
    assert cal_lb["calendar_available"] is True
    assert cal_lb["label"] == "FAO GIEWS Crop Calendar, Lebanon"

    uncovered_poly = {
        "type": "Polygon",
        "coordinates": [[[-60.0, -3.01], [-59.99, -3.01], [-59.99, -3.0], [-60.0, -3.0], [-60.0, -3.01]]],
    }
    cal_unc = lookup_crop_calendar_for_geometry(uncovered_poly)
    assert cal_unc["calendar_available"] is False
    assert "unavailable for this location" in cal_unc["message"].lower()


# ---------------------------------------------------------------------------
# Acceptance Check 10: Seasonal AETI Overlap-Day Accumulation & NoData Gap
# ---------------------------------------------------------------------------


def test_check10_seasonal_aeti_overlap_days_nodata_gap_and_partial_season():
    """Synthetic 5-dekad season with a NoData gap in dekad 3 and partial overlap on endpoints."""
    aeti_series = [
        {"start_date": "2024-11-01", "end_date": "2024-11-10", "value": 2.0},   # overlaps Nov 5..10 -> 6 days * 2.0 = 12.0 mm
        {"start_date": "2024-11-11", "end_date": "2024-11-20", "value": 3.5},   # overlaps 10 days * 3.5 = 35.0 mm
        {"start_date": "2024-11-21", "end_date": "2024-11-30", "value": None},  # NoData gap (10 days excluded!)
        {"start_date": "2024-12-01", "end_date": "2024-12-10", "value": 4.0},   # overlaps 10 days * 4.0 = 40.0 mm
        {"start_date": "2024-12-11", "end_date": "2024-12-20", "value": 1.0},   # overlaps Dec 11..15 -> 5 days * 1.0 = 5.0 mm
    ]
    res = compute_seasonal_aeti_mm(aeti_series, season_start="2024-11-05", season_end="2024-12-15")
    assert res["is_derived"] is True
    assert res["evidence_type"] == "Derived signal"
    assert res["unit"] == "mm"
    assert res["accumulated_mm"] == pytest.approx(92.0, abs=1e-4)
    assert res["covered_days"] == 31
    assert res["season_total_days"] == 41
    assert res["nodata_gap_days"] == 10
    assert res["nodata_dekads"] == 1
    assert res["valid_dekads"] == 4
    assert res["is_partial_season"] is True
    assert res["full_season_total_mm"] is None
    assert res["partial_season_sum_mm"] == pytest.approx(92.0, abs=1e-4)
    assert "partial season" in res["display_label"].lower()
    assert "31 of 41 days" in res["display_label"]

    full_series = [
        {"start_date": "2024-11-01", "end_date": "2024-11-10", "value": 2.0},
        {"start_date": "2024-11-11", "end_date": "2024-11-20", "value": 3.0},
    ]
    res_full = compute_seasonal_aeti_mm(full_series, season_start="2024-11-01", season_end="2024-11-20")
    assert res_full["is_partial_season"] is False
    assert res_full["full_season_total_mm"] == pytest.approx(50.0, abs=1e-4)


# ---------------------------------------------------------------------------
# Acceptance Checks 9 & 11: Confirmation-Gated Crop Suggestion, Skip Logic,
#                           Honest No-Ranges Reply & Optional Kc x RET
# ---------------------------------------------------------------------------


def _build_winter_wheat_dekad_series() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    npp_rows, aeti_rows, ret_rows = [], [], []
    cur = date(2024, 11, 1)
    profile = [
        0.5, 1.2, 1.8, 2.4, 3.0, 3.8, 4.8, 6.0, 7.5, 8.8, 9.6, 10.0,
        9.4, 8.5, 7.2, 5.8, 4.4, 3.0, 2.0, 1.4, 0.9, 0.6, 0.4, 0.3,
    ]
    for val in profile:
        nxt = cur + timedelta(days=9)
        npp_rows.append({"start_date": cur.isoformat(), "end_date": nxt.isoformat(), "value": val})
        aeti_rows.append({"start_date": cur.isoformat(), "end_date": nxt.isoformat(), "value": round(0.5 + val * 0.4, 2)})
        ret_rows.append({"start_date": cur.isoformat(), "end_date": nxt.isoformat(), "value": round(1.5 + val * 0.45, 2)})
        cur = nxt + timedelta(days=1)
    return npp_rows, aeti_rows, ret_rows


class _MockSeriesClient:
    def __init__(self, ts_by_var: dict[str, dict[str, Any]]) -> None:
        self.ts_by_var = ts_by_var

    def get_timeseries(self, region: Any, variable: str, start: str, end: str, **kwargs: Any) -> dict[str, Any]:
        return self.ts_by_var[variable]


def test_check09_and_check11_crop_suggestion_skip_confirm_kc_ret_and_honest_ranges(isolated_ext_api, monkeypatch):
    client, _, _ = isolated_ext_api
    npp_rows, aeti_rows, ret_rows = _build_winter_wheat_dekad_series()
    mock_client = _MockSeriesClient({
        "L3-NPP-D": {"variable": "L3-NPP-D", "unit": "gC/m2/day", "data": npp_rows, "download_date": "2026-12-16"},
        "L3-AETI-D": {"variable": "L3-AETI-D", "unit": "mm/day", "data": aeti_rows, "download_date": "2026-12-16"},
        "L1-RET-D": {"variable": "L1-RET-D", "unit": "mm/day", "data": ret_rows, "download_date": "2026-12-16"},
    })
    bekaa_poly = {
        "type": "Polygon",
        "coordinates": [[[35.85, 33.84], [35.86, 33.84], [35.86, 33.85], [35.85, 33.85], [35.85, 33.84]]],
    }

    # 1. Default run: Kc x RET MUST be OFF by default; Winter wheat ranked #1 with evidence & question (never auto-labeled)
    res_off = run_field_crop_phenology_analysis(
        mock_client,
        region=bekaa_poly,
        start="2024-11-01",
        end="2025-06-30",
        level="L3",
        field_name="Bekaa Test Field",
    )
    assert res_off["kc_ret_check_enabled"] is False
    assert res_off["kc_ret_consistency_check"] is None
    sug_off = res_off["crop_suggestion"]
    assert sug_off["auto_labeled"] is False
    assert sug_off["ranking_skipped"] is False
    assert sug_off["candidates"][0]["crop_id"] == "winter_wheat"
    assert "?" in sug_off["question"]
    opt_ids = [o["id"] for o in sug_off["options"]]
    assert "other" in opt_ids and "unknown" in opt_ids
    assert "FAO-56" in sug_off["candidates"][0]["reason"]

    # 2. Optional Kc x RET enabled: labeled distinct from observed AETI, used_for_classification=False, identical ranking!
    res_on = run_field_crop_phenology_analysis(
        mock_client,
        region=bekaa_poly,
        start="2024-11-01",
        end="2025-06-30",
        level="L3",
        field_name="Bekaa Test Field",
        include_kc_ret_check=True,
    )
    kc_chk = res_on["kc_ret_consistency_check"]
    assert kc_chk is not None
    assert kc_chk["used_for_classification"] is False
    assert "reference requirement estimate (Kc × RET), distinct from observed actual evapotranspiration plus interception (AETI)" in kc_chk["label"]
    assert kc_chk["estimated_requirement_mm"] is not None and kc_chk["estimated_requirement_mm"] > 0
    assert [c["crop_id"] for c in res_on["crop_suggestion"]["candidates"]] == [
        c["crop_id"] for c in sug_off["candidates"]
    ]

    # 3. Skip ranking when location has NO regional/calendar support
    uncovered_poly = {
        "type": "Polygon",
        "coordinates": [[[-60.0, -3.01], [-59.99, -3.01], [-59.99, -3.0], [-60.0, -3.0], [-60.0, -3.01]]],
    }
    res_unc = run_field_crop_phenology_analysis(
        mock_client,
        region=uncovered_poly,
        start="2024-11-01",
        end="2025-06-30",
        level="L3",
        field_name="Amazon Field",
    )
    assert res_unc["crop_calendar"]["calendar_available"] is False
    assert res_unc["crop_suggestion"]["ranking_skipped"] is True
    assert res_unc["crop_suggestion"]["candidates"] == []
    assert res_unc["crop_suggestion"]["skip_reason"]
    assert [o["id"] for o in res_unc["crop_suggestion"]["options"]] == ["other", "unknown"]

    # 4. Skip ranking when coverage is inadequate (too few valid dekads)
    low_cov_pheno = compute_npp_phenology(npp_rows[:3])
    cal_lb = lookup_crop_calendar_for_geometry(bekaa_poly)
    sug_low = suggest_crops_from_phenology(low_cov_pheno, cal_lb)
    assert sug_low["ranking_skipped"] is True
    assert sug_low["candidates"] == []
    assert [o["id"] for o in sug_low["options"]] == ["other", "unknown"]

    # 5. User crop confirmation persistence per field ('confirmed', 'other', 'unknown')
    monkeypatch.setattr(wapor_api, "get_api_client", lambda: mock_client)
    fkey = f"test_field_{int(time.time() * 1000)}"

    r_confirm = client.post(f"/fields/{fkey}/crop", json={
        "crop_name": "Winter wheat",
        "crop_id": "winter_wheat",
        "confirmation_status": "confirmed",
        "field_name": "Bekaa Test Field",
    })
    assert r_confirm.status_code == 200
    saved = r_confirm.json()["confirmed_crop"]
    assert saved["crop_name"] == "Winter wheat"
    assert "confirmed by user on" in saved["display_label"].lower()

    r_get = client.get(f"/fields/{fkey}/crop")
    assert r_get.status_code == 200
    assert r_get.json()["confirmed_crop"]["display_label"] == saved["display_label"]

    r_other = client.post(f"/fields/{fkey}/crop", json={"crop_name": "barley", "confirmation_status": "other"})
    assert r_other.status_code == 200 and "barley" in r_other.json()["confirmed_crop"]["display_label"].lower()

    r_unk = client.post(f"/fields/{fkey}/crop", json={"crop_name": "", "confirmation_status": "unknown"})
    assert r_unk.status_code == 200 and "unknown" in r_unk.json()["confirmed_crop"]["display_label"].lower()

    # 6. Acceptance Check 11: Honest 'no verified transferable ranges in the checked sources' answer in chat
    for prompt in (
        "What are typical NPP or AETI values for this crop?",
        "what are typical NPP and AETI values for wheat?",
    ):
        r_honest = client.post("/chat", json={"message": prompt})
        assert r_honest.status_code == 200
        dh = r_honest.json()
        assert dh["reply_mode"] == "direct_reply"
        assert dh["no_verified_ranges"] is True
        assert "no verified transferable ranges in the checked sources" in dh["assistant_message"].lower()
        assert "kc × ret" in dh["assistant_message"].lower()
        assert dh["evidence_type"] == "FAO reference"

    # 7. 'What is this field planted with?' triggers crop_phenology job with Kc x RET OFF by default
    r_planted = client.post("/chat", json={
        "message": "What is this field planted with?",
        "region": bekaa_poly,
        "level": "L3",
        "start": "2024-11-01",
        "end": "2025-06-30",
        "field_key": fkey,
        "field_name": "Bekaa Test Field",
    })
    assert r_planted.status_code == 200
    dp = r_planted.json()
    assert dp["reply_mode"] == "job"
    assert dp["job_type"] == "crop_phenology"
    done_p = _wait_for_job(client, dp["job_id"])
    assert done_p["status"] == "completed"
    res_p = client.get(f"/jobs/{dp['job_id']}/result?format=json").json()
    assert res_p["kc_ret_check_enabled"] is False
    assert res_p["crop_suggestion"]["candidates"][0]["crop_id"] == "winter_wheat"


# ---------------------------------------------------------------------------
# Acceptance Check 12: Evidence-Type Separation & AST Safety Verification
# ---------------------------------------------------------------------------


def test_check12_evidence_type_labels_and_ast_safety():
    src = (PROJECT_ROOT / "wapor_core" / "crop_phenology.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in ("eval", "exec", "compile")
        if isinstance(node, ast.ExceptHandler):
            if node.type is None:
                pytest.fail("Bare except found in wapor_core/crop_phenology.py")
            if isinstance(node.type, ast.Name) and node.type.id == "Exception":
                if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    pytest.fail("Silent 'except Exception: pass' found in wapor_core/crop_phenology.py")

    px_js = (PROJECT_ROOT / "Apps" / "web" / "pixel_inspector.js").read_text(encoding="utf-8")
    for label in VALID_EVIDENCE_TYPES:
        assert label in px_js

    q_res = answer_crop_reference_question("How many days is the winter wheat growing season?")
    assert q_res is not None
    assert q_res["evidence_type"] in VALID_EVIDENCE_TYPES
    assert "[FAO reference]" in q_res["assistant_message"]
