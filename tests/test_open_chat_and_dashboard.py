"""Tests for open interactive chat (Q&A, typo auto-correction, out-of-scope guidance,
missing-area actions), batch conversational guards, Interactive Dashboard web assets,
and the PC setup & usage guide in README.md."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def isolated_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Provide a FastAPI TestClient wired to an isolated temporary SQLite database."""
    import api as wapor_api
    import db as wapor_db

    db_url = f"sqlite:///{(tmp_path / 'open_chat_test.db').as_posix()}"
    monkeypatch.setenv("WAPOR_DATABASE_URL", db_url)
    monkeypatch.delenv("WAPOR_API_TOKEN", raising=False)
    wapor_db.reset_db_engine()
    wapor_db.init_db(db_url)
    wapor_api._JOBS_STORE.clear()
    return TestClient(wapor_api.app)


def test_open_chat_greetings_help_and_dashboard_command(isolated_api: TestClient) -> None:
    """Greetings, capability queries, and 'open dashboard' return direct conversational replies and persist to DB."""
    sid = "sess_open_greet"

    r_hi = isolated_api.post("/chat", json={"message": "hello", "session_id": sid})
    assert r_hi.status_code == 200
    d_hi = r_hi.json()
    assert d_hi["reply_mode"] == "direct_reply"
    assert "MCP tools" in d_hi["assistant_message"]
    assert len(d_hi["suggested_actions"]) >= 3

    r_help = isolated_api.post("/chat", json={"message": "what can this app do?", "session_id": sid})
    assert r_help.status_code == 200
    assert r_help.json()["reply_mode"] == "direct_reply"
    assert "Interactive Dashboard" in r_help.json()["assistant_message"]

    r_dash = isolated_api.post("/chat", json={"message": "open dashboard", "session_id": sid})
    assert r_dash.status_code == 200
    d_dash = r_dash.json()
    assert d_dash["reply_mode"] == "direct_reply"
    assert d_dash["ui_action"] == "open_dashboard"

    # Verify conversation history was persisted in the database
    r_hist = isolated_api.get(f"/chat/history?session_id={sid}")
    assert r_hist.status_code == 200
    assert r_hist.json()["count"] == 6  # 3 user + 3 assistant messages


@pytest.mark.parametrize(
    "prompt,expected_substring",
    [
        ("what is AETI?", "L3-AETI-D"),
        ("explain T/AETI", "is_derived: true"),
        ("difference between L1 L2 L3", "57 verified raw variables"),
        ("what is uniformity CU and DUlq?", "Christiansen Uniformity"),
        ("how to export to QGIS?", "GeoTIFF"),
    ],
)
def test_open_chat_concept_and_variable_explanations(
    isolated_api: TestClient,
    prompt: str,
    expected_substring: str,
) -> None:
    """Conceptual and variable-definition questions are answered directly from verified catalog knowledge."""
    r = isolated_api.post("/chat", json={"message": prompt, "session_id": "sess_explain"})
    assert r.status_code == 200
    body = r.json()
    assert body["reply_mode"] == "direct_reply"
    assert expected_substring in body["assistant_message"]
    assert isinstance(body["suggested_actions"], list) and len(body["suggested_actions"]) >= 1


@pytest.mark.parametrize(
    "prompt,expected_oos_id,expected_action_id",
    [
        ("calculate wheat yield in tons/ha", "crop_yield_soil_chem", "ts_npp"),
        ("predict rainfall forecast for next week", "weather_forecast", "ts_pcp"),
        ("download Sentinel-2 RGB and NDVI imagery", "optical_imagery_ndvi", "derived_t_over_aeti"),
        ("measure groundwater aquifer depth", "groundwater_hydraulics", "ts_rsm"),
        ("apply 0.78 bias correction to override raw", "bias_correction_policy", "custom_formula"),
    ],
)
def test_open_chat_honest_out_of_scope_corrections(
    isolated_api: TestClient,
    prompt: str,
    expected_oos_id: str,
    expected_action_id: str,
) -> None:
    """Out-of-scope requests are corrected honestly with clickable raw FAO WaPOR v3 alternatives."""
    r = isolated_api.post("/chat", json={"message": prompt, "session_id": "sess_oos"})
    assert r.status_code == 200
    body = r.json()
    assert body["reply_mode"] == "direct_reply"
    assert body["out_of_scope_id"] == expected_oos_id
    assert "Correction / What you can run here:" in body["assistant_message"]
    action_ids = [a.get("suggestion_id") for a in body["suggested_actions"]]
    assert expected_action_id in action_ids


def test_open_chat_typo_autocorrection_and_missing_area_guidance(isolated_api: TestClient) -> None:
    """Misspelled prompts auto-correct transparently, and missing study areas return guided actions instead of HTTP 400."""
    # Missing area + misspelled evapotranspiration
    r = isolated_api.post(
        "/chat",
        json={"message": "calculat evapotrnspiration", "session_id": "sess_typo"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["reply_mode"] == "need_area"
    assert body["correction_note"] is not None
    assert "evapotranspiration" in body["correction_note"].lower()
    assert body["matched_intent"]["matched_suggestion_id"] == "ts_aeti"
    action_types = [a.get("action_type") for a in body["suggested_actions"]]
    assert "load_sample_and_run" in action_types
    assert "activate_tool" in action_types

    # Additional typo resolutions (checked directly via router with has_area=True)
    import suggestions as wapor_suggestions

    r_unif = wapor_suggestions.analyze_open_chat_message("check unifromity", has_area=True)
    assert r_unif["reply_mode"] == "job"
    assert r_unif["intent"]["job_type"] == "weakpoints"
    assert "uniformity" in (r_unif["correction_note"] or "").lower()

    r_gs = wapor_suggestions.analyze_open_chat_message("groth stags", has_area=True)
    assert r_gs["reply_mode"] == "job"
    assert r_gs["intent"]["job_type"] == "growth_stages"
    assert "growth" in (r_gs["correction_note"] or "").lower()


def test_open_chat_off_topic_and_multi_area_batch_conversational_guard(isolated_api: TestClient) -> None:
    """Off-topic chatter never launches bogus jobs, and multi-area batch routes conversational prompts cleanly."""
    r_joke = isolated_api.post("/chat", json={"message": "tell me a funny joke about tractors", "session_id": "sess_off"})
    assert r_joke.status_code == 200
    d_joke = r_joke.json()
    assert d_joke["reply_mode"] == "direct_reply"
    assert "job_id" not in d_joke
    assert len(d_joke["suggested_actions"]) >= 3

    poly_a = {"type": "Polygon", "coordinates": [[[35.910, 33.800], [35.916, 33.800], [35.916, 33.806], [35.910, 33.806], [35.910, 33.800]]]}
    poly_b = {"type": "Polygon", "coordinates": [[[35.918, 33.800], [35.924, 33.800], [35.924, 33.806], [35.918, 33.806], [35.918, 33.800]]]}

    r_batch_q = isolated_api.post(
        "/analyze/batch",
        json={
            "areas": [{"name": "Block A", "region": poly_a}, {"name": "Block B", "region": poly_b}],
            "message": "what is T/AETI?",
        },
    )
    assert r_batch_q.status_code == 200
    assert r_batch_q.json()["reply_mode"] == "direct_reply"
    assert "batch_id" not in r_batch_q.json()

    r_batch_oos = isolated_api.post(
        "/analyze/batch",
        json={
            "areas": [{"name": "Block A", "region": poly_a}, {"name": "Block B", "region": poly_b}],
            "message": "calculate wheat yield in tons/ha",
        },
    )
    assert r_batch_oos.status_code == 200
    assert r_batch_oos.json()["reply_mode"] == "direct_reply"
    assert r_batch_oos.json()["out_of_scope_id"] == "crop_yield_soil_chem"


def test_interactive_dashboard_assets_readme_guide_and_raw_policy_audit(isolated_api: TestClient) -> None:
    """Verify Interactive Dashboard UI routes, README PC setup & user guide, and strict raw-WaPOR-only compliance."""
    r_root = isolated_api.get("/")
    assert r_root.status_code == 200
    html = r_root.text
    for expected_id in (
        'id="btnOpenDashboard"',
        'id="dashboardOverlay"',
        'id="dashMainChart"',
        'id="dashTableSearch"',
        'id="dashResultTabs"',
        "/static/dashboard.js",
    ):
        assert expected_id in html, f"Missing Dashboard element {expected_id} in index.html"

    r_dash_js = isolated_api.get("/static/dashboard.js")
    assert r_dash_js.status_code == 200
    for fn_name in ("window.WaPORDashboard", "recordSingleResult", "recordBatchResult", "downloadVisibleTableCsv", "downloadChartPng"):
        assert fn_name in r_dash_js.text

    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for guide_marker in (
        "Complete PC Setup & User Guide",
        "conda env create -f environment.yml",
        "alembic upgrade head",
        "http://127.0.0.1:8000",
        "Interactive Analytics Dashboard",
        "Magic Wand",
        "Troubleshooting Common PC Issues",
    ):
        assert guide_marker in readme_text, f"Missing README guide section: {guide_marker}"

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
    for target in (
        REPO_ROOT / "Apps" / "web" / "dashboard.js",
        REPO_ROOT / "Apps" / "web" / "app.js",
        REPO_ROOT / "Apps" / "web" / "index.html",
        REPO_ROOT / "Apps" / "web" / "styles.css",
        REPO_ROOT / "suggestions.py",
        REPO_ROOT / "api.py",
        REPO_ROOT / "README.md",
    ):
        content = target.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok not in content, f"Forbidden post-processed token '{tok}' found in {target.name}"
