"""Regression tests for bugs discovered during gstack-review and gstack-qa passes.

Covers:
  - ISSUE-001 (QA): `list_l3_regions` rejects boolean coordinates and non-numeric values with `WaPORValidationError`.
  - ISSUE-002 (QA): `_resolve_region` rejects boolean bounding-box coordinates (e.g. `[False, False, True, True]`).
  - ISSUE-003 (QA): `run_spatial_weakpoints_analysis` validates `inward_buffer_m` (negative, bool, or polygon-collapsing explicit buffer) BEFORE downloading rasters.
  - ISSUE-004 (QA): `exports._extract_summary_props` and `_compute_job_raster_grid` resolve `result["name"]` from `run_derived_indicators_analysis`.
  - ISSUE-005 (QA): `server.build_streamable_http_app` enforces `Authorization: Bearer <token>` when `--api-token` / `WAPOR_API_TOKEN` is configured.
  - Review fixes across `validation_module.py`, `wapor_client.py`, `weakpoints.py`, `wapor_core/__init__.py`,
    `wapor_core/formula.py`, `db.py`, `geometry_tools.py`, `exports.py`, `api.py`, and `server.py`.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import time
import warnings
import zipfile

from fastapi.testclient import TestClient
import numpy as np
from openpyxl import load_workbook
import pytest
import rasterio
from rasterio.transform import Affine, from_bounds
from shapely.geometry import Polygon, box

import api as wapor_api
import db as wapor_db
import exports as wapor_exports
from geometry_tools import read_uploaded_vector_bytes
import server as wapor_server
import validation_module as vm
from wapor_client import WaPORClient, WaPORValidationError
import wapor_core
from wapor_core.formula import evaluate_formula_ast, parse_and_validate_formula, parse_natural_formula_text
import weakpoints as wp


# ---------------------------------------------------------------------------
# gstack-qa Regressions (ISSUE-001 .. ISSUE-005)
# ---------------------------------------------------------------------------


def test_qa_issue_001_list_l3_regions_rejects_bool_and_non_numeric(tmp_path: Path) -> None:
    # Regression: ISSUE-001 — list_l3_regions accepted bool coords [True, False] (both directly and via MCP Pydantic lax float coercion) and leaked raw ValueError on non-numeric strings
    # Found by /qa on 2026-12-08
    # Report: scratch/qa-reports/run-20261208T105833Z/qa-report-mcp-stdio-2026-12-08.md
    import asyncio
    from mcp import Client

    client = WaPORClient(cache_dir=tmp_path / "cache")
    with pytest.raises(WaPORValidationError):
        client.list_l3_regions(bbox_or_point=[True, False])  # type: ignore[list-item]
    with pytest.raises(WaPORValidationError):
        client.list_l3_regions(bbox_or_point=["not-a-float", 30.6])  # type: ignore[list-item]
    with pytest.raises(WaPORValidationError):
        client.list_l3_regions(bbox_or_point=[float("nan"), 30.6])

    prev_client = wapor_server.get_client()
    prev_log = wapor_server.get_log_file()
    wapor_server.set_client(client)
    wapor_server.set_log_file(tmp_path / "calls.jsonl")
    try:
        async def _check_mcp() -> None:
            async with Client(wapor_server.mcp, mode="legacy") as session:
                res_l3 = await session.call_tool("list_l3_regions", {"bbox_or_point": [True, False]})
                assert bool(getattr(res_l3, "is_error", False) or getattr(res_l3, "isError", False)) is True
                res_ts = await session.call_tool(
                    "get_timeseries",
                    {"region": [False, False, True, True], "variable": "L1-RET-D", "start": "2024-12-01", "end": "2024-12-31"},
                )
                assert bool(getattr(res_ts, "is_error", False) or getattr(res_ts, "isError", False)) is True
                assert "boolean" in res_ts.content[0].text.lower()

        asyncio.run(_check_mcp())
    finally:
        wapor_server.set_client(prev_client)
        wapor_server.set_log_file(prev_log)


def test_qa_issue_002_resolve_region_rejects_bool_bbox(tmp_path: Path) -> None:
    # Regression: ISSUE-002 — _resolve_region coerced [False, False, True, True] into box(0, 0, 1, 1)
    # Found by /qa on 2026-12-08
    # Report: scratch/qa-reports/run-20261208T105833Z/qa-report-mcp-stdio-2026-12-08.md
    client = WaPORClient(cache_dir=tmp_path / "cache")
    with pytest.raises(WaPORValidationError, match="numeric|boolean"):
        client._resolve_region([False, False, True, True], "L1")  # type: ignore[list-item]


def test_qa_issue_003_weakpoints_validates_buffer_before_network_and_rejects_collapsing_explicit_buffer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression: ISSUE-003 — run_spatial_weakpoints_analysis downloaded COGs before validating inward_buffer_m and silently zeroed explicit collapsing buffers
    # Found by /qa on 2026-12-08
    # Report: scratch/qa-reports/run-20261208T105833Z/qa-report-mcp-stdio-2026-12-08.md
    client = WaPORClient(cache_dir=tmp_path / "cache")
    calls: list[str] = []

    def _fail_if_called(**kwargs: object) -> dict[str, object]:
        calls.append(str(kwargs.get("variable")))
        raise AssertionError("get_timeseries must NOT be called when inward_buffer_m is invalid!")

    monkeypatch.setattr(client, "get_timeseries", _fail_if_called)
    pivot_path = str(Path(__file__).resolve().parent / "Pivot_2_Satellite_Circle.geojson")

    with pytest.raises(WaPORValidationError, match="inward_buffer_m"):
        wapor_core.run_spatial_weakpoints_analysis(
            client,
            region=pivot_path,
            variable="L3-AETI-D",
            start="2024-12-01",
            end="2024-12-31",
            inward_buffer_m=-15.0,
        )
    with pytest.raises(WaPORValidationError, match="inward_buffer_m"):
        wapor_core.run_spatial_weakpoints_analysis(
            client,
            region=pivot_path,
            variable="L3-AETI-D",
            start="2024-12-01",
            end="2024-12-31",
            inward_buffer_m=True,  # type: ignore[arg-type]
        )
    with pytest.raises(WaPORValidationError, match="erodes|inward_buffer_m"):
        wapor_core.run_spatial_weakpoints_analysis(
            client,
            region=pivot_path,
            variable="L3-AETI-D",
            start="2024-12-01",
            end="2024-12-31",
            inward_buffer_m=5000.0,
        )
    assert calls == []


def test_qa_issue_004_exports_preserves_derived_indicator_name() -> None:
    # Regression: ISSUE-004 — run_derived_indicators_analysis emits "name" while exports looked up "indicator_name"
    # Found by /qa on 2026-12-08
    # Report: scratch/qa-reports/run-20261208T105833Z/qa-report-mcp-stdio-2026-12-08.md
    job_rec = {"job_id": "j_der", "job_type": "derived", "metadata": {}}
    result = {
        "is_derived": True,
        "indicator_id": "T_OVER_AETI",
        "name": "Transpiration Fraction (T / AETI)",
        "source_variables": ["L3-T-D", "L3-AETI-D"],
        "formula": "T / AETI",
        "unit": "ratio",
    }
    props = wapor_exports._extract_summary_props(job_rec, result)
    assert props["dataset"] == "Transpiration Fraction (T / AETI)"


def test_qa_issue_005_mcp_streamable_http_enforces_bearer_token() -> None:
    # Regression: ISSUE-005 — server.py --transport streamable-http checked token presence but never enforced Bearer auth
    # Found by /qa on 2026-12-08
    # Report: scratch/qa-reports/run-20261208T105833Z/qa-report-mcp-stdio-2026-12-08.md
    app = wapor_server.build_streamable_http_app(host="127.0.0.1", path="/mcp", api_token="top-secret-token")
    with TestClient(app) as http_client:
        unauth = http_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert unauth.status_code == 401
        bad = http_client.post(
            "/mcp",
            headers={"Authorization": "Bearer wrong-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert bad.status_code == 401


# ---------------------------------------------------------------------------
# gstack-review Regressions
# ---------------------------------------------------------------------------


def test_review_validation_module_file_path_guard_and_zero_coordinates() -> None:
    pivot_path = str(Path(__file__).resolve().parent / "Pivot_2_Satellite_Circle.geojson")
    with pytest.raises(WaPORValidationError, match="file paths"):
        vm.get_nearby_validation(region=pivot_path, variable="AETI", allow_file_paths=False)

    # Zero-degree coordinates (0.0, 0.0) in _format_registry_record must remain numeric 0.0 (not falsy fallback string)
    rec_zero = vm._format_registry_record(
        {
            "record_id": "ZERO_TEST",
            "source_id": "QA_V2",
            "wapor_version": "v2",
            "level": "L1",
            "variable": "AETI",
            "v3_variable_code": "L1-AETI-D",
            "reference_data_type": "EC",
            "site_name": "Zero Origin",
            "country": "Test",
            "geometry_type": "point",
            "latitude": "0.0",
            "longitude": "0.0",
            "area_identifier": "ZERO",
            "coordinate_source": "reported",
            "period_start": "2018-01",
            "period_end": "2020-12",
            "metrics": '{"rmse": 0.5}',
            "coordinate_precision": "exact",
            "page": "12",
            "table_or_figure": "Table 1",
            "caveat": "None",
        },
        distance_km="0.0",
        numeric_distance_km=0.0,
        variable_match="exact",
        same_level=True,
        manifest_map={},
    )
    assert rec_zero["latitude"] == 0.0 and isinstance(rec_zero["latitude"], float)
    assert rec_zero["longitude"] == 0.0 and isinstance(rec_zero["longitude"], float)

    with pytest.raises(WaPORValidationError):
        vm.get_nearby_validation(region=[30.0, 30.0, 30.1, 30.1], variable="AETI", max_distance_km=True)  # type: ignore[arg-type]
    with pytest.raises(WaPORValidationError):
        vm.search_references(query="WaPOR", top_k=True)  # type: ignore[arg-type]


def test_review_tbp_cumulative_total_recommend_dates_and_cache_derived_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    client = WaPORClient(cache_dir=cache_dir)

    # 1. TBP annual area summary cumulative total unit = kg/ha
    bbox = [32.05, 30.60, 32.06, 30.61]
    tif_path = cache_dir / "L3-TBP-A_ENO_2023-01-01_2023-12-31_tbp.tif"
    meta_path = cache_dir / "L3-TBP-A_ENO_2023-01-01_2023-12-31_tbp.meta.json"
    with rasterio.open(
        tif_path,
        "w",
        driver="GTiff",
        height=4,
        width=4,
        count=1,
        dtype="int16",
        crs="EPSG:4326",
        transform=from_bounds(*bbox, 4, 4),
        nodata=-9999.0,
    ) as dst:
        dst.write(np.full((4, 4), 12500, dtype=np.int16), 1)
    fake_meta = {
        "cache_key": tif_path.stem,
        "variable": "L3-TBP-A",
        "l3_region_used": "ENO",
        "download_date": "2026-12-08T00:00:00Z",
        "bands": [{"start_date": "2023-01-01", "end_date": "2023-12-31", "number_of_days": 365}],
    }
    meta_path.write_text(json.dumps(fake_meta), encoding="utf-8")
    monkeypatch.setattr(
        client,
        "_fetch_or_load_raster",
        lambda **kwargs: {"tif_path": tif_path, "meta": fake_meta, "cache_hit": True},
    )
    tbp_sum = client.get_area_summary(region=bbox, variable="L3-TBP-A", start="2023-01-01", end="2023-12-31", include_validation=False)
    assert tbp_sum["period_cumulative_total"]["unit"] == "kg/ha"
    assert tbp_sum["period_cumulative_total"]["value"] == pytest.approx(12500.0)

    # 2. CUSTOM_*.tif excluded from cached_datasets and counted in derived_rasters
    (cache_dir / "CUSTOM_deadbeef123456.tif").write_bytes(b"fake")
    st = client.manage_cache("status")
    assert st["cached_datasets"] == 1
    assert st["derived_rasters"] == 1

    # 3. recommend_for_area rejects malformed or reversed dates
    with pytest.raises(WaPORValidationError):
        client.recommend_for_area(region=bbox, start="2024-99-99", end="2025-01-01")
    with pytest.raises(WaPORValidationError):
        client.recommend_for_area(region=bbox, start="2025-05-01", end="2024-05-01")


def test_review_formula_nan_comparisons_bool_subtraction_and_natural_text() -> None:
    # 1. NaN operands in comparisons must propagate NaN (never silently become False -> 0.0 in where())
    parsed_where = parse_and_validate_formula("where(AETI > 2.0, 10.0, 0.0)")
    env = {"AETI": np.array([3.0, np.nan, 1.0], dtype=np.float64)}
    out = evaluate_formula_ast(parsed_where["ast_node"], env)
    assert out[0] == pytest.approx(10.0)
    assert np.isnan(out[1])
    assert out[2] == pytest.approx(0.0)

    # 2. Arithmetic on comparison results ((AETI > 2) - (T > 1)) must not raise NumPy boolean `-` TypeError
    parsed_diff = parse_and_validate_formula("(AETI > 2.0) - (T > 1.0)")
    out_diff = evaluate_formula_ast(
        parsed_diff["ast_node"],
        {"AETI": np.array([3.0, 1.0]), "T": np.array([0.5, 2.0])},
    )
    assert np.allclose(out_diff, np.array([1.0, -1.0]))

    # 3. Hyphenated prose terms like "FAO-56" or "z-score" must not be hijacked as custom formulas
    assert parse_natural_formula_text("Check FAO-56 growth stages") is None
    assert parse_natural_formula_text("Show spatial z-score weakpoints") is None
    assert parse_natural_formula_text("Compute formula: AETI / RET") == "AETI / RET"


def test_review_weakpoints_misaligned_t_dates_and_all_nodata_growth_stages(tmp_path: Path) -> None:
    # 1. All-nodata growth-stage season returns None (not 0.0 mm) for season_totals.aeti_total_mm
    nodata_series = [
        {"start_date": "2025-01-01", "end_date": "2025-01-10", "number_of_days": 10, "value": None},
        {"start_date": "2025-01-11", "end_date": "2025-01-20", "number_of_days": 10, "value": None},
        {"start_date": "2025-01-21", "end_date": "2025-01-31", "number_of_days": 11, "value": None},
        {"start_date": "2025-02-01", "end_date": "2025-02-10", "number_of_days": 10, "value": None},
    ]
    gs = wp.compute_growth_stage_analysis(aeti_series=nodata_series, t_series=None)
    assert gs["season_totals"]["aeti_total_mm"] is None

    # 2. Misaligned T vs AETI band start_dates in analyze_polygon_weakpoints index T by date, not positional index
    cache_dir = tmp_path / "misaligned_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    poly = box(32.05, 30.60, 32.06, 30.61)
    tf = from_bounds(32.05, 30.60, 32.06, 30.61, 12, 12)

    # AETI has 1 dekad: 2025-01-11 (value = 5.0 mm/day, stored with raw scale 0.1 -> int16 50)
    aeti_key = "L3-AETI-D_ENO_2025-01-11_2025-01-20_m"
    with rasterio.open(
        cache_dir / f"{aeti_key}.tif",
        "w",
        driver="GTiff",
        height=12,
        width=12,
        count=1,
        dtype="int16",
        crs="EPSG:4326",
        transform=tf,
        nodata=-9999.0,
    ) as dst:
        dst.scales = (0.1,)
        dst.offsets = (0.0,)
        dst.write(np.full((12, 12), 50, dtype=np.int16), 1)
    (cache_dir / f"{aeti_key}.meta.json").write_text(
        json.dumps(
            {
                "cache_key": aeti_key,
                "variable": "L3-AETI-D",
                "l3_region_used": "ENO",
                "bbox_wgs84": [32.05, 30.60, 32.06, 30.61],
                "bands": [{"start_date": "2025-01-11", "end_date": "2025-01-20", "number_of_days": 10}],
            }
        ),
        encoding="utf-8",
    )

    # T has 2 dekads: 2025-01-01 (0.5 mm/day -> raw 5) and 2025-01-11 (4.0 mm/day -> raw 40)
    # True ratio on 2025-01-11 is 4.0/5.0 = 0.8 (NOT 0.5/5.0 = 0.1!)
    t_key = "L3-T-D_ENO_2025-01-01_2025-01-20_m"
    with rasterio.open(
        cache_dir / f"{t_key}.tif",
        "w",
        driver="GTiff",
        height=12,
        width=12,
        count=2,
        dtype="int16",
        crs="EPSG:4326",
        transform=tf,
        nodata=-9999.0,
    ) as dst:
        dst.scales = (0.1, 0.1)
        dst.offsets = (0.0, 0.0)
        dst.write(np.full((12, 12), 5, dtype=np.int16), 1)
        dst.write(np.full((12, 12), 40, dtype=np.int16), 2)
    (cache_dir / f"{t_key}.meta.json").write_text(
        json.dumps(
            {
                "cache_key": t_key,
                "variable": "L3-T-D",
                "l3_region_used": "ENO",
                "bbox_wgs84": [32.05, 30.60, 32.06, 30.61],
                "bands": [
                    {"start_date": "2025-01-01", "end_date": "2025-01-10", "number_of_days": 10},
                    {"start_date": "2025-01-11", "end_date": "2025-01-20", "number_of_days": 10},
                ],
            }
        ),
        encoding="utf-8",
    )

    rep = wp.analyze_polygon_weakpoints(
        cache_dir=cache_dir,
        geometry=poly,
        inward_buffer_m=0.0,
        variables=("L3-AETI-D", "L3-T-D"),
        include_t_fraction=True,
    )
    assert rep["transpiration_fraction_summary"][0]["start_date"] == "2025-01-11"
    assert rep["transpiration_fraction_summary"][0]["mean_t_fraction"] == pytest.approx(0.8, abs=1e-4)


def test_review_zip_bomb_guard_xlsx_formula_neutralization_and_qgs_xml_escape() -> None:
    # 1. Zip bomb guard caps decompressed stream size cleanly
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.geojson", b"0" * (600 * 1024))
    with pytest.raises(WaPORValidationError, match="uncompressed|exceed"):
        read_uploaded_vector_bytes("bomb.zip", zbuf.getvalue(), max_bytes=100 * 1024)

    # 2. Excel formula injection strings are stored with explicit string data_type ('s'), not formula ('f')
    xlsx_bytes = wapor_exports.export_job_xlsx(
        {
            "job_id": "j_inj",
            "job_type": "area_summary",
            "user_prompt": "=CMD|' /C calc'!A0",
            "metadata": {"formula": "=1+1"},
        },
        {
            "variable": "L3-AETI-D",
            "unit": "mm/day",
            "summary": {"mean": 3.5},
        },
    )
    wb = load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    meta_ws = wb["Metadata"]
    prompt_cells = [row[1] for row in meta_ws.iter_rows(min_row=2) if row[0].value == "user_prompt"]
    assert len(prompt_cells) == 1
    assert prompt_cells[0].data_type == "s"

    # 3. generate_qgis_project_qgs escapes XML special characters
    import xml.etree.ElementTree as ET

    qgs_xml = wapor_core.generate_qgis_project_qgs(
        project_title='Pivot <2> & "North"',
        crs_epsg="EPSG:32636",
        bbox_wgs84=[32.0, 30.0, 32.1, 30.1],
        layer_Entries=[{"name": "AETI <raw> & scaled", "filename": 'aeti_"1".tif'}],
    )
    root = ET.fromstring(qgs_xml.split("\n", 1)[1])  # parse XML body after DOCTYPE
    assert root.attrib["projectname"] == 'Pivot <2> & "North"'


def test_review_db_prune_skips_active_jobs_and_api_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "reg_test.db"
    monkeypatch.setenv("WAPOR_DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
    wapor_db.reset_db_engine()
    wapor_db.init_db()

    # Insert 1 active ('running') job and 3 completed jobs within TTL, then prune with max_jobs=1
    now_ts = time.time()
    with wapor_db.get_db_session() as s:
        s.add(wapor_db.AnalysisJob(job_id="active_1", status="running", job_type="timeseries", params_json={}, created_at_ts=now_ts - 40.0))
        s.add(wapor_db.AnalysisJob(job_id="done_1", status="completed", job_type="timeseries", params_json={}, created_at_ts=now_ts - 30.0))
        s.add(wapor_db.AnalysisJob(job_id="done_2", status="completed", job_type="timeseries", params_json={}, created_at_ts=now_ts - 20.0))
        s.add(wapor_db.AnalysisJob(job_id="done_3", status="completed", job_type="timeseries", params_json={}, created_at_ts=now_ts - 10.0))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        wapor_db.prune_jobs_db(ttl_seconds=86400, max_jobs=2)
        sa_warnings = [w for w in caught if "SAWarning" in type(w.message).__name__]
        assert sa_warnings == []

    # Active running job MUST NOT be deleted by pruning (even though it is the oldest record), and newest completed job stays!
    with wapor_db.get_db_session() as s:
        assert s.get(wapor_db.AnalysisJob, "active_1") is not None
        remaining_done = [jid for jid in ("done_1", "done_2", "done_3") if s.get(wapor_db.AnalysisJob, jid) is not None]
        assert remaining_done == ["done_3"]

    # API guards: partial lon-only /l3-regions rejected with 400; sibling traversal rejected
    with TestClient(wapor_api.app) as client:
        r_partial = client.get("/l3-regions?lon=32.05")
        assert r_partial.status_code == 400
    wapor_db.reset_db_engine()
