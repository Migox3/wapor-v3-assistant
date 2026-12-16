"""Dynamic MCP-driven autocomplete suggestions and natural-language chat intent parser.

All suggestions are introspected live from the real registered MCP tools on `server.mcp`
combined with the verified FAO WaPOR v3 catalog (`WAPOR3_VARS`) and `DERIVED_INDICATOR_SPECS`
in `wapor_core`. Nothing is hard-coded independently of the MCP server's real capabilities:
if a tool is added or removed on `server.mcp`, the suggestion catalog automatically reflects it.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import re
from typing import Any

from wapordl.variable_descriptions import WAPOR3_VARS

import db as wapor_db
from wapor_client import parse_variable_code
from wapor_core import (
    DERIVED_INDICATOR_SPECS,
    answer_crop_reference_question,
    parse_natural_formula_text,
)

logger = logging.getLogger("wapor_mcp.suggestions")

# Plain-language glosses keyed by verified WaPOR v3 variable stem (used to enrich WAPOR3_VARS metadata)
_STEM_PLAIN_GLOSS: dict[str, tuple[str, str, int, list[str]]] = {
    "AETI": (
        "calculate evapotranspiration (AETI)",
        "Measure total water evaporated from soil and transpired by crops",
        100,
        ["evapotranspiration", "et", "water use", "water consumption", "aeti", "calculate"],
    ),
    "T": (
        "calculate crop transpiration (T)",
        "Measure beneficial water used directly by plant leaves for growth",
        85,
        ["transpiration", "plant water", "canopy", "calculate"],
    ),
    "E": (
        "calculate soil evaporation (E)",
        "Measure non-beneficial water evaporating directly from soil",
        78,
        ["evaporation", "soil loss", "bare soil", "calculate"],
    ),
    "NPP": (
        "calculate biomass growth / net primary production (NPP)",
        "Track daily carbon uptake and crop biomass accumulation",
        82,
        ["biomass", "npp", "carbon", "crop growth", "vegetation", "calculate"],
    ),
    "PCP": (
        "calculate rainfall / precipitation (PCP)",
        "Check total rainfall falling across your study area",
        75,
        ["rainfall", "rain", "precipitation", "pcp", "calculate"],
    ),
    "RET": (
        "calculate reference evapotranspiration (RET)",
        "Check atmospheric evaporative demand (ETO) for crop water comparison",
        70,
        ["reference et", "eto", "atmospheric demand", "ret", "calculate"],
    ),
    "RSM": (
        "calculate relative soil moisture (RSM)",
        "Track root-zone soil moisture saturation from 0 (dry) to 1 (saturated)",
        74,
        ["soil moisture", "moisture", "rsm", "root zone", "calculate"],
    ),
    "I": (
        "calculate canopy interception (I)",
        "Measure rainfall intercepted and evaporated from plant leaves",
        55,
        ["interception", "canopy rain", "calculate"],
    ),
    "TBP": (
        "calculate annual total biomass production (TBP)",
        "Get official FAO seasonal/annual dry matter biomass produced (kg/ha)",
        68,
        ["total biomass", "tbp", "dry matter", "yield", "calculate"],
    ),
    "GBWP": (
        "calculate official annual gross biomass water productivity (GBWP)",
        "Get FAO's direct annual biomass per cubic meter of water consumed (kg/m³)",
        66,
        ["gross biomass", "gbwp", "annual water productivity", "calculate"],
    ),
    "NBWP": (
        "calculate official annual net biomass water productivity (NBWP)",
        "Get FAO's direct annual biomass per cubic meter of transpiration (kg/m³)",
        64,
        ["net biomass", "nbwp", "transpiration productivity", "calculate"],
    ),
}

# Friendly labels + priority weights keyed by DERIVED_INDICATOR_SPECS IDs
_DERIVED_FRIENDLY_META: dict[str, tuple[str, int, list[str]]] = {
    "BIOMASS_WP": (
        "calculate water productivity (GBWP: biomass per m³ of water)",
        96,
        ["water productivity", "biomass water productivity", "wp", "gbwp", "crop per drop", "calculate"],
    ),
    "T_OVER_AETI": (
        "calculate transpiration fraction (T / AETI)",
        92,
        ["transpiration fraction", "beneficial water", "t/aeti", "partitioning", "efficiency", "calculate"],
    ),
    "AETI_OVER_RET": (
        "calculate relative evapotranspiration (AETI / RET)",
        84,
        ["relative evapotranspiration", "crop water adequacy", "kc", "aeti/ret", "calculate"],
    ),
    "WATER_DEFICIT_INDEX": (
        "calculate water deficit / stress index (1 - AETI / RET)",
        80,
        ["water deficit", "water stress", "drought stress", "shortage", "calculate"],
    ),
    "WATER_BALANCE_AETI_MINUS_PCP": (
        "calculate irrigation water balance (AETI - PCP)",
        86,
        ["water balance", "irrigation demand", "blue water", "net irrigation", "aeti-pcp", "calculate"],
    ),
    "E_OVER_AETI": (
        "calculate evaporation loss fraction (E / AETI)",
        72,
        ["evaporation loss", "evaporation fraction", "e/aeti", "non-beneficial", "calculate"],
    ),
    "NET_BIOMASS_WP": (
        "calculate net transpiration water productivity (NBWP: biomass per m³ of T)",
        76,
        ["net water productivity", "nbwp", "transpiration efficiency", "calculate"],
    ),
}


def _inspect_live_mcp_tools() -> list[dict[str, Any]]:
    """Introspect the real registered tools from `server.mcp`."""
    import server as wapor_mcp_server

    mcp_obj = wapor_mcp_server.mcp
    tools_raw: list[Any] = []
    # Prefer synchronous tool manager introspection if available; fall back to asyncio.run(list_tools())
    tool_mgr = getattr(mcp_obj, "_tool_manager", None)
    if tool_mgr is not None and hasattr(tool_mgr, "list_tools"):
        tools_raw = list(tool_mgr.list_tools())
    else:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            tools_raw = list(asyncio.run(mcp_obj.list_tools()))
        else:
            # Inside an existing event loop, run in a tiny worker thread to avoid nested-loop errors
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                tools_raw = list(pool.submit(lambda: asyncio.run(mcp_obj.list_tools())).result(timeout=5.0))

    result: list[dict[str, Any]] = []
    for t in tools_raw:
        name = getattr(t, "name", "")
        desc = (getattr(t, "description", None) or "").strip()
        first_line = next((ln.strip() for ln in desc.splitlines() if ln.strip()), "")
        schema = getattr(t, "inputSchema", None) or getattr(t, "parameters", None) or {}
        if name:
            result.append(
                {
                    "name": name,
                    "description": desc,
                    "first_line": first_line,
                    "schema": schema,
                }
            )
    return result


def _best_variable_code_for_stem(stem: str, preferred_level: str = "L3", preferred_freq: str = "D") -> str | None:
    """Resolve the best real catalog code in `WAPOR3_VARS` for a given stem and preferred level/frequency."""
    norm_lvl = preferred_level.strip().upper()
    if norm_lvl not in ("L1", "L2", "L3"):
        norm_lvl = "L3"
    level_order = [norm_lvl] + [lv for lv in ("L3", "L2", "L1") if lv != norm_lvl]
    freq_order = [preferred_freq] + [fq for fq in ("D", "M", "A", "E") if fq != preferred_freq]
    for lv in level_order:
        for fq in freq_order:
            candidate = f"{lv}-{stem}-{fq}"
            if candidate in WAPOR3_VARS:
                return candidate
    return None


def _short_sentence(text: str, max_len: int = 128) -> str:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        return ""
    if len(clean) <= max_len:
        return clean
    clipped = clean[: max_len - 1].rsplit(" ", 1)[0]
    return clipped.rstrip(",;:") + "…"


def _load_db_equations_safe() -> list[dict[str, Any]]:
    """Load persisted equations from the SQLAlchemy DB without failing if DB isn't pre-initialized."""
    try:
        return wapor_db.list_equations()
    except Exception as exc:
        logger.warning("Could not read equations from DB: %s", exc)
        return []


def _attach_default_info(item: dict[str, Any]) -> dict[str, Any]:
    """Ensure every suggestion carries an `info` payload (what it is + authoritative source) for the UI info icon."""
    if isinstance(item.get("info"), dict) and item["info"].get("source_citation"):
        return item

    is_derived = bool(item.get("is_derived", False))
    src_vars = list(item.get("source_variables") or [])
    formula = item.get("formula") or ""
    cat = item.get("category") or "FAO WaPOR v3"
    mcp_tool = item.get("mcp_tool") or ""

    if is_derived:
        source_citation = (
            "FAO (2020) WaPOR Database Methodology v2/v3; FAO WaPOR v3 Manual (GIS OpenCourseWare, 2024); "
            "Allen et al. (1998) FAO-56."
        )
        source_notes = (
            f"Derived on the fly from raw FAO WaPOR v3 variables ({', '.join(src_vars) if src_vars else 'live catalog'}) "
            "with zero hidden post-processing."
        )
    else:
        source_citation = "FAO WaPOR v3 Official Database (GISMGR 2.0 API, CC BY-NC-SA 3.0 IGO)."
        source_notes = (
            f"Direct raw FAO WaPOR v3 data retrieved via `{mcp_tool}` using official catalog scale factor and offset."
        )

    item["info"] = {
        "code": item.get("equation_code") or item["id"].upper(),
        "name": item["label"],
        "category": cat,
        "formula_display": formula or f"MCP tool: {mcp_tool}()",
        "formula_engine": (item.get("default_params") or {}).get("formula"),
        "required_wapor_vars": src_vars,
        "parameters": [],
        "unit": item.get("unit") or "",
        "description": item.get("one_line_explanation") or "",
        "interpretation": (
            "All values trace directly to official raw FAO WaPOR v3 rasters."
            if not is_derived
            else "Computed transparently from raw FAO WaPOR v3 inputs and labeled is_derived=true in every chart and export."
        ),
        "source_citation": source_citation,
        "source_notes": source_notes,
        "computable_mode": item.get("computable_mode") or ("formula" if is_derived else "raw"),
        "is_derived": is_derived,
    }
    return item


def _substitute_equation_defaults(formula_template: str | None, parameters: list[dict[str, Any]]) -> str | None:
    """Replace `{symbol}` placeholders with parameter default numbers when executing an equation directly."""
    if not formula_template:
        return None
    expr = str(formula_template)
    for p in parameters or []:
        sym = str(p.get("symbol") or "").strip()
        default_val = p.get("default")
        if sym and default_val is not None:
            expr = expr.replace("{" + sym + "}", str(default_val))
    return expr


def build_mcp_suggestions(
    preferred_level: str = "L3",
    *,
    has_area: bool = False,
    loaded_variable: str | None = None,
) -> list[dict[str, Any]]:
    """Dynamically build autocomplete suggestions directly from the live MCP server tool registry."""
    live_tools = _inspect_live_mcp_tools()
    tool_map = {t["name"]: t for t in live_tools}
    suggestions: list[dict[str, Any]] = []
    covered_tools: set[str] = set()

    # 1. Raw variable calculations backed by MCP `get_timeseries`
    if "get_timeseries" in tool_map:
        covered_tools.add("get_timeseries")
        # Discover actual stems present in WAPOR3_VARS dynamically
        available_stems: list[str] = []
        for code in WAPOR3_VARS:
            try:
                stem = parse_variable_code(code)["variable_stem"]
            except ValueError:
                continue
            if stem not in available_stems and not stem.startswith("QUAL"):
                available_stems.append(stem)

        for stem in available_stems:
            code = _best_variable_code_for_stem(stem, preferred_level=preferred_level, preferred_freq="D")
            if code is None:
                continue
            meta = parse_variable_code(code)
            gloss = _STEM_PLAIN_GLOSS.get(stem)
            if gloss:
                label, plain_desc, priority, kws = gloss
                explanation = f"{plain_desc} (raw {code}, {meta['unit']})."
            else:
                label = f"calculate {meta['long_name'].lower()} ({stem})"
                explanation = f"Retrieve raw FAO WaPOR v3 {meta['long_name']} time series ({code}, {meta['unit']})."
                priority = 50
                kws = [stem.lower(), meta["long_name"].lower(), "calculate"]

            suggestions.append(
                {
                    "id": f"ts_{stem.lower()}",
                    "label": label,
                    "one_line_explanation": _short_sentence(explanation),
                    "category": "Raw WaPOR Data",
                    "mcp_tool": "get_timeseries",
                    "job_type": "timeseries",
                    "default_params": {
                        "variable": code,
                        "stat": "mean",
                        "convert_dekad_to_total": False,
                    },
                    "is_derived": False,
                    "source_variables": [code],
                    "formula": f"raw {code} (pixel * scale_factor + offset)",
                    "unit": meta["unit"],
                    "requires_area": True,
                    "priority": priority,
                    "keywords": kws + [code.lower(), stem.lower(), "get_timeseries"],
                }
            )

    # 2. Area summary backed by MCP `get_area_summary`
    if "get_area_summary" in tool_map:
        covered_tools.add("get_area_summary")
        aeti_code = _best_variable_code_for_stem("AETI", preferred_level=preferred_level, preferred_freq="D") or "L3-AETI-D"
        suggestions.append(
            {
                "id": "area_summary_aeti",
                "label": "calculate seasonal total evapotranspiration summary",
                "one_line_explanation": f"Compute period mean, min, max, and cumulative water depth (mm) over your area ({aeti_code}).",
                "category": "Area Summary",
                "mcp_tool": "get_area_summary",
                "job_type": "area_summary",
                "default_params": {"variable": aeti_code},
                "is_derived": False,
                "source_variables": [aeti_code],
                "formula": f"raw {aeti_code} summary + cumulative sum(rate * number_of_days)",
                "unit": "mm/day & mm",
                "requires_area": True,
                "priority": 88,
                "keywords": ["summary", "total", "seasonal", "cumulative", "evapotranspiration", "calculate", "get_area_summary"],
            }
        )

    # 3. Derived indicators backed by MCP `compute_derived_indicator` + DERIVED_INDICATOR_SPECS
    if "compute_derived_indicator" in tool_map:
        covered_tools.add("compute_derived_indicator")
        for ind_id, spec in DERIVED_INDICATOR_SPECS.items():
            num_stem = spec["numerator_stem"]
            den_stem = spec["denominator_stem"]
            var_a = _best_variable_code_for_stem(num_stem, preferred_level=preferred_level, preferred_freq="D") or f"{preferred_level}-{num_stem}-D"
            var_b = _best_variable_code_for_stem(den_stem, preferred_level=preferred_level, preferred_freq="D") or f"{preferred_level}-{den_stem}-D"
            friendly = _DERIVED_FRIENDLY_META.get(ind_id)
            if friendly:
                label, priority, kws = friendly
            else:
                label = f"calculate {spec['name'].lower()}"
                priority = 70
                kws = [ind_id.lower(), spec["name"].lower(), "calculate"]

            suggestions.append(
                {
                    "id": f"derived_{ind_id.lower()}",
                    "label": label,
                    "one_line_explanation": _short_sentence(spec["plain_definition"]),
                    "category": "Derived Indicator",
                    "mcp_tool": "compute_derived_indicator",
                    "job_type": "derived",
                    "default_params": {
                        "indicator_id": ind_id,
                        "level": preferred_level,
                        "frequency": "D",
                    },
                    "is_derived": True,
                    "source_variables": [var_a, var_b],
                    "formula": spec["formula"],
                    "unit": spec["unit"],
                    "requires_area": True,
                    "priority": priority,
                    "keywords": kws + [ind_id.lower(), var_a.lower(), var_b.lower(), "compute_derived_indicator"],
                }
            )

    # 3b. Custom user-defined formula backed by MCP `compute_custom_formula`
    if "compute_custom_formula" in tool_map:
        covered_tools.add("compute_custom_formula")
        aeti_code = _best_variable_code_for_stem("AETI", preferred_level=preferred_level, preferred_freq="D") or "L3-AETI-D"
        suggestions.append(
            {
                "id": "custom_formula",
                "label": "calculate custom formula (e.g. AETI / RET)",
                "one_line_explanation": "Evaluate your own math formula on raw WaPOR v3 variables (+ - * / **, clip, where, sqrt, log).",
                "category": "Custom Formula",
                "mcp_tool": "compute_custom_formula",
                "job_type": "custom_formula",
                "default_params": {
                    "formula": "AETI / RET",
                    "level": preferred_level,
                    "frequency": "D",
                    "mode": "raster",
                },
                "is_derived": True,
                "source_variables": [aeti_code, "L1-RET-D"],
                "formula": "user-defined AST expression over raw WaPOR v3 variables",
                "unit": "propagated or user-defined",
                "requires_area": True,
                "priority": 95,
                "keywords": [
                    "custom",
                    "formula",
                    "expression",
                    "equation",
                    "divide",
                    "multiply",
                    "subtract",
                    "math",
                    "calculate",
                    "compute_custom_formula",
                ],
            }
        )

    # 3c. Persisted database equations (`equations` table) backed by live MCP tools
    db_equations = _load_db_equations_safe()
    for eq in db_equations:
        eq_tool = eq.get("mcp_tool") or "compute_custom_formula"
        if eq_tool not in tool_map:
            continue
        mode = eq.get("computable_mode") or "formula"
        resolved_vars = [
            _best_variable_code_for_stem(stem, preferred_level=preferred_level, preferred_freq="D")
            or f"{preferred_level}-{stem}-D"
            for stem in (eq.get("required_wapor_vars") or [])
        ]
        if mode == "spatial":
            aeti_code = _best_variable_code_for_stem("AETI", preferred_level=preferred_level, preferred_freq="D") or "L3-AETI-D"
            job_type = "weakpoints"
            default_params: dict[str, Any] = {
                "variable": aeti_code,
                "include_t_fraction": True,
                "equation_code": eq["code"],
            }
        else:
            job_type = "custom_formula"
            default_params = {
                "formula": eq.get("formula_engine") or "",
                "level": preferred_level,
                "frequency": "D",
                "mode": "raster",
                "equation_code": eq["code"],
                "parameters": list(eq.get("parameters") or []),
            }

        suggestions.append(
            {
                "id": eq["id"],
                "equation_id": eq["id"],
                "equation_code": eq["code"],
                "computable_mode": mode,
                "label": f"calculate {eq['name']} — {eq['formula_display']}",
                "one_line_explanation": _short_sentence(eq["description"]),
                "category": f"Equation · {eq['category']}",
                "mcp_tool": eq_tool,
                "job_type": job_type,
                "default_params": default_params,
                "is_derived": bool(eq.get("is_derived", True)),
                "source_variables": resolved_vars,
                "formula": eq["formula_display"],
                "unit": eq.get("unit") or "dimensionless",
                "requires_area": True,
                "priority": int(eq.get("priority", 75)),
                "keywords": list(eq.get("keywords") or [])
                + [
                    eq["code"].lower(),
                    eq["name"].lower(),
                    eq["category"].lower(),
                    eq["formula_display"].lower(),
                    "equation",
                    "formula",
                    eq_tool,
                ],
                "info": {
                    "id": eq["id"],
                    "code": eq["code"],
                    "name": eq["name"],
                    "category": eq["category"],
                    "formula_display": eq["formula_display"],
                    "formula_engine": eq.get("formula_engine"),
                    "required_wapor_vars": resolved_vars,
                    "required_wapor_stems": list(eq.get("required_wapor_vars") or []),
                    "parameters": list(eq.get("parameters") or []),
                    "unit": eq.get("unit") or "dimensionless",
                    "description": eq["description"],
                    "interpretation": eq.get("interpretation") or "",
                    "source_citation": eq["source_citation"],
                    "source_notes": eq.get("source_notes") or "",
                    "computable_mode": mode,
                    "is_derived": bool(eq.get("is_derived", True)),
                },
            }
        )

    # 4. Spatial uniformity & weak zones backed by MCP `analyze_spatial_weakpoints`
    if "analyze_spatial_weakpoints" in tool_map:
        covered_tools.add("analyze_spatial_weakpoints")
        aeti_code = _best_variable_code_for_stem("AETI", preferred_level=preferred_level, preferred_freq="D") or "L3-AETI-D"
        t_code = _best_variable_code_for_stem("T", preferred_level=preferred_level, preferred_freq="D") or "L3-T-D"
        suggestions.append(
            {
                "id": "weakpoints_uniformity",
                "label": "calculate uniformity (CU / DUlq) and weak zones",
                "one_line_explanation": "Map persistent low-performing field patches and compute irrigation uniformity (CU, DUlq, CV).",
                "category": "Spatial Diagnostics",
                "mcp_tool": "analyze_spatial_weakpoints",
                "job_type": "weakpoints",
                "default_params": {"variable": aeti_code, "include_t_fraction": True},
                "is_derived": True,
                "source_variables": [aeti_code, t_code],
                "formula": "z = (x - mean) / std; CU = 100*(1 - MAD/mean); DUlq = 100*(low_quarter_mean/mean)",
                "unit": "% & z-score",
                "requires_area": True,
                "priority": 94,
                "keywords": [
                    "uniformity",
                    "cu",
                    "dulq",
                    "du_lq",
                    "cv",
                    "weak",
                    "weakpoints",
                    "weak zones",
                    "anomaly",
                    "hotspot",
                    "calculate",
                    "analyze_spatial_weakpoints",
                ],
            }
        )

    # 5. Growth-stage analysis backed by MCP `analyze_growth_stages`
    if "analyze_growth_stages" in tool_map:
        covered_tools.add("analyze_growth_stages")
        aeti_code = _best_variable_code_for_stem("AETI", preferred_level=preferred_level, preferred_freq="D") or "L3-AETI-D"
        t_code = _best_variable_code_for_stem("T", preferred_level=preferred_level, preferred_freq="D") or "L3-T-D"
        suggestions.append(
            {
                "id": "growth_stages",
                "label": "analyze crop growth stages (establishment to senescence)",
                "one_line_explanation": "Split the season into 4 crop growth phases with per-phase water use (AETI, T) and T/AETI.",
                "category": "Season Phenology",
                "mcp_tool": "analyze_growth_stages",
                "job_type": "growth_stages",
                "default_params": {"level": preferred_level},
                "is_derived": True,
                "source_variables": [aeti_code, t_code],
                "formula": "phase_total = sum(rate_mm_day * number_of_days); T/AETI = phase_T / phase_AETI",
                "unit": "mm & %",
                "requires_area": True,
                "priority": 87,
                "keywords": [
                    "growth stages",
                    "phenology",
                    "establishment",
                    "development",
                    "peak",
                    "senescence",
                    "season",
                    "calculate",
                    "analyze_growth_stages",
                ],
            }
        )

    # 6. Live WaPOR version & resolution recommendation backed by MCP `recommend_wapor_setup`
    if "recommend_wapor_setup" in tool_map:
        covered_tools.add("recommend_wapor_setup")
        suggestions.append(
            {
                "id": "recommend_setup",
                "label": "recommend best WaPOR version and resolution",
                "one_line_explanation": "Check live WaPOR v2/v3 coverage and recommend the best resolution (L1, L2, or 20 m L3) for your area.",
                "category": "Coverage & Setup",
                "mcp_tool": "recommend_wapor_setup",
                "job_type": "recommend",
                "default_params": {},
                "is_derived": False,
                "source_variables": [],
                "formula": "Live FAO GISMGR 2.0 catalog intersection & pixel density check",
                "unit": "catalog",
                "requires_area": True,
                "priority": 90,
                "keywords": [
                    "recommend",
                    "resolution",
                    "version",
                    "coverage",
                    "l1",
                    "l2",
                    "l3",
                    "which wapor",
                    "available data",
                    "recommend_wapor_setup",
                ],
            }
        )

    # 7. Validation & Reference tools directly from `server.mcp`
    _utility_specs: dict[str, tuple[str, str, str, bool, int, list[str]]] = {
        "get_nearby_validation": (
            "check nearby FAO validation accuracy",
            "Find the closest published FAO WaPOR field validation studies and error metrics.",
            "Validation",
            True,
            62,
            ["validation", "accuracy", "ground truth", "error", "fao"],
        ),
        "list_variables": (
            "list available WaPOR v3 variables",
            "Browse all 57 verified raw FAO WaPOR v3 datasets, units, and resolutions.",
            "Catalog",
            False,
            60,
            ["list", "variables", "catalog", "datasets", "codes"],
        ),
        "list_l3_regions": (
            "list high-resolution 20 m Level-3 regions",
            "See all 37 irrigated areas with 20 m FAO WaPOR Level-3 coverage.",
            "Catalog",
            False,
            58,
            ["l3", "regions", "20m", "high resolution", "coverage"],
        ),
        "search_references": (
            "search FAO-56 and WaPOR documentation",
            "Search official FAO WaPOR methodology and FAO-56 crop parameter references.",
            "Documentation",
            False,
            56,
            ["search", "references", "docs", "fao-56", "methodology", "formula"],
        ),
        "get_dataset_info": (
            "inspect dataset resolution and latest date",
            "Check live FAO GISMGR 2.0 CRS, pixel size, scale factor, and latest available date.",
            "Catalog",
            False,
            54,
            ["dataset", "info", "metadata", "latest date", "crs"],
        ),
    }
    for t_name, (lbl, expl, cat, req_area, prio, kws) in _utility_specs.items():
        if t_name in tool_map:
            covered_tools.add(t_name)
            suggestions.append(
                {
                    "id": f"tool_{t_name}",
                    "label": lbl,
                    "one_line_explanation": _short_sentence(expl),
                    "category": cat,
                    "mcp_tool": t_name,
                    "job_type": t_name,
                    "default_params": {},
                    "is_derived": False,
                    "source_variables": [],
                    "formula": f"MCP tool {t_name}()",
                    "unit": "info",
                    "requires_area": req_area,
                    "priority": prio,
                    "keywords": kws + [t_name],
                }
            )

    # 7b. Per-pixel, per-period, per-pixel-per-period statistics & pixel inspector (backed by raw `get_timeseries`)
    if "get_timeseries" in tool_map:
        active_var = None
        if loaded_variable:
            try:
                active_var = parse_variable_code(loaded_variable)["code"]
            except ValueError:
                active_var = None
        stats_var = active_var or _best_variable_code_for_stem("AETI", preferred_level=preferred_level, preferred_freq="D") or "L3-AETI-D"
        var_suffix = f" ({active_var})" if active_var else ""
        ctx_boost = 22 if (has_area and active_var) else 0

        _stats_specs = [
            (
                "stats_max_per_pixel",
                f"maximum per pixel over time{var_suffix}",
                f"Compute the maximum raw {stats_var} value per valid pixel across the loaded season as a map layer (NoData excluded).",
                "Pixel Statistics",
                "raster_stats",
                {"variable": stats_var, "stat": "max", "mode": "per_pixel", "period_group": "dekad"},
                f"max({stats_var}) per valid pixel over time (NoData excluded)",
                76 + ctx_boost,
                ["max", "maximum", "per pixel", "pixel", "stats", "statistics", "season", "map", stats_var.lower()],
            ),
            (
                "stats_mean_per_pixel",
                f"mean (average) per pixel over time{var_suffix}",
                f"Compute the temporal average of raw {stats_var} for every valid pixel inside the field as a map layer (NoData excluded).",
                "Pixel Statistics",
                "raster_stats",
                {"variable": stats_var, "stat": "mean", "mode": "per_pixel", "period_group": "dekad"},
                f"mean({stats_var}) per valid pixel over time (NoData excluded)",
                75 + ctx_boost,
                ["mean", "average", "avg", "per pixel", "pixel", "stats", "statistics", "map", stats_var.lower()],
            ),
            (
                "stats_min_per_pixel",
                f"minimum per pixel over time{var_suffix}",
                f"Compute the minimum raw {stats_var} per valid pixel across the loaded season as a map layer (NoData excluded).",
                "Pixel Statistics",
                "raster_stats",
                {"variable": stats_var, "stat": "min", "mode": "per_pixel", "period_group": "dekad"},
                f"min({stats_var}) per valid pixel over time (NoData excluded)",
                74 + ctx_boost,
                ["min", "minimum", "per pixel", "pixel", "stats", "statistics", "map", stats_var.lower()],
            ),
            (
                "stats_cum_per_pixel",
                f"cumulative total per pixel (unit-correct){var_suffix}",
                f"Compute unit-correct cumulative total per valid pixel (rate × dekad days, e.g. mm) from raw {stats_var} (NoData excluded).",
                "Pixel Statistics",
                "raster_stats",
                {"variable": stats_var, "stat": "cumulative_total", "mode": "per_pixel", "period_group": "dekad"},
                f"sum({stats_var}_t * number_of_days_t) per valid pixel",
                76 + ctx_boost,
                ["cumulative", "total", "sum", "per pixel", "unit-correct", "mm", "stats", "statistics", stats_var.lower()],
            ),
            (
                "stats_sum_per_pixel",
                f"sum of raw values per pixel over time{var_suffix}",
                f"Sum stored raw {stats_var} values per valid pixel (clearly distinguished from unit-correct cumulative total).",
                "Pixel Statistics",
                "raster_stats",
                {"variable": stats_var, "stat": "sum", "mode": "per_pixel", "period_group": "dekad"},
                f"sum({stats_var}_t) simple sum of stored rate values per valid pixel",
                72 + ctx_boost,
                ["sum", "raw sum", "per pixel", "stats", "statistics", stats_var.lower()],
            ),
            (
                "stats_mean_per_period",
                f"average per dekad across field{var_suffix}",
                f"Aggregate max, mean, min, raw sum, and cumulative total across all valid pixels for each dekad (table + chart).",
                "Period Statistics",
                "raster_stats",
                {"variable": stats_var, "stat": "mean", "mode": "per_period", "period_group": "dekad"},
                f"spatial max/mean/min/sum({stats_var}) per dekad (NoData excluded)",
                75 + ctx_boost,
                ["average", "mean", "per dekad", "per period", "dekad", "table", "chart", "stats", "statistics", stats_var.lower()],
            ),
            (
                "stats_max_per_period",
                f"maximum per period across field{var_suffix}",
                f"Compute per-dekad maximum across valid study-area pixels as a time-series table and chart.",
                "Period Statistics",
                "raster_stats",
                {"variable": stats_var, "stat": "max", "mode": "per_period", "period_group": "dekad"},
                f"spatial max({stats_var}) per dekad (NoData excluded)",
                73 + ctx_boost,
                ["max", "maximum", "per period", "per dekad", "stats", "statistics", stats_var.lower()],
            ),
            (
                "stats_min_per_period",
                f"minimum per period across field{var_suffix}",
                f"Compute per-dekad minimum across valid study-area pixels as a time-series table and chart.",
                "Period Statistics",
                "raster_stats",
                {"variable": stats_var, "stat": "min", "mode": "per_period", "period_group": "dekad"},
                f"spatial min({stats_var}) per dekad (NoData excluded)",
                72 + ctx_boost,
                ["min", "minimum", "per period", "per dekad", "stats", "statistics", stats_var.lower()],
            ),
            (
                "stats_cum_per_pixel_per_month",
                f"cumulative total per pixel per month{var_suffix}",
                f"Compute unit-correct monthly cumulative total per pixel across valid pixels (multiband map layer + monthly breakdown).",
                "Per-Pixel Per-Period",
                "raster_stats",
                {"variable": stats_var, "stat": "cumulative_total", "mode": "per_pixel_per_period", "period_group": "month"},
                f"sum({stats_var}_t * number_of_days_t) per valid pixel per month",
                75 + ctx_boost,
                ["cumulative", "total", "per pixel", "per month", "monthly", "per period", "stats", "statistics", stats_var.lower()],
            ),
            (
                "stats_mean_per_pixel_per_month",
                f"mean per pixel per month{var_suffix}",
                f"Compute monthly average per pixel across valid pixels (switch months on the map + monthly summary table).",
                "Per-Pixel Per-Period",
                "raster_stats",
                {"variable": stats_var, "stat": "mean", "mode": "per_pixel_per_period", "period_group": "month"},
                f"mean({stats_var}) per valid pixel per month (NoData excluded)",
                73 + ctx_boost,
                ["mean", "average", "per pixel", "per month", "monthly", "per period", "stats", "statistics", stats_var.lower()],
            ),
            (
                "stats_mean_whole_period",
                f"mean / average per pixel — whole selected period{var_suffix}",
                f"Compute one single mean / average per valid pixel across the entire selected date range of raw {stats_var} (not split by month or dekad; NoData excluded).",
                "Whole Selected Period",
                "raster_stats",
                {"variable": stats_var, "stat": "mean", "mode": "whole_selected_period", "period_group": "whole_period"},
                f"mean({stats_var}) per valid pixel across the whole selected date range (not split by month or dekad; NoData excluded)",
                76 + ctx_boost,
                ["whole selected period", "whole period", "whole range", "mean", "average", "avg", "per pixel", "pixel", "stats", "statistics", stats_var.lower()],
            ),
            (
                "stats_max_whole_period",
                f"maximum per pixel — whole selected period{var_suffix}",
                f"Compute one maximum per valid pixel across the entire selected date range of raw {stats_var} (not split by month or dekad; NoData excluded).",
                "Whole Selected Period",
                "raster_stats",
                {"variable": stats_var, "stat": "max", "mode": "whole_selected_period", "period_group": "whole_period"},
                f"max({stats_var}) per valid pixel across the whole selected date range (not split by month or dekad; NoData excluded)",
                74 + ctx_boost,
                ["whole selected period", "whole period", "whole range", "max", "maximum", "per pixel", "pixel", "stats", "statistics", stats_var.lower()],
            ),
            (
                "stats_min_whole_period",
                f"minimum per pixel — whole selected period{var_suffix}",
                f"Compute one minimum per valid pixel across the entire selected date range of raw {stats_var} (not split by month or dekad; NoData excluded).",
                "Whole Selected Period",
                "raster_stats",
                {"variable": stats_var, "stat": "min", "mode": "whole_selected_period", "period_group": "whole_period"},
                f"min({stats_var}) per valid pixel across the whole selected date range (not split by month or dekad; NoData excluded)",
                73 + ctx_boost,
                ["whole selected period", "whole period", "whole range", "min", "minimum", "per pixel", "pixel", "stats", "statistics", stats_var.lower()],
            ),
            (
                "stats_cum_whole_period",
                f"cumulative total per pixel (unit-correct) — whole selected period{var_suffix}",
                f"Compute one unit-correct cumulative total per valid pixel (rate × dekad days) across the entire selected date range of raw {stats_var} (not split by month or dekad).",
                "Whole Selected Period",
                "raster_stats",
                {"variable": stats_var, "stat": "cumulative_total", "mode": "whole_selected_period", "period_group": "whole_period"},
                f"sum({stats_var}_t * number_of_days_t) per valid pixel across the whole selected date range",
                75 + ctx_boost,
                ["whole selected period", "whole period", "whole range", "cumulative", "total", "sum", "unit-correct", "per pixel", "stats", stats_var.lower()],
            ),
            (
                "stats_sum_whole_period",
                f"simple sum of stored values per pixel — whole selected period{var_suffix}",
                f"Sum stored raw {stats_var} values per valid pixel across the entire selected date range (distinct from unit-correct cumulative total; NoData excluded).",
                "Whole Selected Period",
                "raster_stats",
                {"variable": stats_var, "stat": "sum", "mode": "whole_selected_period", "period_group": "whole_period"},
                f"sum({stats_var}_t) simple sum of stored values per valid pixel across the whole selected date range",
                71 + ctx_boost,
                ["whole selected period", "whole period", "whole range", "sum", "raw sum", "simple sum", "per pixel", "stats", stats_var.lower()],
            ),
            (
                "chart_all_pixels",
                f"chart all pixels in field{var_suffix}",
                f"Plot aggregate mean ± min–max/IQR over ALL valid pixels plus numbered pixel trajectories with transparent sampling.",
                "Pixel Inspector",
                "chart_all_pixels",
                {"variable": stats_var, "display_mode": "auto", "max_lines": 25},
                f"All-pixel trajectories & mean/IQR/min–max envelope over raw {stats_var}",
                74 + ctx_boost,
                ["chart all pixels", "all pixels", "pixels", "pixel inspector", "trajectories", "envelope", stats_var.lower()],
            ),
            (
                "inspect_pixel_1",
                f"chart pixel 1 (pixel inspector){var_suffix}",
                f"Inspect deterministic Pixel #1 time series, period-over-period change, and NoData-excluded statistics.",
                "Pixel Inspector",
                "pixel_inspect",
                {"variable": stats_var, "pixel_ids": [1]},
                f"Deterministic Pixel #1 values, changes & stats over raw {stats_var}",
                71 + ctx_boost,
                ["pixel", "pixel 1", "chart pixel", "compare pixel", "pixel inspector", "inspect pixel", stats_var.lower()],
            ),
            (
                "pixel_nl_highest",
                "which pixel has the highest average actual evapotranspiration?",
                "Find and highlight the pixel(s) with the highest valid value (ties shared) using raw WaPOR v3 pixels.",
                "Pixel Query",
                "pixel_nl_query",
                {
                    "variable": _best_variable_code_for_stem("AETI", preferred_level=preferred_level, preferred_freq="D") or "L3-AETI-D",
                    "query_kind": "highest",
                    "metric": "mean",
                    "mode": "whole_selected_period",
                },
                "Ranked highest valid pixel(s) via shared ranking rules (NoData excluded)",
                74 + ctx_boost,
                ["which pixel", "highest", "average", "actual evapotranspiration", "aeti", "pixel", "rank", "top pixel"],
            ),
            (
                "pixel_nl_lowest",
                f"which pixel has the lowest value?{var_suffix}",
                f"Find and highlight the pixel(s) with the lowest valid value for raw {stats_var} (NoData excluded, ties shared).",
                "Pixel Query",
                "pixel_nl_query",
                {
                    "variable": stats_var,
                    "query_kind": "lowest",
                    "metric": "mean",
                    "mode": "whole_selected_period",
                },
                f"Ranked lowest valid pixel(s) over raw {stats_var} (NoData excluded)",
                72 + ctx_boost,
                ["which pixel", "lowest", "minimum", "pixel", "rank", "bottom pixel", stats_var.lower()],
            ),
            (
                "pixel_nl_range",
                f"highlight the pixels whose value is between 0.3 and 0.6{var_suffix}",
                f"Highlight every valid pixel inside an inclusive numeric range on the map with match count and units.",
                "Pixel Query",
                "pixel_nl_query",
                {
                    "variable": stats_var,
                    "query_kind": "range",
                    "metric": "mean",
                    "mode": "whole_selected_period",
                    "range_min": 0.3,
                    "range_max": 0.6,
                },
                f"Inclusive range filter [0.3, 0.6] on valid pixels of raw {stats_var} (NoData excluded)",
                72 + ctx_boost,
                ["highlight", "pixels", "between", "range", "0.3", "0.6", "filter", stats_var.lower()],
            ),
            (
                "crop_phenology_suggest",
                "What is this field planted with? (derived phenology & FAO crop suggestion)",
                "Derive NPP green-up/peak/senescence, overlap-day AETI (mm), and ask to confirm candidate crops from FAO-56 & GIEWS.",
                "Crop & Phenology",
                "crop_phenology",
                {"level": preferred_level, "include_kc_ret_check": False},
                "Derived NPP phenology + sum(AETI_rate * overlap_days) + FAO-56 Table 11 / GIEWS timing check",
                76 + ctx_boost,
                ["what is this field planted with", "crop", "planted", "wheat", "maize", "phenology", "season", "fao-56", "giews"],
            ),
            (
                "crop_phenology_kc_ret",
                "compare observed AETI with reference Kc × RET requirement estimate",
                "Optional consistency check (off by default): show FAO-56 Kc × WaPOR RET alongside observed seasonal AETI without merging.",
                "Crop & Phenology",
                "crop_phenology",
                {"level": preferred_level, "include_kc_ret_check": True},
                "Side-by-side observed AETI (mm) vs reference requirement estimate (Kc * L1-RET-D)",
                65 + ctx_boost,
                ["kc", "ret", "kc x ret", "requirement estimate", "consistency check", "crop water requirement", "crop"],
            ),
        ]
        for sid, lbl, expl, cat, jtype, dparams, form, prio, kws in _stats_specs:
            suggestions.append(
                {
                    "id": sid,
                    "label": lbl,
                    "one_line_explanation": _short_sentence(expl, max_len=148),
                    "category": cat,
                    "mcp_tool": "get_timeseries",
                    "job_type": jtype,
                    "default_params": dparams,
                    "is_derived": True,
                    "source_variables": [stats_var],
                    "formula": form,
                    "unit": "mm" if dparams.get("stat") == "cumulative_total" else parse_variable_code(stats_var)["unit"],
                    "requires_area": True,
                    "priority": prio,
                    "keywords": kws,
                }
            )

    # 8. Auto-discover any additional registered MCP tools not explicitly customized above
    for t in live_tools:
        if t["name"] in covered_tools or t["name"] == "manage_cache":
            continue
        pretty = t["name"].replace("_", " ")
        suggestions.append(
            {
                "id": f"mcp_{t['name']}",
                "label": pretty,
                "one_line_explanation": _short_sentence(t["first_line"] or f"Run MCP tool {t['name']}."),
                "category": "MCP Tool",
                "mcp_tool": t["name"],
                "job_type": t["name"],
                "default_params": {},
                "is_derived": False,
                "source_variables": [],
                "formula": f"MCP tool {t['name']}()",
                "unit": "",
                "requires_area": False,
                "priority": 45,
                "keywords": [t["name"], pretty],
            }
        )

    suggestions = [_attach_default_info(s) for s in suggestions]
    suggestions.sort(key=lambda s: (-int(s["priority"]), s["label"]))
    return suggestions


def search_suggestions(
    query: str = "",
    *,
    preferred_level: str = "L3",
    limit: int = 10,
    has_area: bool = False,
    loaded_variable: str | None = None,
) -> list[dict[str, Any]]:
    """Filter and rank MCP-backed autocomplete suggestions for live typing (`q`)."""
    all_items = build_mcp_suggestions(
        preferred_level=preferred_level,
        has_area=has_area,
        loaded_variable=loaded_variable,
    )
    q = re.sub(r"\s+", " ", (query or "").strip().lower())
    if not q:
        return [
            {k: v for k, v in item.items() if k not in ("priority", "keywords")}
            for item in all_items[: max(1, limit)]
        ]

    tokens = [tok for tok in re.split(r"[^a-z0-9/_-]+", q) if tok]
    scored: list[tuple[float, dict[str, Any]]] = []

    for item in all_items:
        label_l = item["label"].lower()
        expl_l = item["one_line_explanation"].lower()
        tool_l = item["mcp_tool"].lower()
        kw_blob = " ".join(item.get("keywords", [])).lower()
        src_blob = " ".join(item.get("source_variables", [])).lower()
        haystack = f"{label_l} {expl_l} {tool_l} {kw_blob} {src_blob}"

        score = 0.0
        eq_code_l = str(item.get("equation_code") or "").lower()
        if eq_code_l and q == eq_code_l:
            score += 260.0
        elif label_l.startswith(q):
            score += 200.0
        elif q in label_l:
            score += 130.0
        elif any(w.startswith(q) for w in label_l.split()):
            score += 120.0
        elif q in kw_blob or q in src_blob or q in tool_l:
            score += 95.0
        elif q in expl_l:
            score += 70.0
        else:
            # Multi-token match (every token must match a prefix or substring somewhere in haystack)
            matched = 0
            for tok in tokens:
                if any(w.startswith(tok) for w in label_l.split()):
                    score += 45.0
                    matched += 1
                elif tok in haystack:
                    score += 25.0
                    matched += 1
            if not tokens or matched < len(tokens):
                continue

        # Tie-break using capability priority so core agro-hydrological tasks surface first
        score += float(item.get("priority", 50)) * 0.4
        scored.append((score, item))

    scored.sort(key=lambda pair: (-pair[0], pair[1]["label"]))
    return [
        {k: v for k, v in item.items() if k not in ("priority", "keywords")}
        for _, item in scored[: max(1, limit)]
    ]


_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_YM_RE = re.compile(r"\b(20\d{2}-(?:0[1-9]|1[0-2]))\b")
_VAR_CODE_RE = re.compile(r"\b(L[123]-[A-Z]+(?:-[A-Z]+)?-[DMEA])\b", re.IGNORECASE)
_LEVEL_RE = re.compile(r"\b(L[123])\b", re.IGNORECASE)
_FIELD_VIEW_CMD_RE = re.compile(r"\b(?:open|launch|show)\s+(?:the\s+)?field[\s-]*view\b", re.IGNORECASE)
_PIXEL_TO_PIXEL_CMD_RE = re.compile(
    r"\b(?:open|launch|enter|start|switch\s+to)\s+(?:the\s+)?pixel[\s-]*to[\s-]*pixel(?:\s+mode)?\b",
    re.IGNORECASE,
)
_MONTH_RANGE_RE = re.compile(
    r"\b(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sep|sept|october|oct|november|nov|december|dec)"
    r"\s*(?:through|thru|to|until|-|–|—)\s*"
    r"(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sep|sept|october|oct|november|nov|december|dec)\b",
    re.IGNORECASE,
)
_WHOLE_SELECTED_PERIOD_RE = re.compile(
    r"\b(?:whole\s+selected\s+(?:period|date\s+range|range)|whole\s+(?:period|date\s+range|range)|"
    r"entire\s+(?:selected\s+)?(?:period|date\s+range|range)|full\s+(?:selected\s+)?(?:period|date\s+range|range)|"
    r"all\s+selected\s+dates|across\s+the\s+whole\s+range|for\s+the\s+whole\s+range)\b",
    re.IGNORECASE,
)
_ALL_PIXELS_RE = re.compile(
    r"\b(?:chart|plot|show|graph|display|compare)\s+(?:all|every)\s+(?:valid\s+)?pixels?\b|\ball\s+pixels?\s+(?:chart|plot|graph)\b",
    re.IGNORECASE,
)
_PIXEL_IDS_RE = re.compile(
    r"\bpixels?\s*#?\s*(\d+(?:\s*(?:,|and|&|vs\.?|versus|to|-)\s*#?\s*\d+)*)",
    re.IGNORECASE,
)
_MONTH_WORD_RE = re.compile(
    r"\b(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sep|sept|october|oct|november|nov|december|dec)\b",
    re.IGNORECASE,
)

_STATS_STEM_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("RET", ("reference evapotranspiration", "reference et", "eto", " ret ")),
    ("AETI", ("actual evapotranspiration", "evapotranspiration", "aeti", " et ", " et?")),
    ("T", ("transpiration",)),
    ("E", ("soil evaporation", "evaporation")),
    ("I", ("interception",)),
    ("NPP", ("net primary production", "net primary", "npp", "biomass")),
    ("PCP", ("precipitation", "rainfall", "rain", "pcp")),
    ("RSM", ("relative soil moisture", "soil moisture", "rsm")),
)

_MONTH_NUM_MAP: dict[str, int] = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

_PIXEL_RANGE_BETWEEN_RE = re.compile(
    r"\b(?:between|from)\s+(-?\d+(?:\.\d+)?)\s+(?:and|to)\s+(-?\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
_PIXEL_RANGE_DASH_RE = re.compile(
    r"\b(-?\d+(?:\.\d+)?)\s*(?:-|–|—)\s*(-?\d+(?:\.\d+)?)\b",
)
_CROP_IDENTIFY_RE = re.compile(
    r"\b(?:what\s+(?:is|crop\s+is)\s+(?:this\s+field|the\s+field|my\s+field|it)\s+planted\s+with|"
    r"what\s+(?:crop|is\s+growing)\s+(?:is\s+)?(?:in|on)\s+(?:this|the|my)\s+field|"
    r"identify\s+(?:the\s+)?crop|suggest\s+(?:a\s+)?crop|crop\s+suggestion|"
    r"which\s+crop\s+is\s+(?:in|on|planted)|check\s+(?:this\s+field'?s\s+)?crop|"
    r"crop\s+phenology)\b",
    re.IGNORECASE,
)
_KC_RET_CHECK_RE = re.compile(
    r"\b(?:kc\s*(?:x|\*|×)\s*ret|reference\s+(?:crop\s+water\s+)?requirement\s+estimate|"
    r"consistency\s+check|compare\s+observed\s+aeti\s+with\s+reference)\b",
    re.IGNORECASE,
)


def _explicit_variable_in_text(text: str, *, preferred_level: str = "L3") -> str | None:
    """Return a WaPOR variable code ONLY if the user explicitly named one in the text."""
    m = _VAR_CODE_RE.search(text)
    if m and m.group(1).upper() in WAPOR3_VARS:
        return m.group(1).upper()
    tl = f" {text.lower()} "
    for stem, hints in _STATS_STEM_HINTS:
        if any(h in tl for h in hints):
            cand = _best_variable_code_for_stem(stem, preferred_level=preferred_level, preferred_freq="D")
            if cand:
                return cand
    return None


def _explicit_metric_in_text(text: str, *, query_kind: str) -> str | None:
    """Return an explicit statistic override if the user named one in a pixel NL query.

    Example: 'Which pixel has the highest average actual evapotranspiration?' -> query_kind='highest',
    explicit metric='mean' (because of 'average'), overriding any UI selector for this query only.
    """
    tl = text.lower()
    if re.search(r"\b(?:cumulative\s+total|cumulative|unit[\s-]*correct\s+total|seasonal\s+total)\b", tl):
        return "cumulative_total"
    if re.search(r"\b(?:raw\s+sum|simple\s+sum|\bsum\b)\b", tl):
        return "sum"
    if re.search(r"\b(?:average|mean|avg)\b", tl):
        return "mean"
    # Only treat 'maximum'/'minimum' as the *metric* if there is a separate superlative cue or range cue
    if query_kind == "range":
        if re.search(r"\b(?:max|maximum|peak)\b", tl):
            return "max"
        if re.search(r"\b(?:min|minimum)\b", tl):
            return "min"
    else:
        if re.search(r"\b(?:highest|lowest|top|bottom)\s+(?:maximum|max|peak)\b", tl):
            return "max"
        if re.search(r"\b(?:highest|lowest|top|bottom)\s+(?:minimum|min)\b", tl):
            return "min"
    return None


def _resolve_period_override(text: str, default_start: str, default_end: str) -> tuple[str, str, str | None]:
    """Extract an explicit date/month period override from the query, without mutating UI defaults."""
    import calendar
    from datetime import date as _date

    dates = _DATE_RE.findall(text)
    if len(dates) >= 2:
        return dates[0], dates[1], f"period={dates[0]}..{dates[1]} (from query)"

    ym_hits = _YM_RE.findall(text)
    if len(ym_hits) >= 2:
        y2, m2 = int(ym_hits[1][:4]), int(ym_hits[1][5:7])
        last_day = calendar.monthrange(y2, m2)[1]
        s_iso = f"{ym_hits[0]}-01"
        e_iso = f"{y2:04d}-{m2:02d}-{last_day:02d}"
        return s_iso, e_iso, f"period={s_iso}..{e_iso} (from query)"
    if len(ym_hits) == 1:
        y1, m1 = int(ym_hits[0][:4]), int(ym_hits[0][5:7])
        last_day = calendar.monthrange(y1, m1)[1]
        s_iso = f"{y1:04d}-{m1:02d}-01"
        e_iso = f"{y1:04d}-{m1:02d}-{last_day:02d}"
        return s_iso, e_iso, f"period={s_iso}..{e_iso} (from query)"

    try:
        ds = _date.fromisoformat(default_start[:10])
        de = _date.fromisoformat(default_end[:10])
    except ValueError:
        return default_start, default_end, None

    mr = _MONTH_RANGE_RE.search(text)
    if mr:
        m1 = _MONTH_NUM_MAP.get(mr.group(1).lower())
        m2 = _MONTH_NUM_MAP.get(mr.group(2).lower())
        if m1 and m2:
            y1 = ds.year if m1 >= ds.month or ds.year == de.year else de.year
            y2 = y1 if m2 >= m1 else y1 + 1
            last_day = calendar.monthrange(y2, m2)[1]
            s_iso = f"{y1:04d}-{m1:02d}-01"
            e_iso = f"{y2:04d}-{m2:02d}-{last_day:02d}"
            return s_iso, e_iso, f"period={s_iso}..{e_iso} (from query)"

    mo = _MONTH_WORD_RE.search(text)
    if mo and re.search(r"\b(?:in|during|for)\s+" + re.escape(mo.group(1)) + r"\b", text, re.IGNORECASE):
        m_num = _MONTH_NUM_MAP.get(mo.group(1).lower())
        if m_num:
            # Pick the year inside [ds, de] containing that month
            chosen_year = ds.year
            for yr in range(ds.year, de.year + 1):
                if (yr, m_num) >= (ds.year, ds.month) and (yr, m_num) <= (de.year, de.month):
                    chosen_year = yr
                    break
            last_day = calendar.monthrange(chosen_year, m_num)[1]
            s_iso = f"{chosen_year:04d}-{m_num:02d}-01"
            e_iso = f"{chosen_year:04d}-{m_num:02d}-{last_day:02d}"
            return s_iso, e_iso, f"period={s_iso}..{e_iso} (from query)"

    return default_start, default_end, None


def parse_pixel_nl_chat_intent(
    text: str,
    *,
    preferred_level: str = "L3",
    start: str = "2024-11-21",
    end: str = "2025-05-31",
    active_variable: str | None = None,
    active_stat: str | None = None,
    active_mode: str | None = None,
    field_name: str | None = None,
) -> dict[str, Any] | None:
    """Parse Section 3 English natural-language pixel questions & range-highlight commands.

    Returns either:
      - `{"reply_mode": "job", "intent": ...}` for highest / lowest / inclusive range pixel queries, OR
      - `{"reply_mode": "direct_reply", "clarifying_question": True, ...}` for ambiguous pixel queries.

    Never hijacks 'show the maximum per pixel for the whole season' (handled by raster_stats)
    or numbered 'chart pixel 3' (handled by pixel_inspect).
    """
    raw = (text or "").strip()
    if not raw:
        return None
    tl = raw.lower()

    # Must mention pixel/pixels OR be a direct "which pixel..." / "lowest/highest value" query
    mentions_pixel = bool(re.search(r"\bpixels?\b", tl))
    if not mentions_pixel:
        return None

    # Do not hijack numbered pixel queries ("chart pixel 3") or "chart all pixels"
    if _ALL_PIXELS_RE.search(raw) or _PIXEL_IDS_RE.search(raw):
        return None

    # Do not hijack "per pixel" raster statistics requests unless explicitly asking "which pixel" or "highlight"
    if re.search(r"\bper[\s-]*pixel\b", tl) and not re.search(r"\b(?:which\s+pixel|highlight|between|from\s+-?\d)\b", tl):
        return None

    default_var = (
        parse_variable_code(active_variable)["code"]
        if active_variable and active_variable.upper() in WAPOR3_VARS
        else (_best_variable_code_for_stem("AETI", preferred_level=preferred_level, preferred_freq="D") or "L3-AETI-D")
    )
    default_metric = (active_stat or "mean").strip().lower()
    if default_metric in ("avg", "average", "all", ""):
        default_metric = "mean"
    if default_metric not in ("mean", "max", "min", "sum", "cumulative_total"):
        default_metric = "mean"
    default_mode = (active_mode or "whole_selected_period").strip().lower()
    if default_mode not in ("whole_selected_period", "per_pixel", "per_period", "per_pixel_per_period"):
        default_mode = "whole_selected_period"

    # 1. Range highlight command ("Highlight the pixels whose value is between 0.3 and 0.6", "pixels 0.3-0.6")
    has_range_cue = bool(
        re.search(r"\b(?:highlight|mark|select|find|show|which)\b", tl)
        and (
            _PIXEL_RANGE_BETWEEN_RE.search(raw)
            or (re.search(r"\b(?:range|value|values|between)\b", tl) and _PIXEL_RANGE_DASH_RE.search(raw))
            or bool(re.search(r"\b(?:between|range)\b", tl))
        )
    )
    rng_m = _PIXEL_RANGE_BETWEEN_RE.search(raw) or (
        _PIXEL_RANGE_DASH_RE.search(raw) if re.search(r"\b(?:highlight|mark|range|value|values)\b", tl) and not _DATE_RE.search(raw) else None
    )
    if rng_m and (has_range_cue or re.search(r"\bpixels?\b", tl)):
        lo = float(rng_m.group(1))
        hi = float(rng_m.group(2))
        if lo > hi:
            lo, hi = hi, lo
        overrides: list[str] = []
        expl_var = _explicit_variable_in_text(raw, preferred_level=preferred_level)
        eff_var = expl_var or default_var
        if expl_var and expl_var != default_var:
            overrides.append(f"layer={expl_var} (query override; UI selector unchanged)")
        expl_metric = _explicit_metric_in_text(raw, query_kind="range")
        eff_metric = expl_metric or default_metric
        if expl_metric and expl_metric != default_metric:
            overrides.append(f"statistic={expl_metric} (query override; UI selector unchanged)")
        eff_start, eff_end, period_note = _resolve_period_override(raw, start, end)
        if period_note:
            overrides.append(period_note)

        return {
            "reply_mode": "job",
            "intent": {
                "matched_suggestion_id": "pixel_nl_range",
                "label": f"highlight pixels between {lo:g} and {hi:g} ({eff_var}, {eff_metric})",
                "mcp_tool": "get_timeseries",
                "job_type": "pixel_nl_query",
                "params": {
                    "variable": eff_var,
                    "start": eff_start,
                    "end": eff_end,
                    "query_kind": "range",
                    "metric": eff_metric,
                    "mode": default_mode,
                    "range_min": lo,
                    "range_max": hi,
                    "field_name": field_name,
                    "overrides_applied": overrides,
                },
                "requires_area": True,
                "is_derived": True,
                "source_variables": [eff_var],
                "formula": f"valid pixels where {lo:g} <= {eff_metric}({eff_var}) <= {hi:g} (inclusive, NoData excluded)",
                "one_line_explanation": f"Highlights all valid pixels in [{lo:g}, {hi:g}] on the map with match count and units.",
            },
        }

    # 2. Highest / Lowest pixel superlative query
    wants_highest = bool(
        re.search(
            r"\b(?:which\s+pixel|what\s+pixel|find\s+(?:the\s+)?pixel|show\s+(?:the\s+)?pixel|highlight\s+(?:the\s+)?pixel|pixel\s+(?:with|having|that\s+has)|^highest\s+pixel|^top\s+pixel)\b",
            tl,
        )
        and re.search(r"\b(?:highest|largest|greatest|top|maximum|max)\b", tl)
    ) or bool(re.search(r"\b(?:highest|top|largest)\s+(?:valid\s+)?pixel\b", tl))

    wants_lowest = bool(
        re.search(
            r"\b(?:which\s+pixel|what\s+pixel|find\s+(?:the\s+)?pixel|show\s+(?:the\s+)?pixel|highlight\s+(?:the\s+)?pixel|pixel\s+(?:with|having|that\s+has)|^lowest\s+pixel|^bottom\s+pixel)\b",
            tl,
        )
        and re.search(r"\b(?:lowest|smallest|bottom|minimum|min)\b", tl)
    ) or bool(re.search(r"\b(?:lowest|bottom|smallest)\s+(?:valid\s+)?pixel\b", tl))

    if wants_highest and wants_lowest:
        return {
            "reply_mode": "direct_reply",
            "clarifying_question": True,
            "evidence_type": "Derived signal",
            "title": "Clarify Pixel Ranking Request",
            "assistant_message": (
                "[Derived signal] Would you like to find the pixel with the **highest** value or the **lowest** value "
                "(or would you like to open **Compare Pixels** to see both ranked together)?"
            ),
            "suggested_actions": [
                {"label": "Highest Value Pixel", "prompt": "Which pixel has the highest value?", "suggestion_id": "pixel_nl_highest"},
                {"label": "Lowest Value Pixel", "prompt": "Which pixel has the lowest value?", "suggestion_id": "pixel_nl_lowest"},
            ],
        }

    if wants_highest or wants_lowest:
        qkind = "highest" if wants_highest else "lowest"
        overrides = []
        expl_var = _explicit_variable_in_text(raw, preferred_level=preferred_level)
        eff_var = expl_var or default_var
        if expl_var and expl_var != default_var:
            overrides.append(f"layer={expl_var} (query override; UI selector unchanged)")
        expl_metric = _explicit_metric_in_text(raw, query_kind=qkind)
        eff_metric = expl_metric or default_metric
        if expl_metric and expl_metric != default_metric:
            overrides.append(f"statistic={eff_metric} (query override; UI selector unchanged)")
        eff_start, eff_end, period_note = _resolve_period_override(raw, start, end)
        if period_note:
            overrides.append(period_note)

        return {
            "reply_mode": "job",
            "intent": {
                "matched_suggestion_id": "pixel_nl_highest" if qkind == "highest" else "pixel_nl_lowest",
                "label": f"{qkind} pixel ({eff_var}, {eff_metric})",
                "mcp_tool": "get_timeseries",
                "job_type": "pixel_nl_query",
                "params": {
                    "variable": eff_var,
                    "start": eff_start,
                    "end": eff_end,
                    "query_kind": qkind,
                    "metric": eff_metric,
                    "mode": default_mode,
                    "field_name": field_name,
                    "overrides_applied": overrides,
                },
                "requires_area": True,
                "is_derived": True,
                "source_variables": [eff_var],
                "formula": f"{qkind} valid pixel by {eff_metric}({eff_var}) via shared ranking rules (NoData excluded, ties shared)",
                "one_line_explanation": f"Ranks all valid pixels and highlights the {qkind} pixel(s) on the map.",
            },
        }

    # 3. Ambiguous pixel question -> ask ONE short clarifying question instead of guessing
    if re.search(
        r"\b(?:which\s+pixel|what\s+pixel|highlight\s+(?:the\s+)?pixels?|best\s+pixel|worst\s+pixel|extreme\s+pixels?|unusual\s+pixels?|outlier\s+pixels?)\b",
        tl,
    ):
        if "highlight" in tl or "between" in tl or "range" in tl:
            q_text = (
                "[Derived signal] What inclusive numeric range should I highlight on the map "
                "(for example, `between 0.3 and 0.6`), and should I use the currently selected layer and statistic?"
            )
        else:
            q_text = (
                "[Derived signal] Do you want the pixel with the **highest** value, the **lowest** value, "
                "or all pixels within a specific numeric **range** (e.g., between 0.3 and 0.6)?"
            )
        return {
            "reply_mode": "direct_reply",
            "clarifying_question": True,
            "evidence_type": "Derived signal",
            "title": "Quick Clarification Needed",
            "assistant_message": q_text,
            "suggested_actions": [
                {"label": "Highest Average AETI Pixel", "prompt": "Which pixel has the highest average actual evapotranspiration?", "suggestion_id": "pixel_nl_highest"},
                {"label": "Lowest Value Pixel", "prompt": "Which pixel has the lowest value?", "suggestion_id": "pixel_nl_lowest"},
                {"label": "Highlight 0.3–0.6", "prompt": "Highlight the pixels whose value is between 0.3 and 0.6", "suggestion_id": "pixel_nl_range"},
            ],
        }

    return None


def parse_crop_chat_intent(
    text: str,
    *,
    preferred_level: str = "L3",
    start: str = "2024-11-21",
    end: str = "2025-05-31",
    field_key: str | None = None,
    field_name: str | None = None,
) -> dict[str, Any] | None:
    """Parse Section 10 & 11 English-only crop reference questions and field crop suggestion requests."""
    raw = (text or "").strip()
    if not raw:
        return None

    # 1. Static FAO crop reference Q&A (growing season length & honest NPP/AETI no-verified-ranges reply)
    ref_reply = answer_crop_reference_question(raw)
    if ref_reply is not None:
        return ref_reply

    # 2. Field crop phenology & confirmation-gated crop suggestion ("What is this field planted with?" / Kc x RET)
    wants_kc_ret = bool(_KC_RET_CHECK_RE.search(raw))
    wants_crop_suggest = bool(_CROP_IDENTIFY_RE.search(raw))
    if wants_crop_suggest or wants_kc_ret:
        dates = _DATE_RE.findall(raw)
        eff_start = dates[0] if len(dates) >= 1 else start
        eff_end = dates[1] if len(dates) >= 2 else end
        lvl_match = _LEVEL_RE.search(raw)
        eff_level = lvl_match.group(1).upper() if lvl_match else preferred_level.strip().upper()
        if eff_level not in ("L1", "L2", "L3"):
            eff_level = "L3"

        kc_crop_id: str | None = None
        tl = raw.lower()
        if "wheat" in tl:
            kc_crop_id = "winter_wheat"
        elif "maize" in tl or "corn" in tl:
            kc_crop_id = "grain_maize"

        npp_var = _best_variable_code_for_stem("NPP", preferred_level=eff_level, preferred_freq="D") or "L3-NPP-D"
        aeti_var = _best_variable_code_for_stem("AETI", preferred_level=eff_level, preferred_freq="D") or "L3-AETI-D"
        src_vars = [npp_var, aeti_var] + (["L1-RET-D"] if wants_kc_ret else [])
        lbl = (
            "Crop phenology + optional Kc × RET consistency check"
            if wants_kc_ret
            else "Derived crop phenology & FAO crop suggestion"
        )
        return {
            "reply_mode": "job",
            "intent": {
                "matched_suggestion_id": "crop_phenology_kc_ret" if wants_kc_ret else "crop_phenology_suggest",
                "label": lbl,
                "mcp_tool": "get_timeseries",
                "job_type": "crop_phenology",
                "params": {
                    "level": eff_level,
                    "start": eff_start,
                    "end": eff_end,
                    "field_key": field_key,
                    "field_name": field_name,
                    "include_kc_ret_check": wants_kc_ret,
                    "kc_ret_crop_id": kc_crop_id,
                },
                "requires_area": True,
                "is_derived": True,
                "source_variables": src_vars,
                "formula": "Derived NPP phenology + overlap-day AETI accumulation (mm) + FAO-56 Table 11 & GIEWS timing match",
                "one_line_explanation": (
                    "Derives season timing & seasonal AETI (mm) from raw WaPOR v3 and asks you to confirm candidate crops."
                ),
            },
        }

    return None


def _infer_variable_from_text(
    text: str,
    *,
    preferred_level: str = "L3",
    active_variable: str | None = None,
) -> str:
    """Resolve WaPOR variable code from explicit code, variable name mention, active layer, or default AETI."""
    m = _VAR_CODE_RE.search(text)
    if m and m.group(1).upper() in WAPOR3_VARS:
        return m.group(1).upper()
    tl = f" {text.lower()} "
    for stem, hints in _STATS_STEM_HINTS:
        if any(h in tl for h in hints):
            cand = _best_variable_code_for_stem(stem, preferred_level=preferred_level, preferred_freq="D")
            if cand:
                return cand
    if active_variable:
        try:
            return parse_variable_code(active_variable)["code"]
        except ValueError:
            pass
    return _best_variable_code_for_stem("AETI", preferred_level=preferred_level, preferred_freq="D") or "L3-AETI-D"


def parse_pixel_chat_intent(
    text: str,
    *,
    preferred_level: str = "L3",
    start: str = "2024-11-21",
    end: str = "2025-05-31",
    active_variable: str | None = None,
    loaded_variables: list[str] | None = None,
) -> dict[str, Any] | None:
    """Parse pixel inspector & chart-all-pixels natural-language requests."""
    raw = (text or "").strip()
    if not raw:
        return None
    dates = _DATE_RE.findall(raw)
    eff_start = dates[0] if len(dates) >= 1 else start
    eff_end = dates[1] if len(dates) >= 2 else end
    var_code = _infer_variable_from_text(raw, preferred_level=preferred_level, active_variable=active_variable)
    extra_vars = [v for v in (loaded_variables or []) if v and v != var_code]

    # 1. "chart all pixels"
    if _ALL_PIXELS_RE.search(raw):
        return {
            "matched_suggestion_id": "chart_all_pixels",
            "label": f"chart all pixels in field ({var_code})",
            "mcp_tool": "get_timeseries",
            "job_type": "chart_all_pixels",
            "params": {
                "variable": var_code,
                "start": eff_start,
                "end": eff_end,
                "display_mode": "auto",
                "max_lines": 25,
            },
            "requires_area": True,
            "is_derived": True,
            "source_variables": [var_code],
            "formula": f"All-pixel trajectories & mean/IQR/min–max envelope over raw {var_code}",
            "one_line_explanation": "Plots aggregate bands over ALL valid pixels plus numbered pixel lines with transparent sampling.",
        }

    # 2. Numbered pixel inspection / comparison / month question ("chart pixel 3", "compare pixel 1 and pixel 4", "what happened at pixel 2 in June")
    matches = _PIXEL_IDS_RE.findall(raw)
    if matches:
        pids: list[int] = []
        for grp in matches:
            for num_s in re.findall(r"\d+", grp):
                pid = int(num_s)
                if pid >= 1 and pid not in pids:
                    pids.append(pid)
        if pids:
            ym_hits = _YM_RE.findall(raw)
            mr_hit = _MONTH_RANGE_RE.search(raw)
            mo_hits = _MONTH_WORD_RE.findall(raw)
            if ym_hits:
                month_filter = ym_hits[0]
            elif mr_hit:
                month_filter = f"{mr_hit.group(1).lower()}..{mr_hit.group(2).lower()}"
            elif _WHOLE_SELECTED_PERIOD_RE.search(raw):
                month_filter = None
            elif mo_hits:
                month_filter = mo_hits[0].title()
            else:
                month_filter = None
            pid_label = (
                f"Pixel #{pids[0]}"
                if len(pids) == 1
                else " vs ".join(f"Pixel #{p}" for p in pids[:5])
            )
            mf_suffix = f" in {month_filter}" if month_filter else ""
            return {
                "matched_suggestion_id": "inspect_pixel_1",
                "label": f"inspect {pid_label}{mf_suffix} ({var_code})",
                "mcp_tool": "get_timeseries",
                "job_type": "pixel_inspect",
                "params": {
                    "variable": var_code,
                    "start": eff_start,
                    "end": eff_end,
                    "pixel_ids": pids[:20],
                    "month_filter": month_filter,
                    "extra_variables": extra_vars,
                },
                "requires_area": True,
                "is_derived": True,
                "source_variables": [var_code] + extra_vars,
                "formula": f"Deterministic pixel inspection & NoData-excluded stats over raw {var_code}",
                "one_line_explanation": f"Returns deterministic values, period-over-period change, and statistics for {pid_label}.",
            }
    return None


def parse_stats_chat_intent(
    text: str,
    *,
    preferred_level: str = "L3",
    start: str = "2024-11-21",
    end: str = "2025-05-31",
    active_variable: str | None = None,
) -> dict[str, Any] | None:
    """Parse plain-language per-pixel, per-period, or per-pixel-per-period statistics requests."""
    raw = (text or "").strip()
    if not raw:
        return None
    tl = raw.lower()

    # Must mention a mode cue OR explicit cumulative/pixel/period/whole-selected-period statistics cue
    has_per_pixel = bool(re.search(r"\b(?:per[\s-]*pixel|pixel[\s-]*wise|each\s+pixel|every\s+pixel|by\s+pixel)\b", tl))
    has_per_period = bool(
        re.search(
            r"\b(?:per[\s-]*(?:period|dekad|decade|month|timestep|time\s*step)|by\s+(?:dekad|month|period)|each\s+(?:dekad|month|period)|dekad[\s-]*by[\s-]*dekad|month[\s-]*by[\s-]*month)\b",
            tl,
        )
    )
    has_whole_selected_period = bool(_WHOLE_SELECTED_PERIOD_RE.search(tl))
    mr_hit = _MONTH_RANGE_RE.search(raw)
    has_stat_word = bool(
        re.search(
            r"\b(?:max|maximum|min|minimum|mean|average|avg|sum|cumulative\s+total|cumulative|stats|statistics)\b",
            tl,
        )
    )
    has_scope_cue = bool(
        re.search(
            r"\b(?:for\s+the\s+whole\s+season|across\s+(?:my|the)\s+(?:field|area|polygon)|over\s+time)\b",
            tl,
        )
    )

    if not (has_stat_word and (has_per_pixel or has_per_period or has_whole_selected_period or mr_hit or has_scope_cue)):
        return None
    # Do not hijack explicit algebraic custom formulas like "max(AETI, RET)"
    if re.search(r"\b(?:max|min|clip|where|abs|sqrt|log|exp)\s*\(", tl):
        return None

    # Determine stat (mean and average map to ONE unified "mean" option)
    if re.search(r"\b(?:cumulative|unit[\s-]*correct|integrated\s+total)\b", tl) or (
        re.search(r"\btotal\b", tl) and not re.search(r"\braw\s+sum\b|\bsimple\s+sum\b", tl)
    ):
        stat = "cumulative_total"
    elif re.search(r"\b(?:raw\s+sum|simple\s+sum|\bsum\b)\b", tl):
        stat = "sum"
    elif re.search(r"\b(?:max|maximum|highest|peak)\b", tl):
        stat = "max"
    elif re.search(r"\b(?:min|minimum|lowest)\b", tl):
        stat = "min"
    elif re.search(r"\b(?:mean|average|avg)\b", tl):
        stat = "mean"
    else:
        stat = "all"

    # Determine mode & period_group (keep existing 3 modes intact; add whole_selected_period)
    if has_per_pixel and has_per_period:
        mode = "per_pixel_per_period"
    elif (has_whole_selected_period or (mr_hit and not has_per_period)) and not has_per_period:
        mode = "whole_selected_period"
    elif has_per_pixel:
        mode = "per_pixel"
    elif has_per_period:
        mode = "per_period"
    else:
        # "for the whole season" -> per_pixel if map/season max/min/total; "across my field" -> per_period
        mode = "per_period" if "across" in tl else "per_pixel"

    if mode == "whole_selected_period":
        period_group = "whole_period"
    else:
        period_group = "month" if re.search(r"\b(?:month|monthly|months)\b", tl) else "dekad"

    # Extract optional subset filter (contiguous month range, YYYY-MM, explicit dates, or individual months)
    dates = _DATE_RE.findall(raw)
    eff_start = dates[0] if len(dates) >= 1 else start
    eff_end = dates[1] if len(dates) >= 2 else end
    ym_hits = _YM_RE.findall(raw)
    mo_hits = [m.lower() for m in _MONTH_WORD_RE.findall(raw)]
    period_filter: list[str] | None = None
    if ym_hits:
        period_filter = ym_hits
    elif mr_hit:
        period_filter = [f"{mr_hit.group(1).lower()}..{mr_hit.group(2).lower()}"]
    elif mo_hits:
        period_filter = list(dict.fromkeys(mo_hits))

    var_code = _infer_variable_from_text(raw, preferred_level=preferred_level, active_variable=active_variable)
    stat_label = stat.replace("_", " ")
    mode_label = mode.replace("_", " ")
    return {
        "matched_suggestion_id": f"stats_{stat}_{mode}",
        "label": f"{stat_label} {mode_label} ({var_code})",
        "mcp_tool": "get_timeseries",
        "job_type": "raster_stats",
        "params": {
            "variable": var_code,
            "start": eff_start,
            "end": eff_end,
            "stat": stat,
            "mode": mode,
            "period_group": period_group,
            "period_filter": period_filter,
        },
        "requires_area": True,
        "is_derived": True,
        "source_variables": [var_code],
        "formula": f"{stat_label}({var_code}) [{mode_label}, NoData excluded]",
        "one_line_explanation": f"Derived {stat_label} computed strictly over raw {var_code} ({mode_label}, study-area masked, NoData excluded).",
    }


def resolve_chat_intent(
    message: str,
    *,
    suggestion_id: str | None = None,
    preferred_level: str = "L3",
    start: str = "2024-11-21",
    end: str = "2025-05-31",
    active_variable: str | None = None,
    loaded_variables: list[str] | None = None,
) -> dict[str, Any]:
    """Map a user chat prompt (or clicked suggestion) to a concrete MCP-backed job/action."""
    text = (message or "").strip()
    dates = _DATE_RE.findall(text)
    eff_start = dates[0] if len(dates) >= 1 else start
    eff_end = dates[1] if len(dates) >= 2 else end

    lvl_match = _LEVEL_RE.search(text)
    eff_level = lvl_match.group(1).upper() if lvl_match else preferred_level.strip().upper()
    if eff_level not in ("L1", "L2", "L3"):
        eff_level = "L3"

    all_items = build_mcp_suggestions(
        preferred_level=eff_level,
        has_area=True,
        loaded_variable=active_variable,
    )

    chosen: dict[str, Any] | None = None
    if suggestion_id:
        chosen = next((it for it in all_items if it["id"] == suggestion_id), None)

    # Check pixel inspector & chart-all-pixels intents BEFORE generic variable/formula parsing
    if chosen is None:
        px_intent = parse_pixel_chat_intent(
            text,
            preferred_level=eff_level,
            start=eff_start,
            end=eff_end,
            active_variable=active_variable,
            loaded_variables=loaded_variables,
        )
        if px_intent is not None:
            return px_intent

    # Check per-pixel / per-period statistics intents BEFORE generic variable code fallback
    if chosen is None:
        st_intent = parse_stats_chat_intent(
            text,
            preferred_level=eff_level,
            start=eff_start,
            end=eff_end,
            active_variable=active_variable,
        )
        if st_intent is not None:
            return st_intent

    # Direct explicit variable code typed in prompt (e.g. "calculate L2-AETI-M")
    var_match = _VAR_CODE_RE.search(text)
    if chosen is None and var_match:
        code = var_match.group(1).upper()
        if code in WAPOR3_VARS:
            meta = parse_variable_code(code)
            is_summary = any(w in text.lower() for w in ("summary", "total", "cumulative"))
            return {
                "matched_suggestion_id": f"explicit_{code.lower()}",
                "label": f"{'summarize' if is_summary else 'calculate'} {meta['long_name']} ({code})",
                "mcp_tool": "get_area_summary" if is_summary else "get_timeseries",
                "job_type": "area_summary" if is_summary else "timeseries",
                "params": {"variable": code, "start": eff_start, "end": eff_end},
                "requires_area": True,
                "is_derived": False,
                "source_variables": [code],
                "formula": f"raw {code} (pixel * scale_factor + offset)",
                "one_line_explanation": f"Raw FAO WaPOR v3 {meta['long_name']} ({meta['unit']}).",
            }

    if chosen is None:
        text_l = text.lower()
        # Exact label match first
        chosen = next((it for it in all_items if it["label"].lower() == text_l), None)

    # Natural-language or explicit math custom formula (e.g. "divide AETI by RET", "AETI * 0.5", "clip(T/AETI, 0, 1)")
    if chosen is None:
        nl_formula = parse_natural_formula_text(text)
        if nl_formula:
            return {
                "matched_suggestion_id": "custom_formula",
                "label": f"calculate custom formula: {nl_formula}",
                "mcp_tool": "compute_custom_formula",
                "job_type": "custom_formula",
                "params": {
                    "formula": nl_formula,
                    "level": eff_level,
                    "frequency": "D",
                    "mode": "raster",
                    "start": eff_start,
                    "end": eff_end,
                },
                "requires_area": True,
                "is_derived": True,
                "source_variables": [],
                "formula": nl_formula,
                "one_line_explanation": "Evaluate your custom AST-validated formula strictly on raw FAO WaPOR v3 variables.",
            }

    if chosen is None:
        # Score by token overlap against all MCP suggestions
        q_tokens = [tok for tok in re.split(r"[^a-z0-9/_-]+", text.lower()) if len(tok) >= 2 and tok not in {"calculate", "compute", "show", "get", "me", "my", "the", "for", "from", "to", "in", "of", "on", "this", "area", "field", "please", "what", "is"}]
        best_score = 0.0
        best_item: dict[str, Any] | None = None
        for item in all_items:
            kw_set = " ".join(item.get("keywords", []) + [item["label"], item["one_line_explanation"]]).lower()
            score = 0.0
            for tok in q_tokens:
                if tok in item["label"].lower():
                    score += 3.0
                elif tok in kw_set:
                    score += 1.5
            # Phrase bonuses for key agro-hydrological intents
            if any(p in text.lower() for p in ("uniform", "cu ", "dulq", "du_lq", "weak")) and item["id"] == "weakpoints_uniformity":
                score += 10.0
            if any(p in text.lower() for p in ("water productivity", "gbwp", "crop per drop")) and item["id"] == "derived_biomass_wp":
                score += 10.0
            if any(p in text.lower() for p in ("growth stage", "phenolog", "senescence", "establishment")) and item["id"] == "growth_stages":
                score += 10.0
            if any(p in text.lower() for p in ("recommend", "which wapor", "best resolution", "coverage")) and item["id"] == "recommend_setup":
                score += 10.0
            if any(p in text.lower() for p in ("transpiration fraction", "t/aeti", "t over aeti")) and item["id"] == "derived_t_over_aeti":
                score += 10.0
            if any(p in text.lower() for p in ("deficit", "stress")) and item["id"] == "derived_water_deficit_index":
                score += 10.0
            if any(p in text.lower() for p in ("water balance", "irrigation demand", "aeti - pcp", "blue water")) and item.get("default_params", {}).get("indicator_id") == "WATER_BALANCE_AETI_MINUS_PCP":
                score += 10.0
            if any(p in text.lower() for p in ("evapotranspiration", "aeti", "water use", "water consumption")) and item["id"] == "ts_aeti":
                score += 6.0
            if score > best_score:
                best_score = score
                best_item = item
        chosen = best_item

    if chosen is None:
        # Helpful fallback to WaPOR recommendation when intent is broad/unclear
        chosen = next((it for it in all_items if it["id"] == "recommend_setup"), all_items[0])

    params = dict(chosen.get("default_params") or {})
    if chosen["job_type"] == "custom_formula":
        raw_tpl = params.get("formula")
        resolved_expr = _substitute_equation_defaults(raw_tpl, params.get("parameters") or [])
        if resolved_expr:
            params["formula"] = resolved_expr
        params.pop("parameters", None)
        params.setdefault("start", eff_start)
        params.setdefault("end", eff_end)
    elif chosen["job_type"] in (
        "timeseries",
        "area_summary",
        "derived",
        "weakpoints",
        "growth_stages",
        "recommend",
        "raster_stats",
        "pixel_inspect",
        "pixel_nl_query",
        "chart_all_pixels",
        "crop_phenology",
    ):
        params.setdefault("start", eff_start)
        params.setdefault("end", eff_end)
        if active_variable and chosen["job_type"] in ("raster_stats", "pixel_inspect", "pixel_nl_query", "chart_all_pixels"):
            if chosen["id"] != "pixel_nl_highest":
                params["variable"] = active_variable
    if chosen["job_type"] == "search_references":
        params["query"] = text
    elif chosen["job_type"] == "get_dataset_info":
        params.setdefault("variable", _best_variable_code_for_stem("AETI", preferred_level=eff_level) or "L3-AETI-D")

    return {
        "matched_suggestion_id": chosen["id"],
        "label": chosen["label"],
        "mcp_tool": chosen["mcp_tool"],
        "job_type": chosen["job_type"],
        "params": params,
        "requires_area": bool(chosen.get("requires_area", True)),
        "is_derived": bool(chosen.get("is_derived", False)),
        "source_variables": list(chosen.get("source_variables") or []),
        "formula": chosen.get("formula"),
        "one_line_explanation": chosen.get("one_line_explanation", ""),
        "info": chosen.get("info"),
    }


# ---------------------------------------------------------------------------
# Open Interactive Chat Router: Conversational Q&A, Typo Auto-Correction &
# Capability-Aware Guidance ("what this app can & cannot do")
# ---------------------------------------------------------------------------

_SPELL_VOCAB: tuple[str, ...] = (
    "evapotranspiration",
    "transpiration",
    "evaporation",
    "interception",
    "precipitation",
    "rainfall",
    "biomass",
    "productivity",
    "uniformity",
    "weakpoints",
    "weak",
    "zones",
    "growth",
    "stages",
    "phenology",
    "establishment",
    "development",
    "senescence",
    "recommend",
    "resolution",
    "coverage",
    "validation",
    "accuracy",
    "references",
    "documentation",
    "moisture",
    "deficit",
    "balance",
    "irrigation",
    "formula",
    "calculate",
    "summary",
    "seasonal",
    "variables",
    "catalog",
    "regions",
    "dashboard",
    "export",
    "shapefile",
    "geotiff",
    "geojson",
    "excel",
    "qgis",
    "aeti",
    "gbwp",
    "nbwp",
    "dulq",
)

_GREETING_RE = re.compile(
    r"^(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|greetings|yo|salut|salam|marhaba)\b[!.,?\s]*$",
    re.IGNORECASE,
)

_HELP_CAPABILITIES_RE = re.compile(
    r"(?:what\s+can\s+(?:you|this\s+app)\s+do|how\s+(?:does\s+this|do\s+i)\s+(?:use|work)|help\b|capabilities|features|list\s+tools|what\s+tools|guide\s+me|getting\s+started|tutorial)",
    re.IGNORECASE,
)

_DASHBOARD_CMD_RE = re.compile(
    r"(?:open|show|view|launch|go\s+to)\s+(?:the\s+)?(?:interactive\s+)?dashboard",
    re.IGNORECASE,
)

_EXPLAIN_RE = re.compile(
    r"^(?:what\s+(?:is|are|does)|explain|define|tell\s+me\s+about|meaning\s+of|difference\s+between|how\s+(?:is|are)\s+.+\s+calculated|how\s+to\s+(?:export|upload|import|draw|select|use))",
    re.IGNORECASE,
)

_OUT_OF_SCOPE_RULES: list[dict[str, Any]] = [
    {
        "id": "crop_yield_soil_chem",
        "pattern": re.compile(
            r"\b(?:crop\s+yield|grain\s+yield|wheat\s+yield|ton(?:s|nes)?\s*(?:/|per)\s*ha|harvest\s+index|fertiliz|nitrogen|phosphorus|potassium|npk|salinity|soil\s+ph|soil\s+type|soil\s+texture|pesticid|pest\b|disease|fungus|weed)\b",
            re.IGNORECASE,
        ),
        "title": "Crop yield (tons/ha) and soil chemistry are outside raw FAO WaPOR v3",
        "explanation": (
            "Raw FAO WaPOR v3 measures surface water fluxes (AETI, T, E, I, RET, PCP, RSM) and satellite carbon uptake "
            "(NPP, TBP, GBWP, NBWP) — it does not directly output grain yield in tons/ha, soil nutrients/salinity, or pest/disease status."
        ),
        "correction": (
            "What this app CAN do instead: compute raw Net Primary Production (L3-NPP-D), Annual Total Biomass Production (TBP), "
            "or Gross/Net Biomass Water Productivity (GBWP / NBWP) for your field, then export to Excel or GeoTIFF to multiply by your crop's harvest index in QGIS."
        ),
        "actions": [
            {"label": "Calculate Biomass Growth (NPP)", "prompt": "calculate biomass growth / net primary production (NPP)", "suggestion_id": "ts_npp"},
            {"label": "Calculate Water Productivity (GBWP)", "prompt": "calculate water productivity (GBWP: biomass per m³ of water)", "suggestion_id": "derived_biomass_wp"},
            {"label": "Search FAO Methodology Docs", "prompt": "search FAO-56 and WaPOR documentation", "suggestion_id": "tool_search_references"},
        ],
    },
    {
        "id": "weather_forecast",
        "pattern": re.compile(
            r"\b(?:forecast|predict|next\s+week|tomorrow|future\s+rain|future\s+weather|air\s+temperature|wind\s+speed|relative\s+humidity|solar\s+radiation|202[7-9]|203\d)\b",
            re.IGNORECASE,
        ),
        "title": "Weather forecasts and raw meteorological variables are not in WaPOR v3",
        "explanation": (
            "FAO WaPOR v3 provides historical and near-real-time satellite observations (2018–present, ~10-day dekads), "
            "not future weather forecasts or standalone temperature, wind, or humidity grids."
        ),
        "correction": (
            "What this app CAN do instead: retrieve historical & near-real-time satellite Precipitation (L1-PCP-D) "
            "and Reference Evapotranspiration (L1-RET-D, which integrates atmospheric evaporative demand)."
        ),
        "actions": [
            {"label": "Calculate Rainfall (PCP)", "prompt": "calculate rainfall / precipitation (PCP)", "suggestion_id": "ts_pcp"},
            {"label": "Calculate Reference ET (RET)", "prompt": "calculate reference evapotranspiration (RET)", "suggestion_id": "ts_ret"},
            {"label": "Calculate Irrigation Balance (AETI - PCP)", "prompt": "calculate irrigation water balance (AETI - PCP)", "suggestion_id": f"derived_{'WATER_BALANCE_AETI_MINUS_PCP'.lower()}"},
        ],
    },
    {
        "id": "optical_imagery_ndvi",
        "pattern": re.compile(
            r"\b(?:sentinel[\s-]?2|landsat|true\s+color|rgb\s+imag|ndvi\b|evi\b|ndwi\b|sar\b|radar\b|drone\b|aerial\s+photo)\b",
            re.IGNORECASE,
        ),
        "title": "Raw optical reflectance bands (Sentinel-2 RGB / NDVI) are not served by WaPOR v3",
        "explanation": (
            "WaPOR v3 delivers derived agro-hydrological fluxes rather than raw Sentinel-2/Landsat reflectance bands or NDVI values "
            "(only NDVI observation-gap quality rasters, QUAL-NDVI, exist in the catalog)."
        ),
        "correction": (
            "What this app CAN do instead: track canopy vigor and crop cover directly via 20 m Transpiration (L3-T-D), "
            "Net Primary Production (L3-NPP-D), and Transpiration Fraction (T / AETI)."
        ),
        "actions": [
            {"label": "Calculate Transpiration Fraction (T / AETI)", "prompt": "calculate transpiration fraction (T / AETI)", "suggestion_id": "derived_t_over_aeti"},
            {"label": "Calculate Crop Transpiration (T)", "prompt": "calculate crop transpiration (T)", "suggestion_id": "ts_t"},
            {"label": "Map Spatial Uniformity & Weak Zones", "prompt": "calculate uniformity (CU / DUlq) and weak zones", "suggestion_id": "weakpoints_uniformity"},
        ],
    },
    {
        "id": "groundwater_hydraulics",
        "pattern": re.compile(
            r"\b(?:groundwater|aquifer|water\s+table|borehole|well\s+depth|pump\s+flow|canal\s+discharge|reservoir\s+volume|water\s+price|cost\s+per\s+m3|profit|revenue)\b",
            re.IGNORECASE,
        ),
        "title": "Groundwater depth, pump flow, and financial metrics cannot be measured from WaPOR satellites",
        "explanation": (
            "Satellites observe surface evapotranspiration, rainfall, biomass, and root-zone soil moisture — "
            "not subsurface aquifer levels, pipe/canal discharge meters, or farm economics."
        ),
        "correction": (
            "What this app CAN do instead: estimate net irrigation water demand / blue water consumption via "
            "Irrigation Water Balance (AETI - PCP) or check Relative Soil Moisture (RSM)."
        ),
        "actions": [
            {"label": "Calculate Water Balance (AETI - PCP)", "prompt": "calculate irrigation water balance (AETI - PCP)", "suggestion_id": f"derived_{'WATER_BALANCE_AETI_MINUS_PCP'.lower()}"},
            {"label": "Calculate Soil Moisture (RSM)", "prompt": "calculate relative soil moisture (RSM)", "suggestion_id": "ts_rsm"},
            {"label": "Recommend Best WaPOR Setup", "prompt": "recommend best WaPOR version and resolution", "suggestion_id": "recommend_setup"},
        ],
    },
    {
        "id": "bias_correction_policy",
        "pattern": re.compile(
            r"\b(?:bias[\s-]?correct|post[\s-]?process|0\.78|calibrated\s+csv|override\s+raw)\b",
            re.IGNORECASE,
        ),
        "title": "Raw-WaPOR-Only Policy: no hidden post-processing or bias-correction factors",
        "explanation": (
            "By design, this app enforces a strict Raw FAO WaPOR v3 policy. Every number traces directly to official "
            "FAO GISMGR 2.0 rasters (raw pixel × catalog scale factor + offset) with zero silent scaling adjustments."
        ),
        "correction": (
            "What you CAN do transparently: run a visible Custom Formula (e.g. `AETI * 0.9` or `AETI / RET`) — it will be "
            "explicitly labeled `is_derived: true` with your exact formula and raw source variables recorded in every export."
        ),
        "actions": [
            {"label": "Try Custom Formula (AETI / RET)", "prompt": "divide AETI by RET", "suggestion_id": "custom_formula"},
            {"label": "Check Nearby FAO Validation Studies", "prompt": "check nearby FAO validation accuracy", "suggestion_id": "tool_get_nearby_validation"},
        ],
    },
]


def _autocorrect_tokens(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Spell-correct typos in agro-hydrological terms using difflib while preserving variable codes and dates."""
    corrections: list[tuple[str, str]] = []
    # Do not touch ISO dates, numbers, math operators, or uppercase WaPOR codes
    vocab_set = set(_SPELL_VOCAB)

    def _replace(match: re.Match[str]) -> str:
        word = match.group(0)
        low = word.lower()
        if len(low) < 4 or low in vocab_set or word.isupper():
            return word
        # Ignore common English stop/conversational words so we never falsely rewrite valid words
        if low in {
            "what", "when", "where", "which", "this", "that", "these", "those", "with", "from", "into",
            "about", "please", "show", "give", "make", "need", "want", "have", "does", "using", "field",
            "fields", "farm", "crop", "crops", "water", "area", "areas", "data", "help", "hello", "open",
            "total", "mean", "average", "high", "lower", "best", "good", "compare", "check", "find",
            "upload", "import", "download", "save", "draw", "click", "select", "season", "winter",
            "summer", "wheat", "maize", "rice", "cotton", "potato", "soil", "plant", "plants", "leaf",
            "leaves", "daily", "monthly", "annual", "dekad", "dekadal", "pixel", "pixels", "layer",
            "layers", "chart", "table", "graph", "report", "file", "files", "dark", "light", "mode",
            "tell", "joke", "weather", "forecast", "yield", "tractor", "hello", "thanks", "thank",
            "divide", "multiply", "subtract", "ratio", "between", "over", "plus", "minus", "times",
        }:
            return word
        matches = difflib.get_close_matches(low, _SPELL_VOCAB, n=1, cutoff=0.76)
        if matches and matches[0] != low:
            corrections.append((word, matches[0]))
            return matches[0]
        return word

    corrected = re.sub(r"\b[a-zA-Z]{4,}\b", _replace, text)
    return corrected, corrections


def _build_explanation_reply(text: str, preferred_level: str) -> dict[str, Any] | None:
    """Answer conceptual questions about WaPOR variables, derived ratios, resolutions, or how-to steps directly."""
    tl = text.lower()

    # Check if user asks how to upload / export / draw / use QGIS / dashboard
    if any(k in tl for k in ("export", "download", "qgis", "shapefile", "geotiff", "excel")):
        return {
            "reply_mode": "direct_reply",
            "title": "How to Export Results (GeoJSON, Shapefile, GeoTIFF, Excel & QGIS)",
            "assistant_message": (
                "Every analysis card (and the **Interactive Dashboard**) provides one-click downloads:\n"
                "• **GeoJSON / ESRI Shapefile (.zip)** — study area polygons + exact pixel-contoured persistent weak zones.\n"
                "• **GeoTIFF (.tif)** — georeferenced raw or derived raster (for custom formulas, choose `raster` mode).\n"
                "• **Excel (.xlsx)** — one sheet per indicator/area plus a `Metadata` sheet with source variables, formulas, and FAO attribution.\n"
                "• **Multi-area Batch** — select 2+ areas in the left `Areas` dock and all exports automatically bundle every area together."
            ),
            "suggested_actions": [
                {"label": "Open Interactive Dashboard", "action_type": "open_dashboard"},
                {"label": "Calculate Evapotranspiration (AETI)", "prompt": "calculate evapotranspiration (AETI)", "suggestion_id": "ts_aeti"},
            ],
        }

    if any(k in tl for k in ("l1", "l2", "l3", "resolution", "v2", "v3", "difference between")):
        return {
            "reply_mode": "direct_reply",
            "title": "FAO WaPOR v3 Spatial Levels (L1 vs L2 vs L3)",
            "assistant_message": (
                "FAO WaPOR v3 provides **57 verified raw variables** across three spatial resolutions:\n"
                "• **L1 (~300 m, climate ~5–30 km):** Global coverage (2018–present), max 500,000 km² per call — ideal for basins and climate inputs (`L1-RET-D`, `L1-PCP-D`).\n"
                "• **L2 (~100 m):** Africa & Near East continental coverage, max 50,000 km² per call — ideal for districts and large schemes.\n"
                "• **L3 (20 m UTM, 10 m in THR):** 37 high-resolution irrigated agricultural areas, max 2,500 km² per call — ideal for field uniformity (`CU`/`DUlq`) and weak-zone detection."
            ),
            "suggested_actions": [
                {"label": "Recommend Best Setup for My Area", "prompt": "recommend best WaPOR version and resolution", "suggestion_id": "recommend_setup"},
                {"label": "List 20 m L3 Regions", "prompt": "list high-resolution 20 m Level-3 regions", "suggestion_id": "tool_list_l3_regions"},
            ],
        }

    if any(k in tl for k in ("uniformity", "cu ", "cu?", "dulq", "du_lq", "weak zone", "weakpoint", "z-score")):
        return {
            "reply_mode": "direct_reply",
            "title": "Irrigation Uniformity (CU, DUlq, CV) & Persistent Weak Zones",
            "assistant_message": (
                "Spatial diagnostics run on 20 m `L3-AETI-D` (and optional `T/AETI`) with a 30 m inward edge buffer:\n"
                "• **Christiansen Uniformity (CU):** `100 × (1 − MAD / mean)` — measures overall field evenness (≥ 85% is strong for center pivots).\n"
                "• **Low-Quarter Distribution Uniformity (DUlq):** `100 × (mean of lowest 25% pixels / field mean)` — highlights under-irrigated zones.\n"
                "• **Persistent Weak Zones:** Connected 20 m pixel clusters staying at spatial z-score `≤ −1.5` for consecutive dekads, rendered as exact pixel-contoured polygons."
            ),
            "suggested_actions": [
                {"label": "Run Uniformity & Weak Zones Now", "prompt": "calculate uniformity (CU / DUlq) and weak zones", "suggestion_id": "weakpoints_uniformity"},
            ],
        }

    # Check persisted database equations first (gives full formula, interpretation & authoritative source!)
    for eq in _load_db_equations_safe():
        code_l = eq["code"].lower()
        name_l = eq["name"].lower()
        name_base = re.sub(r"\s*\([^)]*\)", "", name_l).strip()
        code_hit = bool(re.search(rf"\b{re.escape(code_l)}\b", tl)) if len(code_l) >= 2 else False
        name_hit = bool(name_base and len(name_base) >= 5 and name_base in tl)
        if code_hit or name_hit:
            params_list = eq.get("parameters") or []
            param_line = ""
            if params_list:
                p_txt = ", ".join(
                    f"`{p['symbol']}` ({p['name']}, default `{p.get('default')}`)" for p in params_list
                )
                param_line = f"\n• **Parameters / Inputs:** {p_txt}"
            return {
                "reply_mode": "direct_reply",
                "title": f"{eq['name']} — {eq['category']}",
                "assistant_message": (
                    f"{eq['description']}\n"
                    f"• **Equation:** `{eq['formula_display']}` (unit: `{eq['unit']}`, `is_derived: true`)\n"
                    f"• **Raw WaPOR v3 Inputs:** `{', '.join(eq.get('required_wapor_vars') or [])}`"
                    f"{param_line}\n"
                    f"• **Interpretation:** {eq.get('interpretation', '')}\n"
                    f"• **Source:** {eq['source_citation']}"
                ),
                "equation_info": eq,
                "suggested_actions": [
                    {
                        "label": f"Calculate {eq['code']}",
                        "prompt": f"calculate {eq['name']} — {eq['formula_display']}",
                        "suggestion_id": eq["id"],
                    }
                ],
            }

    # Check derived indicators
    for ind_id, spec in DERIVED_INDICATOR_SPECS.items():
        tokens_check = [ind_id.lower(), spec["name"].lower(), spec["formula"].lower()]
        if ind_id == "T_OVER_AETI":
            tokens_check += ["t/aeti", "t over aeti", "transpiration fraction"]
        elif ind_id == "AETI_OVER_RET":
            tokens_check += ["aeti/ret", "relative et", "relative evapotranspiration"]
        elif ind_id == "BIOMASS_WP":
            tokens_check += ["gbwp", "water productivity", "crop per drop"]
        elif ind_id == "NET_BIOMASS_WP":
            tokens_check += ["nbwp", "net water productivity"]
        elif ind_id == "WATER_DEFICIT_INDEX":
            tokens_check += ["water deficit", "deficit index"]
        elif ind_id == "WATER_BALANCE_AETI_MINUS_PCP":
            tokens_check += ["water balance", "aeti - pcp", "aeti-pcp"]
        elif ind_id == "E_OVER_AETI":
            tokens_check += ["e/aeti", "evaporation fraction", "evaporation loss"]

        if any(tok in tl for tok in tokens_check):
            return {
                "reply_mode": "direct_reply",
                "title": f"{spec['name']} (Derived Indicator)",
                "assistant_message": (
                    f"{spec['plain_definition']}\n"
                    f"• **Formula:** `{spec['formula']}` (unit: `{spec['unit']}`, `is_derived: true`)\n"
                    f"• **Raw WaPOR v3 Inputs:** `{spec['numerator_stem']}` and `{spec['denominator_stem']}`."
                ),
                "suggested_actions": [
                    {
                        "label": f"Calculate {spec['name']}",
                        "prompt": _DERIVED_FRIENDLY_META.get(ind_id, (f"calculate {spec['name']}",))[0],
                        "suggestion_id": f"derived_{ind_id.lower()}",
                    }
                ],
            }

    # Check raw WaPOR v3 stems
    for stem, (lbl, desc, _prio, kws) in _STEM_PLAIN_GLOSS.items():
        if re.search(rf"\b{re.escape(stem.lower())}\b", tl) or any(k in tl for k in kws if k != "calculate" and len(k) >= 4):
            code = _best_variable_code_for_stem(stem, preferred_level=preferred_level, preferred_freq="D")
            unit = parse_variable_code(code)["unit"] if code else ""
            return {
                "reply_mode": "direct_reply",
                "title": f"{stem} — Raw FAO WaPOR v3 Variable",
                "assistant_message": (
                    f"**{stem}** (`{code}`, unit `{unit}`, `is_derived: false`): {desc}.\n"
                    f"Retrieved directly from official FAO GISMGR 2.0 rasters using only catalog scale/offset and nodata masks."
                ),
                "suggested_actions": [
                    {"label": f"Run {lbl}", "prompt": lbl, "suggestion_id": f"ts_{stem.lower()}"},
                    {"label": "List All 57 Raw Variables", "prompt": "list available WaPOR v3 variables", "suggestion_id": "tool_list_variables"},
                ],
            }

    return None


def analyze_open_chat_message(
    message: str,
    *,
    suggestion_id: str | None = None,
    preferred_level: str = "L3",
    start: str = "2024-11-21",
    end: str = "2025-05-31",
    has_area: bool = False,
    active_variable: str | None = None,
    active_stat: str | None = None,
    active_mode: str | None = None,
    field_key: str | None = None,
    field_name: str | None = None,
    loaded_variables: list[str] | None = None,
) -> dict[str, Any]:
    """Open-ended conversational router for WaPOR v3 chat.

    Handles greetings, capability questions, variable/method explanations, out-of-scope
    corrections (telling the user honestly what the app can/cannot do), typo auto-correction,
    missing-area guidance, pixel/statistics analytics, English crop Q&A, and executable MCP-backed intents.
    """
    raw_text = (message or "").strip()
    if not raw_text:
        return {
            "reply_mode": "direct_reply",
            "evidence_type": "WaPOR observation",
            "title": "Ask WaPOR Anything",
            "assistant_message": "Type any question, calculation, or custom formula (e.g. `calculate evapotranspiration`, `Which pixel has the highest average actual evapotranspiration?`, or `How many days is the winter wheat growing season?`).",
            "suggested_actions": [
                {"label": "Calculate Evapotranspiration", "prompt": "calculate evapotranspiration (AETI)", "suggestion_id": "ts_aeti"},
                {"label": "Recommend WaPOR Setup", "prompt": "recommend best WaPOR version and resolution", "suggestion_id": "recommend_setup"},
            ],
        }

    # 1. Explicit clicked suggestion always executes directly
    if suggestion_id:
        intent = resolve_chat_intent(
            raw_text,
            suggestion_id=suggestion_id,
            preferred_level=preferred_level,
            start=start,
            end=end,
            active_variable=active_variable,
            loaded_variables=loaded_variables,
        )
        if intent["job_type"] == "pixel_nl_query":
            if active_stat and intent["matched_suggestion_id"] != "pixel_nl_highest":
                norm_st = active_stat.strip().lower()
                if norm_st in ("mean", "max", "min", "sum", "cumulative_total"):
                    intent["params"]["metric"] = norm_st
            if active_mode:
                intent["params"]["mode"] = active_mode
            if field_name:
                intent["params"]["field_name"] = field_name
        elif intent["job_type"] == "crop_phenology":
            if field_key:
                intent["params"]["field_key"] = field_key
            if field_name:
                intent["params"]["field_name"] = field_name
        if intent["requires_area"] and not has_area:
            return _build_need_area_reply(intent, correction_note=None)
        return {"reply_mode": "job", "intent": intent, "correction_note": None}

    # 2. Direct UI commands ("open pixel-to-pixel mode" / "open field view" / "open dashboard")
    if _PIXEL_TO_PIXEL_CMD_RE.search(raw_text):
        return {
            "reply_mode": "direct_reply",
            "ui_action": "open_pixel_to_pixel_mode",
            "evidence_type": "Derived signal",
            "title": "Opening Pixel-to-Pixel Mode",
            "assistant_message": "Opening your selected field in **Field View → Pixel Data** so you can click any pixel or pick by ID to inspect its deterministic `#ID`, time series, and whole-selected-period statistics.",
            "suggested_actions": [
                {"label": "Mean / Average (Whole Selected Period)", "prompt": "mean / average per pixel — whole selected period", "suggestion_id": "stats_mean_whole_period"},
                {"label": "Chart All Pixels", "prompt": "chart all pixels in field", "suggestion_id": "chart_all_pixels"},
            ],
        }
    if _FIELD_VIEW_CMD_RE.search(raw_text):
        return {
            "reply_mode": "direct_reply",
            "ui_action": "open_field_view",
            "evidence_type": "Derived signal",
            "title": "Opening Field-Scoped View",
            "assistant_message": "Opening a dedicated **Field View** tab scoped solely to your currently selected study area (its map, layers, pixel inspector, stats, and charts).",
            "suggested_actions": [
                {"label": "Chart All Pixels", "prompt": "chart all pixels in field", "suggestion_id": "chart_all_pixels"},
                {"label": "Maximum Per Pixel", "prompt": "show the maximum per pixel for the whole season", "suggestion_id": "stats_max_per_pixel"},
            ],
        }
    if _DASHBOARD_CMD_RE.search(raw_text):
        return {
            "reply_mode": "direct_reply",
            "ui_action": "open_dashboard",
            "evidence_type": "Derived signal",
            "title": "Opening Interactive Dashboard",
            "assistant_message": "Opened the **Interactive Analytics Dashboard** where you can switch chart types, sort/filter data tables, inspect raw provenance, and export all session results.",
            "suggested_actions": [
                {"label": "Calculate Evapotranspiration (AETI)", "prompt": "calculate evapotranspiration (AETI)", "suggestion_id": "ts_aeti"},
                {"label": "Uniformity & Weak Zones", "prompt": "calculate uniformity (CU / DUlq) and weak zones", "suggestion_id": "weakpoints_uniformity"},
            ],
        }

    # 2a. English-only FAO crop reference Q&A & confirmation-gated crop suggestion (Sections 10 & 11)
    crop_routed = parse_crop_chat_intent(
        raw_text,
        preferred_level=preferred_level,
        start=start,
        end=end,
        field_key=field_key,
        field_name=field_name,
    )
    if crop_routed is not None:
        if crop_routed.get("reply_mode") == "direct_reply":
            return crop_routed
        c_intent = crop_routed["intent"]
        if c_intent["requires_area"] and not has_area:
            return _build_need_area_reply(c_intent, correction_note=None)
        return {"reply_mode": "job", "intent": c_intent, "correction_note": None}

    # 2b. Explicit pixel inspection ("chart pixel 3", "compare pixel 1 and pixel 4", "what happened at pixel 2 in June", "chart all pixels")
    px_direct = parse_pixel_chat_intent(
        raw_text,
        preferred_level=preferred_level,
        start=start,
        end=end,
        active_variable=active_variable,
        loaded_variables=loaded_variables,
    )
    if px_direct is not None:
        if px_direct["requires_area"] and not has_area:
            return _build_need_area_reply(px_direct, correction_note=None)
        return {"reply_mode": "job", "intent": px_direct, "correction_note": None}

    # 2b-ii. Section 3 Natural-Language pixel ranking / range highlight / clarifying questions
    nl_px = parse_pixel_nl_chat_intent(
        raw_text,
        preferred_level=preferred_level,
        start=start,
        end=end,
        active_variable=active_variable,
        active_stat=active_stat,
        active_mode=active_mode,
        field_name=field_name,
    )
    if nl_px is not None:
        if nl_px.get("reply_mode") == "direct_reply":
            return nl_px
        nl_intent = nl_px["intent"]
        if nl_intent["requires_area"] and not has_area:
            return _build_need_area_reply(nl_intent, correction_note=None)
        return {"reply_mode": "job", "intent": nl_intent, "correction_note": None}

    # 2c. Explicit per-pixel / per-period statistics requests ("show the maximum per pixel for the whole season", "average per dekad across my field", "cumulative total per pixel per month")
    st_direct = parse_stats_chat_intent(
        raw_text,
        preferred_level=preferred_level,
        start=start,
        end=end,
        active_variable=active_variable,
    )
    if st_direct is not None:
        if st_direct["requires_area"] and not has_area:
            return _build_need_area_reply(st_direct, correction_note=None)
        return {"reply_mode": "job", "intent": st_direct, "correction_note": None}

    # 3. Greeting / Help / What can this app do?
    if _GREETING_RE.match(raw_text) or _HELP_CAPABILITIES_RE.search(raw_text):
        live_count = len(_inspect_live_mcp_tools())
        return {
            "reply_mode": "direct_reply",
            "title": "How I Can Help You Analyze FAO WaPOR v3 Data",
            "assistant_message": (
                f"I am connected live to **{live_count} FAO WaPOR v3 MCP tools** and **57 verified raw satellite datasets** (L1 300 m, L2 100 m, L3 20 m). Here is what you can ask or do:\n"
                "• **Select any area on Earth:** Draw with Polygon/Rect/Circle/Lasso, auto-detect fields with **Magic Wand**, edit vertices, or import GeoJSON / KML / zipped Shapefile.\n"
                "• **Raw Satellite Series:** Evapotranspiration (`AETI`), Transpiration (`T`), Evaporation (`E`), Biomass (`NPP`), Rainfall (`PCP`), Reference ET (`RET`), Soil Moisture (`RSM`).\n"
                "• **Derived Agronomy & Diagnostics:** 7 labeled derived indicators (`T/AETI`, `AETI/RET`, `GBWP`, `NBWP`, `AETI-PCP`, etc.), 4-phase crop growth stages, spatial uniformity (`CU`/`DUlq`) + exact pixel-contoured weak zones, and **Custom Formulas** (e.g. `divide AETI by RET`).\n"
                "• **Explore & Export:** Open results in the **Interactive Dashboard** or export to GeoJSON, Shapefile, GeoTIFF, multi-sheet Excel, or QGIS."
            ),
            "suggested_actions": [
                {"label": "Recommend WaPOR Setup", "prompt": "recommend best WaPOR version and resolution", "suggestion_id": "recommend_setup"},
                {"label": "Calculate Evapotranspiration (AETI)", "prompt": "calculate evapotranspiration (AETI)", "suggestion_id": "ts_aeti"},
                {"label": "Uniformity & Weak Zones", "prompt": "calculate uniformity (CU / DUlq) and weak zones", "suggestion_id": "weakpoints_uniformity"},
                {"label": "List All 57 Raw Variables", "prompt": "list available WaPOR v3 variables", "suggestion_id": "tool_list_variables"},
            ],
        }

    # 4. Out-of-scope requests -> honest correction + actionable WaPOR alternatives
    for rule in _OUT_OF_SCOPE_RULES:
        if rule["pattern"].search(raw_text):
            return {
                "reply_mode": "direct_reply",
                "out_of_scope_id": rule["id"],
                "title": rule["title"],
                "assistant_message": f"{rule['explanation']}\n\n**Correction / What you can run here:** {rule['correction']}",
                "suggested_actions": rule["actions"],
            }

    # 5. Conceptual / "what is X?" / "explain Y" questions (answer directly before running a job)
    if _EXPLAIN_RE.search(raw_text) and not re.search(r"\b(?:calculate|compute|run|plot|chart|analyze)\b", raw_text, re.IGNORECASE):
        expl = _build_explanation_reply(raw_text, preferred_level=preferred_level)
        if expl is not None:
            return expl

    # 6. Auto-correct typos in agro-hydrological terms
    corrected_text, corrections = _autocorrect_tokens(raw_text)
    correction_note: str | None = None
    if corrections:
        pairs = ", ".join(f'"{orig}" → "{fix}"' for orig, fix in corrections)
        correction_note = f"Auto-corrected typo(s): {pairs}"

    # 7. Check explicit variable code or natural math formula first
    if _VAR_CODE_RE.search(corrected_text) or parse_natural_formula_text(corrected_text):
        intent = resolve_chat_intent(
            corrected_text,
            preferred_level=preferred_level,
            start=start,
            end=end,
        )
        if intent["requires_area"] and not has_area:
            return _build_need_area_reply(intent, correction_note=correction_note)
        return {"reply_mode": "job", "intent": intent, "correction_note": correction_note}

    # 8. Measure match confidence against all live MCP suggestions (prevent blind fallback on unrelated chatter!)
    all_items = build_mcp_suggestions(preferred_level=preferred_level)
    stop_words = {
        "calculate", "compute", "show", "get", "me", "my", "the", "for", "from", "to", "in", "of",
        "on", "this", "area", "field", "please", "what", "is", "can", "you", "want", "need", "do",
    }
    q_tokens = [tok for tok in re.split(r"[^a-z0-9/_-]+", corrected_text.lower()) if len(tok) >= 2 and tok not in stop_words]
    best_score = 0.0
    for item in all_items:
        kw_set = " ".join(item.get("keywords", []) + [item["label"], item["one_line_explanation"]]).lower()
        score = 0.0
        for tok in q_tokens:
            if tok in item["label"].lower():
                score += 3.0
            elif tok in kw_set:
                score += 1.5
        if score > best_score:
            best_score = score

    # Phrase-level domain check
    domain_phrases = (
        "uniform", "weak", "water productivity", "gbwp", "nbwp", "growth stage", "phenolog",
        "recommend", "resolution", "coverage", "transpiration", "evapotranspiration", "evaporation",
        "deficit", "water balance", "rainfall", "precipitation", "biomass", "soil moisture",
        "validation", "reference", "fao-56", "l3 region", "variable", "dataset", "aeti", "npp", "ret", "pcp", "rsm", "tbp",
        "beneficial fraction", "adequacy", "effective precipitation", "relative water supply",
        "consumed fraction", "gross irrigation", "coefficient of variation", "agb", "wpb", "rws", "reti", "etc",
    )
    has_domain_hit = any(p in corrected_text.lower() for p in domain_phrases)

    if best_score < 2.5 and not has_domain_hit:
        # Unrecognized / conversational off-topic prompt -> politely guide user to what this app CAN do
        return {
            "reply_mode": "direct_reply",
            "title": "I'm Specialized in Raw FAO WaPOR v3 Satellite Water Analytics",
            "assistant_message": (
                f'I didn\'t recognize a WaPOR analysis task in `"{raw_text}"`.'
                + (f" ({correction_note})" if correction_note else "")
                + "\n\nHere is what I can run for your study area right now — click any option below, or type a custom math formula like `AETI / RET`:"
            ),
            "correction_note": correction_note,
            "suggested_actions": [
                {"label": "Recommend WaPOR Setup", "prompt": "recommend best WaPOR version and resolution", "suggestion_id": "recommend_setup"},
                {"label": "Calculate Evapotranspiration (AETI)", "prompt": "calculate evapotranspiration (AETI)", "suggestion_id": "ts_aeti"},
                {"label": "Calculate Water Productivity (GBWP)", "prompt": "calculate water productivity (GBWP: biomass per m³ of water)", "suggestion_id": "derived_biomass_wp"},
                {"label": "Uniformity & Weak Zones", "prompt": "calculate uniformity (CU / DUlq) and weak zones", "suggestion_id": "weakpoints_uniformity"},
                {"label": "4-Phase Growth Stages", "prompt": "analyze crop growth stages (establishment to senescence)", "suggestion_id": "growth_stages"},
            ],
        }

    # 9. Valid actionable WaPOR intent -> run job (or politely ask for an area with quick-load buttons!)
    intent = resolve_chat_intent(
        corrected_text,
        preferred_level=preferred_level,
        start=start,
        end=end,
    )
    if intent["requires_area"] and not has_area:
        return _build_need_area_reply(intent, correction_note=correction_note)
    return {"reply_mode": "job", "intent": intent, "correction_note": correction_note}


def _build_need_area_reply(intent: dict[str, Any], *, correction_note: str | None) -> dict[str, Any]:
    return {
        "reply_mode": "need_area",
        "title": f"Select a Study Area to Run: {intent['label']}",
        "assistant_message": (
            f"I understood you want to run **{intent['label']}** via MCP tool `{intent['mcp_tool']}`, "
            "but no study area is selected on the map yet.\n\n"
            "Draw a polygon/circle/lasso on the map, import GeoJSON/KML/Shapefile, click Magic Wand — or load a sample field below and I will run it automatically:"
        ),
        "correction_note": correction_note,
        "matched_intent": intent,
        "suggested_actions": [
            {
                "label": "Load Bekaa Valley (L3 BKA) & Run",
                "action_type": "load_sample_and_run",
                "sample_id": "sample_bekaa",
                "prompt": intent["label"],
                "suggestion_id": intent["matched_suggestion_id"],
            },
            {
                "label": "Load East Nile Delta (L3 ENO) & Run",
                "action_type": "load_sample_and_run",
                "sample_id": "sample_east_nile",
                "prompt": intent["label"],
                "suggestion_id": intent["matched_suggestion_id"],
            },
            {"label": "Draw Polygon on Map", "action_type": "activate_tool", "tool": "polygon"},
        ],
    }
