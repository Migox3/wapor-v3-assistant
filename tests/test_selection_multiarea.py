"""Tests for Photoshop-style map selection, geometry validation, KML import, Magic Wand,
multi-area batch analysis, combined multi-area exports, dark mode, and typography.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any
from unittest.mock import MagicMock, patch
import zipfile

from fastapi.testclient import TestClient
import geopandas as gpd
import pytest
from shapely.geometry import Polygon, box, mapping, shape

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import api as wapor_api
import db as wapor_db
import geometry_tools


@pytest.fixture()
def isolated_env(tmp_path: Path):
    """Configure an isolated SQLite DB and clean API state for each test."""
    db_file = tmp_path / "selection_test.db"
    old_client = wapor_api._API_CLIENT
    wapor_db.reset_db_engine(f"sqlite:///{db_file.as_posix()}")
    wapor_db.init_db()
    with wapor_api._JOBS_LOCK:
        wapor_api._JOBS_STORE.clear()
    try:
        yield tmp_path
    finally:
        wapor_api.set_api_client(old_client)
        wapor_db.reset_db_engine()
        with wapor_api._JOBS_LOCK:
            wapor_api._JOBS_STORE.clear()


# ---------------------------------------------------------------------------
# Step 1: Geometry validation, KML/GeoJSON/Shapefile import, PATCH area, Magic Wand
# ---------------------------------------------------------------------------


def test_validate_self_intersecting_bowtie_and_auto_repair(isolated_env: Path) -> None:
    """Self-intersecting polygons must return SELF_INTERSECTION + suggestion + repairable geometry."""
    client = TestClient(wapor_api.app)
    bowtie = {
        "type": "Polygon",
        "coordinates": [
            [
                [32.050, 30.600],
                [32.060, 30.610],
                [32.060, 30.600],
                [32.050, 30.610],
                [32.050, 30.600],
            ]
        ],
    }

    resp = client.post("/areas/validate", json={"region": bowtie, "level": "L3", "auto_repair": False})
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is False
    assert body["code"] == "SELF_INTERSECTION"
    assert "self-intersection" in body["suggestion"].lower() or "crossing" in body["suggestion"].lower()
    assert body["repaired_geometry"] is not None
    assert shape(body["repaired_geometry"]).is_valid

    # Auto-repair flag repairs cleanly and reports valid=True
    resp_fix = client.post("/areas/validate", json={"region": bowtie, "level": "L3", "auto_repair": True})
    assert resp_fix.status_code == 200
    fixed = resp_fix.json()
    assert fixed["valid"] is True
    assert fixed["code"] == "OK"
    assert shape(fixed["geometry"]).is_valid


def test_validate_area_too_large_for_l3_suggests_l2(isolated_env: Path) -> None:
    """An area > 2,500 km2 must fail L3 validation with AREA_TOO_LARGE and suggest L2 (100 m)."""
    client = TestClient(wapor_api.app)
    # ~1.0 deg x 1.0 deg near 30N is ~10,600 km2 (> 2,500 km2 L3 cap, < 50,000 km2 L2 cap)
    large_poly = mapping(box(31.0, 30.0, 32.0, 31.0))

    resp_l3 = client.post("/areas/validate", json={"region": large_poly, "level": "L3"})
    assert resp_l3.status_code == 200
    b3 = resp_l3.json()
    assert b3["valid"] is False
    assert b3["code"] == "AREA_TOO_LARGE"
    assert b3["recommended_level"] == "L2"
    assert "L2" in b3["suggestion"]

    # Same polygon is valid for L2
    resp_l2 = client.post("/areas/validate", json={"region": large_poly, "level": "L2"})
    assert resp_l2.status_code == 200
    assert resp_l2.json()["valid"] is True


def test_validate_area_too_small_for_single_pixel(isolated_env: Path) -> None:
    """A tiny sub-pixel polygon (< 0.04 ha) returns AREA_TOO_SMALL with clear guidance."""
    client = TestClient(wapor_api.app)
    tiny_poly = mapping(box(32.05000, 30.60000, 32.05005, 30.60005))
    resp = client.post("/areas/validate", json={"region": tiny_poly, "level": "L3"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is False
    assert body["code"] == "AREA_TOO_SMALL"
    assert "pixel" in body["suggestion"].lower()


def test_upload_kml_geojson_and_zipped_shapefile(isolated_env: Path) -> None:
    """POST /upload-vector must parse .kml, .geojson, and zipped Shapefile cleanly."""
    client = TestClient(wapor_api.app)

    # 1. KML upload (standard Google Earth KML polygon)
    kml_content = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>
    <name>Test Farm Field</name>
    <Placemark>
      <name>Field North</name>
      <Polygon>
        <outerBoundaryIs>
          <LinearRing>
            <coordinates>
              32.049,30.602,0
              32.057,30.602,0
              32.057,30.609,0
              32.049,30.609,0
              32.049,30.602,0
            </coordinates>
          </LinearRing>
        </outerBoundaryIs>
      </Polygon>
    </Placemark>
  </Document>
</kml>""".encode("utf-8")

    r_kml = client.post(
        "/upload-vector",
        files={"file": ("field_north.kml", kml_content, "application/vnd.google-earth.kml+xml")},
    )
    assert r_kml.status_code == 200, r_kml.text
    kml_data = r_kml.json()
    assert kml_data["area_ha"] > 40.0
    assert kml_data["geometry"]["type"] in ("Polygon", "MultiPolygon")
    assert kml_data["validation"]["valid"] is True

    # 2. GeoJSON upload
    gj_bytes = json.dumps({"type": "Feature", "geometry": mapping(box(35.91, 33.80, 35.92, 33.81)), "properties": {}}).encode("utf-8")
    r_gj = client.post("/upload-vector", files={"file": ("bekaa.geojson", gj_bytes, "application/geo+json")})
    assert r_gj.status_code == 200, r_gj.text
    assert r_gj.json()["validation"]["valid"] is True

    # 3. Zipped Shapefile upload (reprojected from EPSG:3857 -> EPSG:4326)
    shp_dir = isolated_env / "shp_src"
    shp_dir.mkdir()
    gdf = gpd.GeoDataFrame(
        {"name": ["Parcel A"]},
        geometry=[box(32.05, 30.60, 32.06, 30.61)],
        crs="EPSG:4326",
    ).to_crs(epsg=3857)
    shp_path = shp_dir / "parcel_a.shp"
    gdf.to_file(shp_path)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in shp_dir.glob("parcel_a.*"):
            zf.write(p, arcname=p.name)
    r_shp = client.post("/upload-vector", files={"file": ("parcel_a.zip", zbuf.getvalue(), "application/zip")})
    assert r_shp.status_code == 200, r_shp.text
    shp_data = r_shp.json()
    assert abs(shp_data["centroid_lon"] - 32.055) < 0.01
    assert abs(shp_data["centroid_lat"] - 30.605) < 0.01
    assert shp_data["validation"]["valid"] is True


def test_patch_area_rename_and_vertex_edit(isolated_env: Path) -> None:
    """PATCH /areas/{area_id} updates area name and edited polygon vertices."""
    client = TestClient(wapor_api.app)
    r_create = client.post(
        "/areas",
        json={"name": "Field 1", "region": mapping(box(32.049, 30.602, 32.055, 30.608))},
    )
    assert r_create.status_code == 200
    area = r_create.json()
    orig_ha = area["area_ha"]

    # Rename and expand polygon vertices
    expanded = mapping(box(32.049, 30.602, 32.062, 30.614))
    r_patch = client.patch(
        f"/areas/{area['id']}",
        json={"name": "North Pivot Renamed", "region": expanded},
    )
    assert r_patch.status_code == 200
    updated = r_patch.json()
    assert updated["name"] == "North Pivot Renamed"
    assert updated["area_ha"] > orig_ha * 2.0


def test_magic_wand_osm_and_pixel_fallback_with_tolerance(isolated_env: Path) -> None:
    """POST /magic-wand uses OSM parcel boundary when available and falls back to satellite pixel similarity."""
    client = TestClient(wapor_api.app)

    # 1. OSM Overpass hit
    osm_resp = MagicMock()
    osm_resp.status_code = 200
    osm_resp.json.return_value = {
        "elements": [
            {
                "type": "way",
                "id": 999111,
                "tags": {"landuse": "farmland", "crop": "wheat", "name": "Nile Wheat Block"},
                "geometry": [
                    {"lon": 32.049, "lat": 30.602},
                    {"lon": 32.057, "lat": 30.602},
                    {"lon": 32.057, "lat": 30.609},
                    {"lon": 32.049, "lat": 30.609},
                    {"lon": 32.049, "lat": 30.602},
                ],
            }
        ]
    }
    with patch.object(geometry_tools.requests, "post", return_value=osm_resp):
        r_osm = client.post(
            "/magic-wand",
            json={"lon": 32.053, "lat": 30.605, "tolerance_pct": 18.0, "source": "auto"},
        )
    assert r_osm.status_code == 200, r_osm.text
    b_osm = r_osm.json()
    assert b_osm["source_code"] == "osm"
    assert b_osm["preview_only"] is True
    assert b_osm["suggested_name"] == "Nile Wheat Block"
    assert b_osm["area_ha"] > 40.0
    assert shape(b_osm["geometry"]).is_valid

    # 2. OSM returns 0 features -> fallback to WaPOR satellite pixel-similarity region growing with tolerance slider
    empty_osm = MagicMock()
    empty_osm.status_code = 200
    empty_osm.json.return_value = {"elements": []}
    captured_tol: list[float] = []

    def _fake_pixel_select(_client, **kwargs):
        captured_tol.append(float(kwargs["relative_tolerance_pct"]))
        return {
            "polygon_geojson": mapping(box(32.050, 30.603, 32.056, 30.608)),
            "geojson_geometry": mapping(box(32.050, 30.603, 32.056, 30.608)),
            "area_km2": 0.31,
            "area_ha": 31.0,
            "pixel_count": 775,
            "seed_value": 4.2,
            "variable_used": "L3-AETI-D",
        }

    with (
        patch.object(geometry_tools.requests, "post", return_value=empty_osm),
        patch.object(geometry_tools, "magic_select_connected_area", side_effect=_fake_pixel_select),
    ):
        r_px = client.post(
            "/magic-wand",
            json={"lon": 32.053, "lat": 30.605, "tolerance_pct": 27.5, "source": "auto"},
        )
    assert r_px.status_code == 200, r_px.text
    b_px = r_px.json()
    assert b_px["source_code"] == "pixel"
    assert b_px["preview_only"] is True
    assert b_px["tolerance_pct"] == 27.5
    assert captured_tol == [27.5]
    assert b_px["variable_used"] == "L3-AETI-D"


# ---------------------------------------------------------------------------
# Step 2: Multi-Area Batch Jobs & Combined Multi-Area Exports
# ---------------------------------------------------------------------------


def _write_synthetic_wapor_tif(
    cache_dir: Path,
    variable: str,
    bounds: tuple[float, float, float, float],
    fill_values: list[float],
    dates: list[tuple[str, str]],
) -> Path:
    """Write a small synthetic EPSG:4326 WaPOR GeoTIFF + sidecar .meta.json into cache_dir."""
    import numpy as np
    import rasterio
    from rasterio.transform import from_bounds

    xmin, ymin, xmax, ymax = bounds
    h, w = 16, 16
    tf = from_bounds(xmin, ymin, xmax, ymax, w, h)
    ckey = f"{variable}_{dates[0][0]}_{dates[-1][1]}_batchtest"
    tif_path = cache_dir / f"{ckey}.tif"
    arr = np.zeros((len(fill_values), h, w), dtype=np.float32)
    for idx, val in enumerate(fill_values):
        arr[idx, :, :] = val
    with rasterio.open(
        tif_path,
        "w",
        driver="GTiff",
        height=h,
        width=w,
        count=len(fill_values),
        dtype="float32",
        crs="EPSG:4326",
        transform=tf,
        nodata=float("nan"),
    ) as dst:
        dst.scales = tuple(1.0 for _ in fill_values)
        dst.offsets = tuple(0.0 for _ in fill_values)
        dst.write(arr)

    meta = {
        "cache_key": ckey,
        "variable": variable,
        "unit": "mm/day",
        "scale_factor": 1.0,
        "offset": 0.0,
        "requested_period": {"start": dates[0][0], "end": dates[-1][1]},
        "bbox_wgs84": [xmin, ymin, xmax, ymax],
        "area_km2": 0.85,
        "bands": [
            {"band": i + 1, "start_date": sd, "end_date": ed, "number_of_days": 10}
            for i, (sd, ed) in enumerate(dates)
        ],
    }
    (cache_dir / f"{ckey}.meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return tif_path


def _poll_batch_until_done(client: TestClient, batch_id: str, timeout_s: float = 15.0) -> dict[str, Any]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r = client.get(f"/batches/{batch_id}")
        assert r.status_code == 200, r.text
        data = r.json()
        if data["status"] in ("completed", "failed", "partial"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"Batch {batch_id} timed out")


def test_multi_area_batch_derived_indicator_and_combined_exports(isolated_env: Path) -> None:
    """Running a derived indicator across 2 areas spawns 1 DB job per area and exports all areas together."""
    import numpy as np
    from openpyxl import load_workbook
    import rasterio
    from wapor_client import WaPORClient

    cache_dir = isolated_env / "cache_batch_derived"
    cache_dir.mkdir(parents=True, exist_ok=True)
    dates = [("2024-11-21", "2024-11-30"), ("2024-12-01", "2024-12-10")]

    # Two adjacent parcels in East Nile Delta
    north_box = (32.049, 30.610, 32.055, 30.616)
    south_box = (32.049, 30.602, 32.055, 30.608)
    full_bounds = (32.048, 30.601, 32.056, 30.617)
    _write_synthetic_wapor_tif(cache_dir, "L3-AETI-D", full_bounds, [5.0, 6.0], dates)
    _write_synthetic_wapor_tif(cache_dir, "L3-T-D", full_bounds, [3.5, 4.5], dates)

    mock_client = WaPORClient(cache_dir=cache_dir, allow_file_paths=False)

    def _fake_ts(region, variable, start, end, **kwargs):
        # Differentiate North vs South by latitude so combined table & Excel show distinct values!
        g = shape(region)
        is_north = g.centroid.y > 30.609
        if variable.startswith("L3-T"):
            vals = [4.0, 4.8] if is_north else [3.0, 3.6]
        else:
            vals = [5.0, 6.0] if is_north else [5.0, 6.0]
        return {
            "variable": variable,
            "unit": "mm/day",
            "region": {"area_ha": 42.0 if is_north else 38.0, "area_km2": 0.42 if is_north else 0.38, "l3_region_used": "ENO"},
            "actual_period": {"start": dates[0][0], "end": dates[-1][1]},
            "data": [
                {"start_date": dates[i][0], "end_date": dates[i][1], "number_of_days": 10, "value": vals[i], "valid_pixel_count": 64}
                for i in range(len(dates))
            ],
        }

    mock_client.get_timeseries = _fake_ts  # type: ignore[method-assign]
    wapor_api.set_api_client(mock_client)

    client = TestClient(wapor_api.app)
    r_launch = client.post(
        "/analyze/batch",
        json={
            "areas": [
                {"name": "North Pivot", "region": mapping(box(*north_box))},
                {"name": "South Pivot", "region": mapping(box(*south_box))},
            ],
            "job_type": "derived",
            "params": {"indicator_id": "T_OVER_AETI", "level": "L3", "frequency": "D", "start": "2024-11-21", "end": "2024-12-10"},
            "user_prompt": "calculate transpiration fraction",
        },
    )
    assert r_launch.status_code == 200, r_launch.text
    launch = r_launch.json()
    batch_id = launch["batch_id"]
    assert launch["area_count"] == 2
    assert len(launch["job_ids"]) == 2
    assert launch["job_ids"][0] != launch["job_ids"][1]

    status = _poll_batch_until_done(client, batch_id)
    assert status["status"] == "completed", status
    assert status["completed_count"] == 2
    assert [row["area_name"] for row in status["comparison_rows"]] == ["North Pivot", "South Pivot"]
    # North T/AETI = 0.80, South T/AETI = 0.60
    assert status["comparison_rows"][0]["val_mean"] > status["comparison_rows"][1]["val_mean"]
    assert len(status["combined_series"]) == 2
    assert "North Pivot" in status["combined_series"][0]["values"]
    assert "South Pivot" in status["combined_series"][0]["values"]

    # Verify DB persistence of batch_id & area_name
    with wapor_db.get_db_session() as session:
        rows = session.query(wapor_db.AnalysisJob).filter(wapor_db.AnalysisJob.batch_id == batch_id).all()
        assert len(rows) == 2
        assert {r.area_name for r in rows} == {"North Pivot", "South Pivot"}

    # 1. Combined GeoJSON export contains BOTH areas
    r_gj = client.get(f"/batches/{batch_id}/export?format=geojson")
    assert r_gj.status_code == 200, r_gj.text
    fc = r_gj.json()
    assert fc["type"] == "FeatureCollection"
    names_gj = {f["properties"]["area_name"] for f in fc["features"]}
    assert names_gj == {"North Pivot", "South Pivot"}
    assert all(f["properties"]["is_derived"] is True for f in fc["features"])

    # 2. Combined GeoTIFF export merges both areas into a valid readable GeoTIFF
    r_tif = client.get(f"/batches/{batch_id}/export?format=geotiff")
    assert r_tif.status_code == 200, r_tif.text
    assert r_tif.headers["content-type"] == "image/tiff"
    with rasterio.MemoryFile(r_tif.content) as mf:
        with mf.open() as ds:
            arr = ds.read(1)
            assert np.any(np.isfinite(arr))
            tags = ds.tags()
            assert tags.get("BATCH_ID") == batch_id
            assert "North Pivot" in tags.get("AREA_NAMES", "")
            assert "South Pivot" in tags.get("AREA_NAMES", "")
            assert tags.get("IS_DERIVED") == "true"

    # 3. Combined Excel (.xlsx) export has Summary_All_Areas, Combined_Series (column per area), per-area sheets, Metadata
    r_xlsx = client.get(f"/batches/{batch_id}/export?format=xlsx")
    assert r_xlsx.status_code == 200, r_xlsx.text
    wb = load_workbook(io.BytesIO(r_xlsx.content))
    assert "Summary_All_Areas" in wb.sheetnames
    assert "Combined_Series" in wb.sheetnames
    assert "North Pivot" in wb.sheetnames
    assert "South Pivot" in wb.sheetnames
    assert "Metadata" in wb.sheetnames
    comb_hdrs = [c.value for c in wb["Combined_Series"][1]]
    assert any("North Pivot" in str(h) for h in comb_hdrs)
    assert any("South Pivot" in str(h) for h in comb_hdrs)


def test_multi_area_batch_custom_formula_raster_mode(isolated_env: Path) -> None:
    """Running a custom formula (AETI / RET, mode=raster) across 2 areas creates 1 job per area + all combined exports."""
    import numpy as np
    from openpyxl import load_workbook
    import rasterio
    from wapor_client import WaPORClient

    cache_dir = isolated_env / "cache_batch_formula"
    cache_dir.mkdir(parents=True, exist_ok=True)
    dates = [("2024-11-21", "2024-11-30"), ("2024-12-01", "2024-12-10")]

    field_a = (32.049, 30.610, 32.055, 30.616)
    field_b = (32.056, 30.610, 32.062, 30.616)
    full_bounds = (32.048, 30.609, 32.063, 30.617)
    _write_synthetic_wapor_tif(cache_dir, "L3-AETI-D", full_bounds, [4.0, 5.0], dates)
    _write_synthetic_wapor_tif(cache_dir, "L1-RET-D", full_bounds, [5.0, 5.0], dates)

    mock_client = WaPORClient(cache_dir=cache_dir, allow_file_paths=False)

    def _fake_list_vars(level=None, frequency=None, search=None):
        all_v = [
            {"variable": "L3-AETI-D", "level": "L3", "frequency": "D", "unit": "mm/day"},
            {"variable": "L1-RET-D", "level": "L1", "frequency": "D", "unit": "mm/day"},
            {"variable": "L3-T-D", "level": "L3", "frequency": "D", "unit": "mm/day"},
        ]
        return {"count": len(all_v), "variables": all_v}

    def _fake_ts(region, variable, start, end, **kwargs):
        vals = [4.0, 5.0] if "AETI" in variable else [5.0, 5.0]
        return {
            "variable": variable,
            "unit": "mm/day",
            "region": {"area_ha": 40.0, "area_km2": 0.40, "l3_region_used": "ENO"},
            "actual_period": {"start": dates[0][0], "end": dates[-1][1]},
            "data": [
                {"start_date": dates[i][0], "end_date": dates[i][1], "number_of_days": 10, "value": vals[i], "valid_pixel_count": 64}
                for i in range(len(dates))
            ],
        }

    mock_client.list_variables = _fake_list_vars  # type: ignore[method-assign]
    mock_client.get_timeseries = _fake_ts  # type: ignore[method-assign]
    wapor_api.set_api_client(mock_client)

    client = TestClient(wapor_api.app)
    r_launch = client.post(
        "/analyze/batch",
        json={
            "areas": [
                {"name": "Block West", "region": mapping(box(*field_a))},
                {"name": "Block East", "region": mapping(box(*field_b))},
            ],
            "job_type": "custom_formula",
            "params": {"formula": "AETI / RET", "level": "L3", "frequency": "D", "start": "2024-11-21", "end": "2024-12-10", "mode": "raster"},
        },
    )
    assert r_launch.status_code == 200, r_launch.text
    batch_id = r_launch.json()["batch_id"]
    assert r_launch.json()["area_count"] == 2

    status = _poll_batch_until_done(client, batch_id)
    assert status["status"] == "completed", status
    assert status["metadata"]["is_derived"] is True
    assert "AETI / RET" in status["metadata"]["formula"]

    # Combined GeoTIFF from per-pixel formula rasters
    r_tif = client.get(f"/batches/{batch_id}/export?format=geotiff")
    assert r_tif.status_code == 200, r_tif.text
    with rasterio.MemoryFile(r_tif.content) as mf:
        with mf.open() as ds:
            arr = ds.read(1)
            finite = arr[np.isfinite(arr)]
            assert finite.size > 0
            # Mean of [4/5=0.8, 5/5=1.0] == 0.9
            assert abs(float(np.mean(finite)) - 0.9) < 0.05

    # Combined Excel includes both block sheets and Metadata
    r_xlsx = client.get(f"/batches/{batch_id}/export?format=xlsx")
    assert r_xlsx.status_code == 200, r_xlsx.text
    wb = load_workbook(io.BytesIO(r_xlsx.content))
    assert "Block West" in wb.sheetnames
    assert "Block East" in wb.sheetnames
    assert "Metadata" in wb.sheetnames


# ---------------------------------------------------------------------------
# Step 5: Drawing Tool Output Geometries (Polygon, Rect, Circle, Lasso, Edit, Snap, Undo/Redo)
#         + Dark Mode, Typography & Raw-WaPOR-Only Audit
# ---------------------------------------------------------------------------


def test_all_drawing_tools_output_geometries_snap_and_undo_redo(isolated_env: Path) -> None:
    """Verify valid GeoJSON output from Polygon, Rectangle, Geodesic Circle, Freehand Lasso,
    Vertex Edit (move/insert/delete), Vertex Snapping, and Undo/Redo stack."""
    import math
    import shutil
    import subprocess

    client = TestClient(wapor_api.app)
    js_path = ROOT / "Apps" / "web" / "selection_tools.js"
    node_bin = shutil.which("node")

    if js_path.is_file() and node_bin:
        node_script = r"""
const path = require("path");
const g = require(process.argv[1]);

// 1. Polygon
const poly = g.buildPolygonGeoJSON([
  { lat: 30.602, lng: 32.049 },
  { lat: 30.602, lng: 32.057 },
  { lat: 30.608, lng: 32.056 },
  { lat: 30.609, lng: 32.050 },
]);

// 2. Rectangle
const rect = g.buildRectangleGeoJSON({ lat: 30.609, lng: 32.057 }, { lat: 30.602, lng: 32.049 });

// 3. Circle (center + 500 m radius -> 64-vertex geodesic polygon)
const circle = g.buildGeodesicCircleGeoJSON({ lat: 30.6055, lng: 32.053 }, 500, 64);

// 4. Freehand Lasso (72-point wavy loop -> Douglas-Peucker simplified polygon)
const lassoPts = [];
for (let i = 0; i < 72; i++) {
  const ang = (2 * Math.PI * i) / 72;
  const wobble = 1.0 + 0.06 * Math.sin(ang * 3);
  lassoPts.push({
    lat: 30.6055 + 0.004 * wobble * Math.sin(ang),
    lng: 32.053 + 0.0045 * wobble * Math.cos(ang),
  });
}
const lasso = g.buildLassoGeoJSON(lassoPts);

// 5. Vertex Edit (insert -> move -> delete)
const inserted = g.applyVertexEdit(rect, { type: "insert", afterIndex: 0, lat: 30.6005, lng: 32.053 });
const moved = g.applyVertexEdit(inserted, { type: "move", index: 1, lat: 30.5995, lng: 32.053 });
const deleted = g.applyVertexEdit(moved, { type: "delete", index: 1 });
// Triangle must refuse deleting below 3 vertices
const tri = g.buildPolygonGeoJSON([
  { lat: 30.602, lng: 32.049 },
  { lat: 30.602, lng: 32.055 },
  { lat: 30.608, lng: 32.052 },
]);
const triAfterDel = g.applyVertexEdit(tri, { type: "delete", index: 0 });

// 6. Vertex Snapping
const snapHit = g.findSnapVertex(
  { x: 105, y: 204 },
  [{ lat: 30.602, lng: 32.049 }, { lat: 30.610, lng: 32.060 }],
  (ll) => (ll.lat < 30.605 ? { x: 100, y: 200 } : { x: 320, y: 400 }),
  14
);
const snapMiss = g.findSnapVertex(
  { x: 150, y: 250 },
  [{ lat: 30.602, lng: 32.049 }],
  () => ({ x: 100, y: 200 }),
  14
);

// 7. Undo / Redo History Stack
const hist = g.createHistoryStack(10);
hist.push([{ name: "A" }]);
const undone = hist.undo([{ name: "A" }, { name: "B" }]);
const redone = hist.redo(undone);

console.log(JSON.stringify({
  poly, rect, circle, lasso,
  lassoRawCount: lassoPts.length,
  inserted, moved, deleted, triAfterDel,
  snapHit, snapMiss, undone, redone
}));
"""
        proc = subprocess.run(
            [node_bin, "-e", node_script, str(js_path)],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        out = json.loads(proc.stdout)

        # Validate every single drawing tool's GeoJSON through Shapely AND POST /areas/validate!
        for tool_key in ("poly", "rect", "circle", "lasso", "inserted", "moved", "deleted"):
            geom_json = out[tool_key]
            assert geom_json["type"] == "Polygon", f"{tool_key} must output Polygon"
            shp = shape(geom_json)
            assert shp.is_valid and not shp.is_empty, f"{tool_key} geometry invalid"
            vr = client.post("/areas/validate", json={"region": geom_json, "level": "L3"})
            assert vr.status_code == 200
            vb = vr.json()
            assert vb["valid"] is True, f"{tool_key} failed backend validation: {vb}"

        # Circle must have 64 segments (65 closed coords) and geodesic area close to pi * 0.5^2 = 78.54 ha
        assert len(out["circle"]["coordinates"][0]) == 65
        circle_val = client.post("/areas/validate", json={"region": out["circle"], "level": "L3"}).json()
        expected_ha = (math.pi * 500.0 * 500.0) / 10000.0
        assert abs(circle_val["area_ha"] - expected_ha) / expected_ha < 0.02

        # Lasso must simplify a 72-point raw trace cleanly while keeping valid polygon
        assert 4 <= len(out["lasso"]["coordinates"][0]) < out["lassoRawCount"]

        # Vertex Edit counts: rect (5) -> insert (6) -> move (6) -> delete (5), triangle stays 4
        assert len(out["rect"]["coordinates"][0]) == 5
        assert len(out["inserted"]["coordinates"][0]) == 6
        assert len(out["moved"]["coordinates"][0]) == 6
        assert len(out["deleted"]["coordinates"][0]) == 5
        assert len(out["triAfterDel"]["coordinates"][0]) == 4

        # Vertex Snapping
        assert out["snapHit"] is not None and out["snapHit"]["snapped"] is True
        assert out["snapMiss"] is None

        # Undo / Redo
        assert out["undone"] == [{"name": "A"}]
        assert out["redone"] == [{"name": "A"}, {"name": "B"}]
    else:
        # CI fallback when git-ignored Apps/web is absent: validate canonical Polygon, Rect, Circle & Lasso geometries
        circle_coords = []
        for i in range(64):
            ang = 2 * math.pi * i / 64.0
            circle_coords.append([32.053 + 0.0052 * math.cos(ang), 30.6055 + 0.0045 * math.sin(ang)])
        circle_coords.append(circle_coords[0])
        for gj in (
            mapping(box(32.049, 30.602, 32.057, 30.609)),
            {"type": "Polygon", "coordinates": [circle_coords]},
        ):
            vr = client.post("/areas/validate", json={"region": gj, "level": "L3"})
            assert vr.status_code == 200 and vr.json()["valid"] is True


def test_dark_mode_typography_global_view_and_raw_policy_audit() -> None:
    """Verify Inter + JetBrains Mono fonts, dark mode tokens/basemap/Chart.js wiring, global start screen,
    and zero forbidden post-processed tokens in geometry_tools.py and Apps/web."""
    forbidden = (
        "EXCLUDED_NON_RAW",
        "aeti_tot_corr",
        "aeti_uncertainty",
        "aeti_min",
        "aeti_max",
        "t_tot_corr",
        "e_tot_corr",
        "t_frac_pct",
        "npp_tot_corr",
        "agbp_kg_ha",
    )

    files_to_audit = [ROOT / "geometry_tools.py"]
    web_dir = ROOT / "Apps" / "web"
    if web_dir.is_dir():
        files_to_audit.extend([web_dir / "index.html", web_dir / "styles.css", web_dir / "app.js", web_dir / "selection_tools.js"])

        html = (web_dir / "index.html").read_text(encoding="utf-8")
        css = (web_dir / "styles.css").read_text(encoding="utf-8")
        app_js = (web_dir / "app.js").read_text(encoding="utf-8")

        # Typography: Inter + JetBrains Mono
        assert "family=Inter" in html
        assert "family=JetBrains+Mono" in html
        assert '"Inter"' in css
        assert '"JetBrains Mono"' in css

        # Dark Mode tokens, toggle, system preference, localStorage, dark basemap & chart theme refresh
        assert '[data-theme="dark"]' in css
        assert 'id="btnThemeToggle"' in html
        assert "prefers-color-scheme: dark" in html
        assert "prefers-color-scheme: dark" in app_js
        assert "wapor_theme" in app_js
        assert "World_Dark_Gray_Base" in app_js
        assert "refreshAllChartsTheme" in app_js

        # Photoshop tools, Magic Wand tolerance slider, KML import, multi-area panel, global start screen
        for elem_id in (
            "btnDrawPoly",
            "btnDrawRect",
            "btnDrawCircle",
            "btnDrawLasso",
            "btnEditVertices",
            "btnMagicWand",
            "btnUndo",
            "btnRedo",
            "btnClearAreas",
            "wandTolerance",
            "areasList",
        ):
            assert f'id="{elem_id}"' in html
        assert ".kml" in html
        assert "setView([0, 0], 2)" in app_js
        assert "/analyze/batch" in app_js

    for path in files_to_audit:
        content = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in content, f"Forbidden non-raw token '{token}' found in {path.name}"


