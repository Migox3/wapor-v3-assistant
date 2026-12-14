"""Automated tests for the WaPOR Chat + Map Assistant database, MCP suggestions, jobs, and exports."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import time

import pytest
import sqlalchemy as sa

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import db as wapor_db  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Database, Alembic Migrations, Provenance Metadata & TTL/Cap Cleanup
# ---------------------------------------------------------------------------


def test_alembic_migrations_db_crud_and_ttl_pruning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Alembic migrations create PostgreSQL/SQLite-ready tables, store provenance metadata, and enforce TTL/max_jobs."""
    db_file = tmp_path / "test_wapor.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("WAPOR_DATABASE_URL", db_url)

    engine = wapor_db.reset_db_engine(db_url=db_url)
    insp = sa.inspect(engine)
    tables = set(insp.get_table_names())
    assert {"study_areas", "analysis_jobs", "chat_messages", "alembic_version"}.issubset(tables)

    # Verify PostgreSQL URL normalization helper
    monkeypatch.setenv("WAPOR_DATABASE_URL", "postgres://user:pass@db.example.com:5432/wapor")
    assert wapor_db.get_database_url() == "postgresql+psycopg://user:pass@db.example.com:5432/wapor"
    monkeypatch.setenv("WAPOR_DATABASE_URL", db_url)

    # Insert StudyArea, AnalysisJob (with strict raw-WaPOR-only metadata), and ChatMessage
    now = datetime.now(timezone.utc)
    now_ts = time.time()
    with wapor_db.get_db_session() as session:
        area = wapor_db.StudyArea(
            id="area_bekaa_01",
            name="Bekaa Test Farm",
            description="Irrigated parcel",
            geometry_geojson={
                "type": "Polygon",
                "coordinates": [[[35.90, 33.80], [35.92, 33.80], [35.92, 33.82], [35.90, 33.82], [35.90, 33.80]]],
            },
            bbox_wgs84=[35.90, 33.80, 35.92, 33.82],
            centroid_lon=35.91,
            centroid_lat=33.81,
            area_km2=4.11,
            area_ha=411.0,
            source_crs="EPSG:4326",
            created_at=now,
            updated_at=now,
        )
        session.add(area)
        session.flush()

        meta = wapor_db.extract_job_metadata(
            "derived",
            {"start": "2024-03-01", "end": "2024-04-30"},
            {
                "indicator_name": "Transpiration Fraction (T / AETI)",
                "source_variables": ["L3-T-D", "L3-AETI-D"],
                "formula": "T / AETI",
                "is_derived": True,
                "unit": "fraction (0-1)",
                "actual_period": {"start": "2024-03-01", "end": "2024-04-30"},
            },
        )
        job_fresh = wapor_db.AnalysisJob(
            job_id="job_fresh_01",
            area_id="area_bekaa_01",
            job_type="derived",
            user_prompt="calculate transpiration fraction",
            mcp_tool_name="compute_derived_indicator",
            status="completed",
            params_json={"indicator_id": "T_OVER_AETI"},
            steps_json=[{"step": 1, "message": "Done"}],
            result_json={"mean": 0.78},
            dataset=meta["dataset"],
            period_start=meta["period_start"],
            period_end=meta["period_end"],
            source_variables_json=meta["source_variables"],
            formula=meta["formula"],
            is_derived=meta["is_derived"],
            unit=meta["unit"],
            created_at=now,
            created_at_ts=now_ts - 5.0,
            completed_at=now,
            completed_at_ts=now_ts - 2.0,
        )
        job_expired = wapor_db.AnalysisJob(
            job_id="job_expired_01",
            area_id="area_bekaa_01",
            job_type="timeseries",
            status="completed",
            params_json={"variable": "L3-AETI-D"},
            steps_json=[],
            result_json={"mean": 4.2},
            dataset="L3-AETI-D",
            period_start="2024-01-01",
            period_end="2024-01-31",
            source_variables_json=["L3-AETI-D"],
            formula="raw L3-AETI-D (pixel * scale_factor + offset)",
            is_derived=False,
            unit="mm/day",
            created_at=now,
            created_at_ts=now_ts - 7200.0,
            completed_at=now,
            completed_at_ts=now_ts - 7190.0,
        )
        session.add_all([job_fresh, job_expired])
        session.flush()
        session.add(
            wapor_db.ChatMessage(
                id="msg_01",
                session_id="sess_a",
                area_id="area_bekaa_01",
                job_id="job_fresh_01",
                role="user",
                content="calculate transpiration fraction",
                created_at=now,
            )
        )

    # Verify read-back of stored provenance metadata
    with wapor_db.get_db_session() as session:
        loaded = session.get(wapor_db.AnalysisJob, "job_fresh_01")
        assert loaded is not None
        status_dict = loaded.to_status_dict()
        assert status_dict["metadata"]["dataset"] == "Transpiration Fraction (T / AETI)"
        assert status_dict["metadata"]["period_start"] == "2024-03-01"
        assert status_dict["metadata"]["period_end"] == "2024-04-30"
        assert status_dict["metadata"]["source_variables"] == ["L3-T-D", "L3-AETI-D"]
        assert status_dict["metadata"]["formula"] == "T / AETI"
        assert status_dict["metadata"]["is_derived"] is True

    # Prune with 60s TTL -> job_expired_01 evicted, job_fresh_01 retained
    evicted = wapor_db.prune_jobs_db(now_ts=now_ts, ttl_seconds=60.0, max_jobs=10)
    assert evicted == ["job_expired_01"]

    with wapor_db.get_db_session() as session:
        assert session.get(wapor_db.AnalysisJob, "job_expired_01") is None
        assert session.get(wapor_db.AnalysisJob, "job_fresh_01") is not None
        # Chat message remains cleanly linked to surviving job
        assert session.get(wapor_db.ChatMessage, "msg_01") is not None

    # Verify Alembic downgrade -> upgrade roundtrip works cleanly
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(wapor_db.ALEMBIC_INI_PATH))
    cfg.set_main_option("script_location", str(wapor_db.MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", db_url)
    wapor_db.reset_db_engine(db_url=db_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    wapor_db.reset_db_engine(db_url=db_url)


# ---------------------------------------------------------------------------
# 2. MCP-Driven Autocomplete Suggestions & Natural-Language Chat Intent Parser
# ---------------------------------------------------------------------------


def test_mcp_driven_suggestions_autocomplete_and_intent_resolution() -> None:
    """Verify suggestions come dynamically from real server.mcp tools, rank 'calcul...' cleanly, and resolve intents."""
    import asyncio
    import server as wapor_server
    import suggestions as wapor_suggestions

    real_mcp_tools = {t.name for t in asyncio.run(wapor_server.mcp.list_tools())}
    all_sug = wapor_suggestions.build_mcp_suggestions(preferred_level="L3")
    assert len(all_sug) >= 15

    # Every suggestion MUST map to a real registered MCP tool and have a non-empty one-line explanation
    for item in all_sug:
        assert item["mcp_tool"] in real_mcp_tools, f"Suggestion '{item['label']}' points to unknown MCP tool '{item['mcp_tool']}'"
        assert isinstance(item["one_line_explanation"], str) and len(item["one_line_explanation"]) > 15
        assert "\n" not in item["one_line_explanation"]

    # Typing "calcul" should surface evapotranspiration, water productivity, and uniformity (CU / DUlq)
    calc_matches = wapor_suggestions.search_suggestions("calcul", preferred_level="L3", limit=12)
    calc_labels = [m["label"].lower() for m in calc_matches]
    assert any("evapotranspiration" in lbl for lbl in calc_labels)
    assert any("water productivity" in lbl for lbl in calc_labels)
    assert any("uniformity" in lbl and "cu" in lbl for lbl in calc_labels)
    # Check raw vs derived labeling is accurate
    et_item = next(m for m in calc_matches if m["id"] == "ts_aeti")
    assert et_item["is_derived"] is False
    assert et_item["source_variables"] == ["L3-AETI-D"]

    wp_item = next(m for m in calc_matches if m["id"] == "derived_biomass_wp")
    assert wp_item["is_derived"] is True
    assert wp_item["source_variables"] == ["L3-NPP-D", "L3-AETI-D"]

    # Chat intent resolution maps clicked suggestions and free text cleanly
    intent_et = wapor_suggestions.resolve_chat_intent(
        "calculate evapotranspiration from 2024-12-01 to 2025-02-28", preferred_level="L3"
    )
    assert intent_et["mcp_tool"] == "get_timeseries"
    assert intent_et["job_type"] == "timeseries"
    assert intent_et["params"]["variable"] == "L3-AETI-D"
    assert intent_et["params"]["start"] == "2024-12-01"
    assert intent_et["params"]["end"] == "2025-02-28"

    intent_unif = wapor_suggestions.resolve_chat_intent("calculate uniformity (CU / DUlq) and weak zones")
    assert intent_unif["mcp_tool"] == "analyze_spatial_weakpoints"
    assert intent_unif["job_type"] == "weakpoints"
    assert intent_unif["is_derived"] is True


# ---------------------------------------------------------------------------
# 3. Suggestions Endpoint, Chat Job Flow, Map Overlays & All 4 Export Formats
# ---------------------------------------------------------------------------


def _seed_synthetic_cache_for_api(cache_dir: Path, bbox_wgs84: list[float]) -> None:
    """Write small realistic 20 m synthetic WaPOR v3 GeoTIFF stacks (L3-AETI-D & L3-T-D) into cache_dir."""
    import json
    import geopandas as gpd
    import numpy as np
    import rasterio
    from rasterio.transform import Affine
    from shapely.geometry import box

    cache_dir.mkdir(parents=True, exist_ok=True)
    poly_utm = gpd.GeoSeries([box(*bbox_wgs84)], crs="EPSG:4326").to_crs("EPSG:32636").iloc[0]
    minx, miny, maxx, maxy = poly_utm.bounds
    px = 20.0
    cols = max(16, int(np.ceil((maxx - minx) / px)) + 4)
    rows = max(16, int(np.ceil((maxy - miny) / px)) + 4)
    tf = Affine(px, 0.0, minx - 40.0, 0.0, -px, maxy + 40.0)

    dekads = [
        {"start_date": "2024-12-01", "end_date": "2024-12-10", "number_of_days": 10},
        {"start_date": "2024-12-11", "end_date": "2024-12-20", "number_of_days": 10},
        {"start_date": "2024-12-21", "end_date": "2024-12-31", "number_of_days": 11},
        {"start_date": "2025-01-01", "end_date": "2025-01-10", "number_of_days": 10},
    ]
    r_idx, c_idx = np.indices((rows, cols))
    checker = ((r_idx + c_idx) % 2 == 0).astype(np.float64)

    for var_code, base_val, weak_val, dtype, nodata in (
        ("L3-AETI-D", 4.8, 1.9, "int16", -9999.0),
        ("L3-T-D", 3.9, 1.1, "uint8", 255.0),
    ):
        ckey = f"{var_code}_ENO_2024-12-01_2025-01-10_apitest"
        bands_arr = []
        for _ in dekads:
            arr = base_val + np.where(checker > 0, 0.12, -0.12)
            # Plant a persistent 3x3 weak spot near center
            cr, cc = rows // 2, cols // 2
            arr[cr - 1 : cr + 2, cc - 1 : cc + 2] = weak_val
            bands_arr.append(np.rint(arr / 0.1).astype(dtype))

        with rasterio.open(
            cache_dir / f"{ckey}.tif",
            "w",
            driver="GTiff",
            height=rows,
            width=cols,
            count=len(bands_arr),
            dtype=dtype,
            crs="EPSG:32636",
            transform=tf,
            nodata=nodata,
        ) as dst:
            dst.scales = tuple(0.1 for _ in bands_arr)
            dst.offsets = tuple(0.0 for _ in bands_arr)
            for idx, b in enumerate(bands_arr, start=1):
                dst.write(b, idx)

        (cache_dir / f"{ckey}.meta.json").write_text(
            json.dumps(
                {
                    "cache_key": ckey,
                    "variable": var_code,
                    "l3_region_used": "ENO",
                    "l3_region_caption": "East Nile Delta",
                    "requested_period": {"start": "2024-12-01", "end": "2025-01-10"},
                    "bbox_wgs84": bbox_wgs84,
                    "area_km2": 0.45,
                    "download_date": "2026-12-01T00:00:00Z",
                    "bands": [
                        {
                            "start_date": d["start_date"],
                            "end_date": d["end_date"],
                            "number_of_days": d["number_of_days"],
                            "source_filename": f"{var_code}.{d['start_date']}.tif",
                        }
                        for d in dekads
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )


def test_suggestions_chat_job_flow_map_layers_and_all_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end FastAPI test: /suggestions, /areas DB CRUD, /chat -> SSE -> /map-layer, and GeoJSON/Shapefile/GeoTIFF/XLSX exports."""
    import io
    import json
    import zipfile

    from fastapi.testclient import TestClient
    import geopandas as gpd
    from openpyxl import load_workbook
    import rasterio
    from rasterio.io import MemoryFile

    import api as wapor_api
    from wapor_client import WaPORClient

    db_url = f"sqlite:///{(tmp_path / 'api_flow.db').as_posix()}"
    monkeypatch.setenv("WAPOR_DATABASE_URL", db_url)
    monkeypatch.delenv("WAPOR_API_TOKEN", raising=False)
    wapor_db.reset_db_engine(db_url=db_url)
    with wapor_api._JOBS_LOCK:
        wapor_api._JOBS_STORE.clear()

    cache_dir = tmp_path / "synthetic_api_cache"
    bbox = [32.049, 30.602, 32.055, 30.607]
    _seed_synthetic_cache_for_api(cache_dir, bbox)

    client_obj = WaPORClient(cache_dir=cache_dir, allow_file_paths=False)

    def _mock_get_timeseries(**kwargs):
        var = kwargs["variable"]
        is_t = var.endswith("-T-D")
        vals = [3.7, 3.8, 3.9, 3.6] if is_t else [4.7, 4.8, 4.9, 4.6]
        return {
            "variable": var,
            "unit": "mm/day",
            "is_derived": False,
            "source_variables": [var],
            "formula": f"raw {var} (pixel * scale_factor + offset)",
            "actual_period": {"start": "2024-12-01", "end": "2025-01-10"},
            "region": {
                "bbox_wgs84": bbox,
                "area_km2": 0.32,
                "area_ha": 32.0,
                "centroid_lon": 32.052,
                "centroid_lat": 30.6045,
                "l3_region_used": "ENO",
            },
            "data": [
                {"start_date": "2024-12-01", "end_date": "2024-12-10", "number_of_days": 10, "value": vals[0], "valid_pixel_count": 320},
                {"start_date": "2024-12-11", "end_date": "2024-12-20", "number_of_days": 10, "value": vals[1], "valid_pixel_count": 320},
                {"start_date": "2024-12-21", "end_date": "2024-12-31", "number_of_days": 11, "value": vals[2], "valid_pixel_count": 320},
                {"start_date": "2025-01-01", "end_date": "2025-01-10", "number_of_days": 10, "value": vals[3], "valid_pixel_count": 320},
            ],
        }

    monkeypatch.setattr(client_obj, "get_timeseries", _mock_get_timeseries)
    wapor_api.set_api_client(client_obj)
    api = TestClient(wapor_api.app)

    # 1. Live MCP-driven /suggestions endpoint
    r_sug = api.get("/suggestions", params={"q": "calcul", "level": "L3"})
    assert r_sug.status_code == 200
    sug_data = r_sug.json()
    assert sug_data["count"] >= 3
    labels = [s["label"].lower() for s in sug_data["suggestions"]]
    assert any("evapotranspiration" in lbl for lbl in labels)
    assert any("water productivity" in lbl for lbl in labels)
    assert any("uniformity" in lbl for lbl in labels)
    assert all(s.get("one_line_explanation") for s in sug_data["suggestions"])

    # 2. Save a study area in DB via POST /areas and list it via GET /areas
    r_area = api.post(
        "/areas",
        json={"name": "Nile Demo Parcel", "description": "Test field", "region": bbox},
    )
    assert r_area.status_code == 200
    area_id = r_area.json()["id"]
    assert r_area.json()["area_ha"] > 0

    r_areas = api.get("/areas")
    assert r_areas.status_code == 200
    assert any(a["id"] == area_id for a in r_areas.json()["areas"])

    # 3. Run TWO chat flows: (a) derived T/AETI fraction AND (b) spatial uniformity & weak zones
    for prompt, expected_type, expected_sheets in (
        ("calculate transpiration fraction (T / AETI)", "derived", {"T_OVER_AETI", "Metadata"}),
        ("calculate uniformity (CU / DUlq) and weak zones", "weakpoints", {"L3-AETI-D", "L3-T-D", "T_fraction", "Persistent_Weak_Zones", "Metadata"}),
    ):
        r_chat = api.post(
            "/chat",
            json={
                "message": prompt,
                "area_id": area_id,
                "level": "L3",
                "start": "2024-12-01",
                "end": "2025-01-10",
                "session_id": "test_sess",
            },
        )
        assert r_chat.status_code == 200
        chat_body = r_chat.json()
        job_id = chat_body["job_id"]
        assert chat_body["job_type"] == expected_type

        # Wait for completion via SSE
        r_sse = api.get(f"/jobs/{job_id}/events")
        assert r_sse.status_code == 200
        assert '"type": "done"' in r_sse.text

        # Verify persisted DB metadata (dataset, dates, source_variables, formula, is_derived)
        r_status = api.get(f"/jobs/{job_id}")
        assert r_status.status_code == 200
        st = r_status.json()
        assert st["status"] == "completed"
        assert st["metadata"]["is_derived"] is True
        assert len(st["metadata"]["source_variables"]) >= 2
        assert st["metadata"]["formula"]
        assert st["metadata"]["period_start"] == "2024-12-01"

        # Verify /map-layer returns a valid base64 PNG raster overlay + legend + vector GeoJSON
        r_map = api.get(f"/jobs/{job_id}/map-layer")
        assert r_map.status_code == 200
        ml = r_map.json()
        assert ml["raster_overlay"] is not None
        assert ml["raster_overlay"]["image_url"].startswith("data:image/png;base64,")
        assert len(ml["raster_overlay"]["bounds"]) == 2
        assert len(ml["raster_overlay"]["color_stops"]) == 5
        assert ml["vector_geojson"]["type"] == "FeatureCollection"
        assert len(ml["vector_geojson"]["features"]) >= 1

        # Export 1: GeoJSON
        r_gj = api.get(f"/jobs/{job_id}/result", params={"format": "geojson"})
        assert r_gj.status_code == 200
        gj = json.loads(r_gj.content.decode("utf-8"))
        assert gj["type"] == "FeatureCollection"
        assert len(gj["features"]) >= 1
        assert gj["metadata"]["is_derived"] is True

        # Export 2: Zipped ESRI Shapefile (.shp, .shx, .dbf, .prj)
        r_shp = api.get(f"/jobs/{job_id}/result", params={"format": "shapefile"})
        assert r_shp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_shp.content), "r") as zf:
            names = set(zf.namelist())
            assert any(n.endswith(".shp") for n in names)
            assert any(n.endswith(".dbf") for n in names)
            assert any(n.endswith(".prj") for n in names)
            assert "METADATA.json" in names
            shp_dir = tmp_path / f"shp_check_{job_id}"
            zf.extractall(shp_dir)
            shp_file = next(shp_dir.glob("*.shp"))
            gdf = gpd.read_file(shp_file)
            assert len(gdf) >= 1
            assert gdf.crs is not None and gdf.crs.to_epsg() == 4326

        # Export 3: GeoTIFF raster
        r_tif = api.get(f"/jobs/{job_id}/result", params={"format": "geotiff"})
        assert r_tif.status_code == 200
        with MemoryFile(r_tif.content) as mem:
            with mem.open() as src:
                assert src.width > 0 and src.height > 0
                assert src.crs is not None
                arr = src.read(1)
                assert arr.size > 0

        # Export 4: Multi-sheet Excel (.xlsx) — one sheet per indicator + Metadata sheet
        r_xlsx = api.get(f"/jobs/{job_id}/result", params={"format": "xlsx"})
        assert r_xlsx.status_code == 200
        wb = load_workbook(io.BytesIO(r_xlsx.content))
        assert expected_sheets.issubset(set(wb.sheetnames))
        meta_ws = wb["Metadata"]
        meta_kv = {str(meta_ws.cell(r, 1).value): str(meta_ws.cell(r, 2).value) for r in range(2, meta_ws.max_row + 1)}
        assert meta_kv["is_derived"] == "True"
        assert "L3-AETI-D" in meta_kv["source_variables"]
        assert "FAO" in meta_kv["fao_attribution"]

    # 4. Verify chat history persisted in DB
    r_hist = api.get("/chat/history", params={"session_id": "test_sess"})
    assert r_hist.status_code == 200
    assert r_hist.json()["count"] == 4  # 2 user + 2 assistant messages

    # 5. Verify area deletion works cleanly
    r_del = api.delete(f"/areas/{area_id}")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True


# ---------------------------------------------------------------------------
# 4. Web UI Serving, Static Path-Traversal Guard & Raw-WaPOR-Only Audit
# ---------------------------------------------------------------------------


def test_web_app_routes_and_raw_policy_across_new_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Chat+Map HTML/static routes serve cleanly, reject path traversal, and obey the raw-WaPOR-only policy."""
    from fastapi.testclient import TestClient
    import api as wapor_api

    monkeypatch.delenv("WAPOR_API_TOKEN", raising=False)
    api = TestClient(wapor_api.app)

    r_root = api.get("/")
    assert r_root.status_code == 200
    assert "WaPOR v3 Assistant" in r_root.text
    assert 'id="suggestionsPopover"' in r_root.text
    assert 'id="chatInput"' in r_root.text

    r_js = api.get("/static/app.js")
    assert r_js.status_code == 200
    assert "/suggestions" in r_js.text

    r_css = api.get("/static/styles.css")
    assert r_css.status_code == 200

    r_samples = api.get("/sample-areas")
    assert r_samples.status_code == 200
    assert r_samples.json()["count"] >= 2

    # Static path traversal must never serve backend Python source
    r_trav = api.get("/static/..%2F..%2Fapi.py")
    assert r_trav.status_code in (400, 404)

    # Raw-WaPOR-only audit across all newly added modules and web assets
    forbidden_tokens = (
        "EXCLUDED_NON_RAW",
        "excluded_non_raw",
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
    for path in (
        REPO_ROOT / "db.py",
        REPO_ROOT / "suggestions.py",
        REPO_ROOT / "exports.py",
        REPO_ROOT / "Apps" / "web" / "index.html",
        REPO_ROOT / "Apps" / "web" / "styles.css",
        REPO_ROOT / "Apps" / "web" / "app.js",
    ):
        assert path.is_file(), f"Missing expected file: {path}"
        content = path.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok not in content, f"Forbidden post-processed token '{tok}' found in {path.name}"



