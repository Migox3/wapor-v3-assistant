"""Tests for the persisted `equations` DB table, Alembic migration 0003,
API endpoints, chat autocomplete suggestions with `info` & source citations,
conceptual Q&A explanations, and AST formula validation on raw FAO WaPOR v3 variables.
"""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Iterator

from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import api as wapor_api
import db as wapor_db
from equations_catalog import DEFAULT_EQUATIONS
import suggestions as wapor_suggestions
from wapor_core import preview_custom_formula


EXPECTED_CODES = {
    "TBP",
    "AGB",
    "Y",
    "WPb",
    "WP",
    "BF",
    "ETc",
    "AD",
    "Pe",
    "RWS",
    "CF",
    "Ig",
    "CV",
    "rETi",
}


@pytest.fixture()
def isolated_eq_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Fresh SQLite DB per test initialized via Alembic migrations (including 0003_add_equations_table)."""
    db_file = tmp_path / "test_equations.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("WAPOR_DATABASE_URL", db_url)
    monkeypatch.delenv("WAPOR_API_TOKEN", raising=False)

    wapor_db.reset_db_engine(db_url=db_url)
    with wapor_api._JOBS_LOCK:
        wapor_api._JOBS_STORE.clear()

    client = TestClient(wapor_api.app)
    yield client

    with wapor_api._JOBS_LOCK:
        wapor_api._JOBS_STORE.clear()


def test_alembic_0003_seeds_all_14_equations_with_sources(isolated_eq_api: TestClient) -> None:
    r = isolated_eq_api.get("/equations")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == len(DEFAULT_EQUATIONS) == 14

    codes = {eq["code"] for eq in body["equations"]}
    assert codes == EXPECTED_CODES

    for eq in body["equations"]:
        assert eq["formula_display"].strip()
        assert eq["description"].strip()
        assert eq["source_citation"].strip()
        assert eq["is_derived"] is True
        assert isinstance(eq["required_wapor_vars"], list) and len(eq["required_wapor_vars"]) >= 1

    # Single equation detail lookup by code (case-insensitive) and by id
    r_bf = isolated_eq_api.get("/equations/bf")
    assert r_bf.status_code == 200
    bf = r_bf.json()
    assert bf["code"] == "BF"
    assert "T / AETI" in bf["formula_display"]
    assert "Bastiaanssen" in bf["source_citation"]

    r_missing = isolated_eq_api.get("/equations/NOT_A_REAL_EQ")
    assert r_missing.status_code == 404


def test_post_equation_persists_in_db_and_surfaces_in_suggestions(isolated_eq_api: TestClient) -> None:
    payload = {
        "code": "EF",
        "name": "Evaporation Fraction (EF)",
        "category": "Irrigation Performance",
        "formula_display": "EF = E / AETI",
        "formula_engine": "E / AETI",
        "required_wapor_vars": ["E", "AETI"],
        "parameters": [],
        "unit": "dimensionless",
        "description": "Fraction of actual evapotranspiration lost to bare-soil evaporation.",
        "interpretation": "Lower EF means less non-beneficial soil water loss.",
        "source_citation": "FAO WaPOR v3 Methodology Manual (2024).",
        "source_notes": "Pure raw FAO WaPOR v3 E and AETI.",
        "computable_mode": "formula",
        "mcp_tool": "compute_custom_formula",
        "keywords": ["evaporation fraction", "ef", "soil loss"],
        "priority": 88,
    }
    r_post = isolated_eq_api.post("/equations", json=payload)
    assert r_post.status_code == 200
    assert r_post.json()["saved"] is True
    assert r_post.json()["equation"]["code"] == "EF"

    # Immediately queryable in /suggestions with full `info` and `source_citation`
    r_sug = isolated_eq_api.get("/suggestions", params={"q": "EF", "limit": 10})
    assert r_sug.status_code == 200
    sugs = r_sug.json()["suggestions"]
    assert sugs[0]["equation_code"] == "EF"
    assert sugs[0]["info"]["source_citation"] == "FAO WaPOR v3 Methodology Manual (2024)."
    assert sugs[0]["info"]["formula_display"] == "EF = E / AETI"


@pytest.mark.parametrize(
    "query,expected_code,expected_source_sub",
    [
        ("TBP", "TBP", "FAO"),
        ("beneficial fraction", "BF", "Bastiaanssen"),
        ("adequacy", "AD", "Bastiaanssen"),
        ("effective precipitation", "Pe", "Brouwer"),
        ("RWS", "RWS", "Levine"),
        ("consumed fraction", "CF", "Perry"),
        ("gross irrigation", "Ig", "FAO-56"),
        ("rETi", "rETi", "Karimi"),
        ("WPb", "WPb", "FAO"),
        ("ETc", "ETc", "Allen"),
        ("CV", "CV", "Molden"),
    ],
)
def test_suggestions_return_db_equations_with_info_and_source(
    isolated_eq_api: TestClient,
    query: str,
    expected_code: str,
    expected_source_sub: str,
) -> None:
    r = isolated_eq_api.get("/suggestions", params={"q": query, "level": "L3", "limit": 12})
    assert r.status_code == 200
    items = r.json()["suggestions"]
    assert len(items) >= 1

    # Every suggestion in chat must carry an `info` object with description & source_citation for the UI info icon
    for it in items:
        assert isinstance(it.get("info"), dict)
        assert it["info"].get("description")
        assert it["info"].get("source_citation")

    matched = [it for it in items if it.get("equation_code") == expected_code]
    assert matched, f"Expected equation {expected_code} for query '{query}', got {[i.get('id') for i in items]}"
    assert expected_source_sub.lower() in matched[0]["info"]["source_citation"].lower()


def test_open_chat_explains_db_equations_with_source(isolated_eq_api: TestClient) -> None:
    for q, expected_sub in [
        ("what is RWS?", "Levine"),
        ("explain Consumed Fraction", "Perry"),
        ("what is Gross Irrigation Requirement?", "FAO-56"),
        ("explain Effective Precipitation", "0.8"),
    ]:
        r = isolated_eq_api.post("/chat", json={"message": q, "session_id": "eq_explain_test"})
        assert r.status_code == 200
        body = r.json()
        assert body["reply_mode"] == "direct_reply"
        assert expected_sub in body["assistant_message"]
        assert "Source:" in body["assistant_message"]
        assert isinstance(body.get("equation_info"), dict)


def test_all_executable_equation_formulas_pass_ast_safety_engine(isolated_eq_api: TestClient) -> None:
    """Every non-spatial DB equation (with default parameters substituted) must validate cleanly against raw WaPOR v3."""
    eqs = wapor_db.list_equations()
    client = wapor_api.get_api_client()

    checked = 0
    for eq in eqs:
        if eq["computable_mode"] == "spatial":
            continue
        expr = wapor_suggestions._substitute_equation_defaults(eq["formula_engine"], eq.get("parameters") or [])
        assert expr, f"Missing formula_engine for {eq['code']}"
        preview = preview_custom_formula(client, formula=expr, level="L3", frequency="D")
        assert preview["is_derived"] is True
        assert len(preview["source_variables"]) >= 1
        checked += 1

    assert checked == 12


def test_ui_assets_contain_info_icon_and_equation_modal() -> None:
    index_html = (REPO_ROOT / "Apps" / "web" / "index.html").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "Apps" / "web" / "app.js").read_text(encoding="utf-8")
    styles_css = (REPO_ROOT / "Apps" / "web" / "styles.css").read_text(encoding="utf-8")

    assert 'id="equationInfoModal"' in index_html
    assert 'id="eqInfoSource"' in index_html
    assert "suggestion-info-btn" in app_js
    assert "openEquationInfoModal" in app_js
    assert "promptParameterizedEquationCard" in app_js
    assert ".suggestion-info-btn" in styles_css
    assert ".eq-info-modal" in styles_css
