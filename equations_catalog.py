"""Curated FAO WaPOR v3 & Irrigation Performance Equation Catalog.

Seeded into the `equations` database table so every equation is queryable via
SQLAlchemy/Alembic, surfaced in chat autocomplete suggestions, and accompanied by
an explicit plain-language explanation and authoritative literature source.

Strict Raw-WaPOR-Only Policy:
  - Pure WaPOR formulas (`computable_mode="formula"` or `"spatial"`) consume only
    raw FAO WaPOR v3 variables (`AETI`, `T`, `E`, `NPP`, `RET`, `PCP`, `RSM`).
  - Parameterized crop/system equations (`"parameterized"`) and field-measured
    applied-irrigation equations (`"external_input"`) explicitly declare every
    non-WaPOR constant (`HI`, `AOT`, `fc`, `MC`, `Kc`, `Ea`, `LR`, `Ia`) as a
    user-editable assumption rather than hidden post-processing.
"""

from __future__ import annotations

from typing import Any

DEFAULT_EQUATIONS: list[dict[str, Any]] = [
    {
        "id": "eq_tbp",
        "code": "TBP",
        "name": "Total Biomass Production (TBP)",
        "category": "Biomass & Yield",
        "formula_display": "TBP = (NPP × 22.222) / 1000",
        "formula_engine": "(NPP * 22.222) / 1000",
        "required_wapor_vars": ["NPP"],
        "parameters": [],
        "unit": "t DM/ha/day",
        "description": (
            "Converts raw FAO WaPOR Net Primary Production (NPP, g C/m²/day) into Total dry-matter "
            "Biomass Production (TBP, metric tons of dry matter per hectare per day). The factor 22.222 "
            "converts g C/m² to kg DM/ha assuming ~45% carbon content in dry plant biomass (10 / 0.45 = 22.222), "
            "and dividing by 1000 expresses the result in t/ha."
        ),
        "interpretation": (
            "Higher TBP indicates stronger total crop dry-matter accumulation (roots + shoots). "
            "Sum dekadal rates × days per dekad to obtain seasonal TBP in t DM/ha."
        ),
        "source_citation": "FAO (2020) WaPOR Database Methodology v2/v3; FAO WaPOR v3 Manual (GIS OpenCourseWare, 2024).",
        "source_notes": "Derived strictly from raw FAO WaPOR v3 NPP (L3-NPP-D / L2-NPP-D / L1-NPP-D). No hidden calibration.",
        "computable_mode": "formula",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["tbp", "total biomass", "biomass production", "dry matter", "npp", "22.222", "equation", "calculate"],
        "priority": 91,
    },
    {
        "id": "eq_agb",
        "code": "AGB",
        "name": "Above-Ground Biomass (AGB)",
        "category": "Biomass & Yield",
        "formula_display": "AGB = NPP × 22.222 × AoT",
        "formula_engine": "NPP * 22.222 * {AoT}",
        "required_wapor_vars": ["NPP"],
        "parameters": [
            {
                "symbol": "AoT",
                "name": "Above-ground over total biomass ratio",
                "default": 0.85,
                "min": 0.1,
                "max": 1.0,
                "step": 0.01,
                "unit": "dimensionless",
                "required": False,
                "note": "Typical cereal/wheat value is 0.85; root crops use lower values.",
            }
        ],
        "unit": "kg DM/ha/day",
        "description": (
            "Estimates Above-Ground dry Biomass (AGB, kg DM/ha/day) by scaling raw WaPOR Net Primary "
            "Production (NPP) with the crop's above-ground over total biomass ratio (AoT), excluding root biomass."
        ),
        "interpretation": (
            "Useful for tracking canopy and harvestable shoot biomass growth across the season. "
            "Adjust AoT to match your specific crop species."
        ),
        "source_citation": "FAO (2020) WaPOR Database Methodology; FAO WaPOR v3 Manual (GIS OpenCourseWare, 2024).",
        "source_notes": "Uses raw FAO WaPOR v3 NPP multiplied by an explicit user-confirmed AoT crop parameter (not observed by WaPOR).",
        "computable_mode": "parameterized",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["agb", "agbp", "above ground biomass", "aboveground", "aot", "biomass", "npp", "equation", "calculate"],
        "priority": 83,
    },
    {
        "id": "eq_yield",
        "code": "Y",
        "name": "Crop Yield Estimate (Y)",
        "category": "Biomass & Yield",
        "formula_display": "Y = HI × AOT × fc × TBP / (1 − MC)",
        "formula_engine": "{HI} * {AOT} * {fc} * ((NPP * 22.222) / 1000) / (1 - {MC})",
        "required_wapor_vars": ["NPP"],
        "parameters": [
            {
                "symbol": "HI",
                "name": "Harvest Index",
                "default": 0.48,
                "min": 0.05,
                "max": 0.95,
                "step": 0.01,
                "unit": "dimensionless",
                "required": False,
                "note": "Fraction of above-ground biomass that is harvested grain/fruit (e.g., 0.42–0.48 for wheat).",
            },
            {
                "symbol": "AOT",
                "name": "Above-ground over total biomass ratio",
                "default": 0.85,
                "min": 0.1,
                "max": 1.0,
                "step": 0.01,
                "unit": "dimensionless",
                "required": False,
                "note": "Default 0.85 for cereals/wheat.",
            },
            {
                "symbol": "fc",
                "name": "Light-use efficiency correction factor (LUEc)",
                "default": 1.0,
                "min": 0.5,
                "max": 2.0,
                "step": 0.05,
                "unit": "dimensionless",
                "required": False,
                "note": "1.0 for standard C3 crops (wheat); ~1.6–1.8 for C4 crops (maize/sugarcane).",
            },
            {
                "symbol": "MC",
                "name": "Moisture content of harvested yield (μ)",
                "default": 0.15,
                "min": 0.0,
                "max": 0.9,
                "step": 0.01,
                "unit": "fraction (0–1)",
                "required": False,
                "note": "0.15 (15%) for dry wheat grain; higher for fresh produce.",
            },
        ],
        "unit": "t/ha/day (fresh-weight rate)",
        "description": (
            "Estimates fresh harvested crop yield rate from raw WaPOR Total Biomass Production (TBP from NPP) "
            "using crop-specific Harvest Index (HI), above-ground ratio (AOT), light-use efficiency correction (fc), "
            "and harvested moisture content (MC)."
        ),
        "interpretation": (
            "Multiplying daily rate by season length gives seasonal yield in t/ha. Because HI, AOT, fc, and MC "
            "are crop-specific agronomic assumptions, verify them against local field measurements."
        ),
        "source_citation": "FAO WaPOR v3 Manual (GIS OpenCourseWare, 2024); FAO (2020) WaPOR Biomass & Yield Methodology.",
        "source_notes": "Raw WaPOR v3 NPP only; HI, AOT, fc, and MC are explicit user-supplied crop parameters (labeled is_derived=true).",
        "computable_mode": "parameterized",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["yield", "grain yield", "crop yield", "harvest index", "hi", "aot", "mc", "tbp", "equation", "calculate"],
        "priority": 84,
    },
    {
        "id": "eq_wpb",
        "code": "WPb",
        "name": "Biomass Water Productivity (WPb)",
        "category": "Water Productivity",
        "formula_display": "WPb = (TBP / AETI) × 100",
        "formula_engine": "(((NPP * 22.222) / 1000) / AETI) * 100",
        "required_wapor_vars": ["NPP", "AETI"],
        "parameters": [],
        "unit": "kg DM/m³",
        "description": (
            "Measures total dry biomass produced per cubic meter of water consumed by evapotranspiration "
            "(AETI). The factor 100 converts t ha⁻¹ mm⁻¹ directly to kg m⁻³ (since 1 t/ha = 1000 kg/ha "
            "and 1 mm = 10 m³/ha, so 1000 / 10 = 100)."
        ),
        "interpretation": (
            "Higher WPb means more crop dry matter per drop of water consumed. Typical irrigated wheat "
            "values range roughly between 1.5 and 3.5 kg DM/m³ depending on climate and management."
        ),
        "source_citation": "FAO WaPOR v3 Manual (GIS OpenCourseWare, 2024); FAO (2020); Bastiaanssen & Steduto (2017).",
        "source_notes": "100% pure raw FAO WaPOR v3 inputs (NPP and AETI). Zero external parameters required.",
        "computable_mode": "formula",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["wpb", "biomass water productivity", "water productivity", "tbp", "aeti", "gbwp", "crop per drop", "equation", "calculate"],
        "priority": 90,
    },
    {
        "id": "eq_wp",
        "code": "WP",
        "name": "Crop Water Productivity (WP)",
        "category": "Water Productivity",
        "formula_display": "WP = (Y / AETI) × 100",
        "formula_engine": "(({HI} * {AOT} * {fc} * ((NPP * 22.222) / 1000) / (1 - {MC})) / AETI) * 100",
        "required_wapor_vars": ["NPP", "AETI"],
        "parameters": [
            {
                "symbol": "HI",
                "name": "Harvest Index",
                "default": 0.48,
                "min": 0.05,
                "max": 0.95,
                "step": 0.01,
                "unit": "dimensionless",
                "required": False,
                "note": "Harvested grain/fruit fraction (0.42–0.48 for wheat).",
            },
            {
                "symbol": "AOT",
                "name": "Above-ground over total biomass ratio",
                "default": 0.85,
                "min": 0.1,
                "max": 1.0,
                "step": 0.01,
                "unit": "dimensionless",
                "required": False,
                "note": "Default 0.85 for cereals.",
            },
            {
                "symbol": "fc",
                "name": "Light-use efficiency correction factor",
                "default": 1.0,
                "min": 0.5,
                "max": 2.0,
                "step": 0.05,
                "unit": "dimensionless",
                "required": False,
                "note": "1.0 for C3 crops.",
            },
            {
                "symbol": "MC",
                "name": "Harvested moisture content",
                "default": 0.15,
                "min": 0.0,
                "max": 0.9,
                "step": 0.01,
                "unit": "fraction (0–1)",
                "required": False,
                "note": "0.15 (15%) for dry grain.",
            },
        ],
        "unit": "kg/m³",
        "description": (
            "Measures marketable crop yield produced per cubic meter of water consumed (AETI). "
            "Combines raw WaPOR NPP and AETI with crop-specific yield parameters (HI, AOT, fc, MC) "
            "and converts t ha⁻¹ mm⁻¹ to kg m⁻³ via factor 100."
        ),
        "interpretation": (
            "Allows benchmarking 'crop per drop' (kg grain per m³ ET) across fields and seasons. "
            "For irrigated wheat, WP typically ranges from ~0.8 to 1.8 kg/m³."
        ),
        "source_citation": "FAO WaPOR v3 Manual (GIS OpenCourseWare, 2024); FAO (2020); Zwart & Bastiaanssen (2004).",
        "source_notes": "Uses raw FAO WaPOR v3 NPP and AETI plus explicit user-confirmed crop constants (HI, AOT, fc, MC).",
        "computable_mode": "parameterized",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["wp", "crop water productivity", "water productivity", "yield", "aeti", "crop per drop", "equation", "calculate"],
        "priority": 85,
    },
    {
        "id": "eq_bf",
        "code": "BF",
        "name": "Beneficial Fraction (BF)",
        "category": "Irrigation Performance",
        "formula_display": "BF = T / AETI",
        "formula_engine": "T / AETI",
        "required_wapor_vars": ["T", "AETI"],
        "parameters": [],
        "unit": "dimensionless (0–1)",
        "description": (
            "The share of total actual evapotranspiration (AETI) that goes into productive crop transpiration (T) "
            "rather than non-beneficial soil evaporation (E) or canopy interception (I)."
        ),
        "interpretation": (
            "BF > 0.70–0.80 indicates strong canopy cover and efficient water use during peak growth. "
            "Low BF (< 0.50) signals high bare-soil evaporation losses or sparse crop establishment."
        ),
        "source_citation": "Bastiaanssen et al. (2003); FAO WaPOR Irrigation Performance Assessment (WaPOR OpenCourseWare, 2024).",
        "source_notes": "100% pure raw FAO WaPOR v3 inputs (T and AETI). Zero external assumptions.",
        "computable_mode": "formula",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["bf", "beneficial fraction", "transpiration fraction", "t/aeti", "efficiency", "equation", "calculate"],
        "priority": 91,
    },
    {
        "id": "eq_etc",
        "code": "ETc",
        "name": "Crop Evapotranspiration (ETc)",
        "category": "Water Balance & Demand",
        "formula_display": "ETc = Kc × RET",
        "formula_engine": "{Kc} * RET",
        "required_wapor_vars": ["RET"],
        "parameters": [
            {
                "symbol": "Kc",
                "name": "Crop Coefficient",
                "default": 1.15,
                "min": 0.15,
                "max": 1.4,
                "step": 0.05,
                "unit": "dimensionless",
                "required": False,
                "note": "FAO-56 single crop coefficient (e.g., wheat: ~0.30 initial, ~1.15 mid-season, ~0.25–0.40 late).",
            }
        ],
        "unit": "mm/day",
        "description": (
            "Standard FAO-56 potential crop water requirement under well-watered, disease-free conditions, "
            "computed by multiplying raw WaPOR Reference Evapotranspiration (RET) by the crop coefficient (Kc)."
        ),
        "interpretation": (
            "Provides the upper-bound atmospheric demand target for your crop at its current growth stage. "
            "Compare ETc against actual satellite AETI to diagnose irrigation adequacy."
        ),
        "source_citation": "Allen et al. (1998), Crop Evapotranspiration — FAO Irrigation and Drainage Paper No. 56 (FAO-56).",
        "source_notes": "Uses raw FAO WaPOR v3 L1-RET-D multiplied by an explicit user-confirmed FAO-56 crop coefficient Kc.",
        "computable_mode": "parameterized",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["etc", "crop evapotranspiration", "kc", "ret", "fao-56", "crop water requirement", "equation", "calculate"],
        "priority": 86,
    },
    {
        "id": "eq_ad",
        "code": "AD",
        "name": "Irrigation Adequacy (AD)",
        "category": "Irrigation Performance",
        "formula_display": "AD = AETI / ETc = AETI / (Kc × RET)",
        "formula_engine": "AETI / ({Kc} * RET)",
        "required_wapor_vars": ["AETI", "RET"],
        "parameters": [
            {
                "symbol": "Kc",
                "name": "Crop Coefficient",
                "default": 1.0,
                "min": 0.15,
                "max": 1.4,
                "step": 0.05,
                "unit": "dimensionless",
                "required": False,
                "note": "Set Kc = 1.0 for raw Relative ET (AETI/RET), or set FAO-56 stage Kc (e.g. 1.15 mid-season wheat).",
            }
        ],
        "unit": "dimensionless",
        "description": (
            "Measures how well actual crop water consumption (AETI) meets potential crop water demand "
            "(ETc = Kc × RET). Also called Relative Evapotranspiration when Kc = 1."
        ),
        "interpretation": (
            "AD ≥ 0.80 generally indicates adequate water delivery to the root zone; AD between 0.65–0.80 "
            "reflects moderate water stress; AD < 0.65 signals severe water deficit."
        ),
        "source_citation": "Bastiaanssen & Bos (1999); FAO WaPOR Irrigation Performance Assessment (WaPOR OpenCourseWare, 2024).",
        "source_notes": "Uses raw FAO WaPOR v3 AETI and L1-RET-D with an explicit user-editable crop coefficient Kc.",
        "computable_mode": "parameterized",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["ad", "adequacy", "irrigation adequacy", "aeti/etc", "relative evapotranspiration", "kc", "deficit", "equation", "calculate"],
        "priority": 89,
    },
    {
        "id": "eq_pe",
        "code": "Pe",
        "name": "Effective Precipitation (Pe)",
        "category": "Water Balance & Demand",
        "formula_display": "Pe = 0.8 × P",
        "formula_engine": "0.8 * PCP",
        "required_wapor_vars": ["PCP"],
        "parameters": [],
        "unit": "mm/day",
        "description": (
            "Estimates the fraction of total satellite rainfall (PCP) that actually infiltrates and remains "
            "available in the crop root zone, using the simplified FAO 80% effective rainfall approximation "
            "(accounting for ~20% runoff and deep percolation losses)."
        ),
        "interpretation": (
            "Used directly in irrigation scheduling, Consumed Fraction (CF), and Gross Irrigation Requirement (Ig) "
            "to separate rainfall contribution from blue irrigation water."
        ),
        "source_citation": "Brouwer & Heibloem (1986), FAO Irrigation Water Management Training Manual No. 3 (Crop Water Needs).",
        "source_notes": "100% pure raw FAO WaPOR v3 L1-PCP-D scaled by the documented FAO 0.8 effective-rainfall coefficient.",
        "computable_mode": "formula",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["pe", "effective precipitation", "effective rainfall", "0.8", "pcp", "rain", "equation", "calculate"],
        "priority": 82,
    },
    {
        "id": "eq_rws",
        "code": "RWS",
        "name": "Relative Water Supply (RWS)",
        "category": "Irrigation Performance",
        "formula_display": "RWS = (Ia + P) / AETI",
        "formula_engine": "({Ia} + PCP) / AETI",
        "required_wapor_vars": ["PCP", "AETI"],
        "parameters": [
            {
                "symbol": "Ia",
                "name": "Applied Irrigation Depth (field measurement)",
                "default": 4.0,
                "min": 0.0,
                "max": 50.0,
                "step": 0.1,
                "unit": "mm/day",
                "required": True,
                "note": "Enter your measured average applied irrigation rate in mm/day (e.g. seasonal mm / season days; not measured by satellite).",
            }
        ],
        "unit": "dimensionless",
        "description": (
            "Compares total water supplied to the field — applied irrigation (Ia) plus rainfall (P = PCP) — "
            "against actual crop water consumption (AETI)."
        ),
        "interpretation": (
            "RWS ≈ 1.0–1.2 indicates tight supply matching consumption; RWS > 1.5 suggests excess irrigation "
            "water (deep percolation/runoff risk); RWS < 1.0 indicates deficit irrigation or soil storage depletion."
        ),
        "source_citation": "Levine (1982); Molden et al. (1998), Indicators for Comparing Performance of Irrigated Agricultural Systems, IWMI Research Report 20.",
        "source_notes": "Combines raw FAO WaPOR v3 PCP & AETI with your own field-measured applied irrigation depth (Ia).",
        "computable_mode": "external_input",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["rws", "relative water supply", "applied irrigation", "ia", "pcp", "aeti", "iwmi", "equation", "calculate"],
        "priority": 81,
    },
    {
        "id": "eq_cf",
        "code": "CF",
        "name": "Consumed Fraction (CF)",
        "category": "Irrigation Performance",
        "formula_display": "CF = (AETI − Pe) / Ia",
        "formula_engine": "(AETI - 0.8 * PCP) / {Ia}",
        "required_wapor_vars": ["AETI", "PCP"],
        "parameters": [
            {
                "symbol": "Ia",
                "name": "Applied Irrigation Depth (field measurement)",
                "default": 4.0,
                "min": 0.1,
                "max": 50.0,
                "step": 0.1,
                "unit": "mm/day",
                "required": True,
                "note": "Enter your measured average applied irrigation rate in mm/day (> 0; from pump/flow meter records).",
            }
        ],
        "unit": "dimensionless",
        "description": (
            "Measures the fraction of applied irrigation water (Ia) that is actually consumed by crop "
            "evapotranspiration after subtracting effective precipitation (Pe = 0.8 × PCP)."
        ),
        "interpretation": (
            "High CF (~0.75–0.90 for pressurized pivots/drip) means most pumped irrigation water reaches "
            "crop ET; low CF (< 0.55) points to conveyance, runoff, or deep percolation losses."
        ),
        "source_citation": "Perry (2007), Efficient irrigation; Bos et al. (2005), Irrigation and Drainage Performance Assessment (CABI).",
        "source_notes": "Combines raw FAO WaPOR v3 AETI & PCP with your own field-measured applied irrigation depth (Ia).",
        "computable_mode": "external_input",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["cf", "consumed fraction", "irrigation efficiency", "ia", "pe", "aeti", "perry", "equation", "calculate"],
        "priority": 80,
    },
    {
        "id": "eq_ig",
        "code": "Ig",
        "name": "Gross Irrigation Requirement (Ig)",
        "category": "Water Balance & Demand",
        "formula_display": "Ig = (AETI − Pe) / (Ea × (1 − LR))",
        "formula_engine": "clip((AETI - 0.8 * PCP) / ({Ea} * (1 - {LR})), 0, 50)",
        "required_wapor_vars": ["AETI", "PCP"],
        "parameters": [
            {
                "symbol": "Ea",
                "name": "Application Efficiency",
                "default": 0.85,
                "min": 0.3,
                "max": 0.98,
                "step": 0.01,
                "unit": "fraction (0–1)",
                "required": False,
                "note": "Typical values: 0.80–0.85 center pivot/sprinkler, 0.90 drip, 0.55–0.65 surface furrow.",
            },
            {
                "symbol": "LR",
                "name": "Leaching Requirement",
                "default": 0.10,
                "min": 0.0,
                "max": 0.4,
                "step": 0.01,
                "unit": "fraction (0–1)",
                "required": False,
                "note": "Extra water fraction needed to flush root-zone salts (0.00 for fresh water; 0.05–0.15 for saline water).",
            },
        ],
        "unit": "mm/day",
        "description": (
            "Calculates the Gross Irrigation depth (Ig, mm/day) that must be delivered at the field inlet to "
            "satisfy net crop water deficit (AETI − Pe), accounting for system application efficiency (Ea) "
            "and salinity leaching requirement (LR)."
        ),
        "interpretation": (
            "Multiply daily Ig (mm/day) by days in the dekad/season and by 10 to convert to m³/ha of pumped "
            "water requirement. Negative values (when rainfall exceeds ET) are clipped to 0."
        ),
        "source_citation": "Allen et al. (1998) FAO-56; Brouwer et al. (1989) FAO Irrigation Water Management Manual; Rhoades (1974).",
        "source_notes": "Uses raw FAO WaPOR v3 AETI & PCP with explicit user-confirmed Ea and LR irrigation system parameters.",
        "computable_mode": "parameterized",
        "mcp_tool": "compute_custom_formula",
        "is_derived": True,
        "keywords": ["ig", "gross irrigation", "irrigation requirement", "ea", "lr", "leaching", "application efficiency", "equation", "calculate"],
        "priority": 85,
    },
    {
        "id": "eq_cv",
        "code": "CV",
        "name": "Spatial Equity / Coefficient of Variation (CV)",
        "category": "Spatial Equity & Deficit",
        "formula_display": "CV = s / x̄",
        "formula_engine": None,
        "required_wapor_vars": ["AETI"],
        "parameters": [],
        "unit": "dimensionless / %",
        "description": (
            "Measures spatial equity (uniformity of water consumption) across all 20 m pixels inside your "
            "field or irrigation scheme as the ratio of spatial standard deviation (s) to spatial mean (x̄) of AETI."
        ),
        "interpretation": (
            "FAO WaPOR benchmarks: CV < 0.10 (10%) = Good spatial equity; 0.10–0.25 (10–25%) = Fair equity; "
            "CV > 0.25 (25%) = Poor uniformity (inspect persistent weak zones, nozzles, or soil heterogeneity)."
        ),
        "source_citation": "Molden & Gates (1990); FAO WaPOR Irrigation Performance Assessment (WaPOR OpenCourseWare, 2024).",
        "source_notes": "Computed directly on raw FAO WaPOR v3 pixel rasters (L3-AETI-D) via analyze_spatial_weakpoints alongside CU and DUlq.",
        "computable_mode": "spatial",
        "mcp_tool": "analyze_spatial_weakpoints",
        "is_derived": True,
        "keywords": ["cv", "coefficient of variation", "equity", "uniformity of water consumption", "spatial equity", "s/x", "equation", "calculate"],
        "priority": 87,
    },
    {
        "id": "eq_reti",
        "code": "rETi",
        "name": "Relative Evapotranspiration / Pixel Deficit Ratio (rETi)",
        "category": "Spatial Equity & Deficit",
        "formula_display": "rETi = AETIi / AETI_P95",
        "formula_engine": None,
        "required_wapor_vars": ["AETI"],
        "parameters": [],
        "unit": "dimensionless",
        "description": (
            "Compares each individual pixel's actual evapotranspiration (AETIi) against the 95th-percentile "
            "well-performing reference pixel (AETI_P95) inside the same field or scheme, isolating within-field "
            "water deficit hotspots independent of external Kc assumptions."
        ),
        "interpretation": (
            "Pixels with rETi < 0.80 are consuming less than 80% of the best-performing parts of the same "
            "field, pinpointing localized irrigation distribution problems or dry-soil stress zones."
        ),
        "source_citation": "Bastiaanssen et al. (1996); Karimi et al. (2019); FAO WaPOR Irrigation Performance Assessment (2024).",
        "source_notes": "Runs spatial pixel diagnostics on raw FAO WaPOR v3 L3-AETI-D rasters via analyze_spatial_weakpoints (mapping pixel z-score, P95 deficit, CU, DUlq, and weak zones).",
        "computable_mode": "spatial",
        "mcp_tool": "analyze_spatial_weakpoints",
        "is_derived": True,
        "keywords": ["reti", "ret_i", "p95", "aeti_p95", "relative evapotranspiration", "pixel deficit", "hotspot", "weak zones", "equation", "calculate"],
        "priority": 86,
    },
]
