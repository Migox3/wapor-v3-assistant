# WaPOR v3 Assistant — Interactive Satellite Water & Crop Analytics Web App

> **An interactive, browser-based agricultural water productivity assistant powered directly by live raw FAO WaPOR v3 satellite rasters.**
> Features a global Leaflet map, Photoshop-style parcel selection (**Magic Wand**, Polygon, Rectangle, Circle, Lasso, Vertex Edit, GeoJSON/KML/Shapefile upload), an **open conversational chat assistant** that interprets natural-language requests or custom equations (and gently corrects typos or unsupported inputs), an **Equations Catalog (`14` persisted FAO/hydrological equations)** with clickable info modals, an **Interactive Analytics Dashboard**, and one-click **GeoJSON, Shapefile, GeoTIFF, and Excel (.xlsx)** exports.
>
> Want to plug only the **14 standalone FAO WaPOR v3 MCP tools** into Claude Desktop, Cursor, Google Antigravity, Gemini CLI, or VS Code?
> Use the lightweight, zero-UI MCP server repository: **[`Migox3/wapor-v3-mcp`](https://github.com/Migox3/wapor-v3-mcp)**.

---

## Strict Raw FAO WaPOR v3 Policy

- **Raw FAO WaPOR v3 Only**: Every calculation starts strictly from raw FAO WaPOR v3 Cloud-Optimized GeoTIFFs pulled live from FAO GISMGR 2.0 using official catalog scale factors and dynamic nodata masking. No post-processed or bias-corrected series exist anywhere in the codebase.
- **Full Provenance & `is_derived` Labeling**: Every derived indicator, custom formula, spatial uniformity index (`CU`, `DU_lq`, `CV`), and growth-stage summary displays `is_derived: true`, exact `source_variables`, and the visible mathematical `formula`, exported alongside dataset metadata in GeoJSON properties, GeoTIFF tags, and Excel `Metadata` sheets.

---

## Key Capabilities

- **World-View Start Screen & Light/Dark Theme**: Opens globally (`[0, 0]`, zoom `2`) with `Inter` UI typography, `JetBrains Mono` formula/numeric styling, and a persistent Light/Dark theme switch covering basemaps, chat, dashboard, legends, and cards.
- **Multi-Area & Photoshop-Style Parcel Selection**: Draw Polygons, Rectangles, Circles, Freehand Lassos, edit/snap vertices with Undo/Redo, upload GeoJSON/KML/Zipped Shapefile, or click any agricultural parcel with the **Magic Wand** (pixel similarity or OpenStreetMap farmland boundaries with adjustable tolerance). Run batch jobs across multiple selected fields simultaneously.
- **Open Conversational Chat + Capability-Driven Autocomplete**: Type any agro-hydrological question, equation, variable code, or natural-language request (e.g., `"divide AETI by RET"`, `"compare T/AETI and GBWP"`, `"check weak zones"`, typos handled gracefully) while autocomplete suggests capabilities dynamically discovered from the 14 MCP tools and SQLite/PostgreSQL equations catalog.
- **14 Persisted Scientific Equations & Info Modal**: Seeded via Alembic migration (`0003_add_equations_table`) across categories (*Water Fractions & Deficit*, *Water Productivity & Biomass*, *Water Balance & Stress Indices*, *Uniformity & Spatial Equity*, *Irrigation Adequacy*). Click the `(i)` icon next to any suggestion to view the formula, variable definitions, interpretation guide, limits, and cited scientific source.
- **Safe User-Defined Custom Formulas (`POST /analyze/formula`)**: AST-whitelisted formula engine (`+`, `-`, `*`, `/`, `**`, comparisons, `abs`, `sqrt`, `log`, `exp`, `min`, `max`, `clip`, `where`, max 300 chars, max 60 AST nodes, exponents `-10..10`) — **never calls `eval`, `exec`, or `compile`**. Supports both zonal timeseries and true multi-resolution per-pixel `mode="raster"` GeoTIFF rendering on the map.
- **Interactive Analytics Dashboard**: Dedicated dashboard view with KPI cards, multi-area timeseries charts, equation/growth-stage breakdowns, spatial weak-zone tables (`CU`, `DU_lq`, `CV`, pixel-contoured weak-zone polygons), and batch comparison charts.
- **One-Click Exports**: Export single jobs or multi-area batches directly to **GeoJSON**, **Shapefile (.zip)**, **GeoTIFF**, and multi-sheet **Excel (.xlsx)** (`Metadata` + per-indicator/per-area sheets).

---

## Complete PC Setup & User Guide

Follow these steps to run **WaPOR v3 Assistant** locally on Windows, macOS, or Linux.

### 1. Prerequisites

- **Git** and **Miniforge / Anaconda / Miniconda** (recommended on Windows & Linux because geospatial libraries `gdal`, `rasterio`, `pyogrio`, `shapely`, `pyproj` install cleanly from `conda-forge`).
- Internet access during analysis so the backend can fetch live FAO WaPOR v3 GeoTIFFs from GISMGR 2.0 (offline cache & tests run without network access).

### 2. Clone & Create the Environment

```bash
git clone https://github.com/Migox3/wapor-v3-assistant.git
cd wapor-v3-assistant
conda env create -f environment.yml
conda activate wapor2
```

*(Alternatively with an existing Python >= 3.11 + GDAL setup: `pip install -r requirements.txt`.)*

### 3. Initialize the Database (SQLite by default, PostgreSQL-ready)

Apply all Alembic migrations (creates `study_areas`, `analysis_jobs`, `chat_messages`, and `equations` tables seeded with all 14 FAO/hydrological equations):

```bash
alembic upgrade head
```

*(To use PostgreSQL instead of the default `sqlite:///./wapor_app.db`, export `WAPOR_DATABASE_URL="postgresql+psycopg2://user:pass@host:5432/wapor"` before running `alembic upgrade head`.)*

### 4. Start the Assistant Backend & Web App

```bash
python api.py --host 127.0.0.1 --port 8000
```

Open your browser at:

- **[http://127.0.0.1:8000](http://127.0.0.1:8000)**

*(Optional flags/env vars: set `WAPOR_CORS_ORIGINS` for custom frontend origins; set `WAPOR_API_TOKEN` when binding a non-loopback interface to require Bearer auth via `hmac.compare_digest`.)*

### 5. Step-by-Step Workflow in the App

1. **Select One or More Fields**: Use the top map toolbar (**Polygon**, **Rect**, **Circle**, **Lasso**, **Edit**, **Magic Wand**) or click **Import** to upload GeoJSON, KML, or zipped Shapefiles. Toggle or rename multiple fields in the left *Areas* panel.
2. **Choose Date Range & Resolution**: Set **START** / **END** dates and target WaPOR resolution (**L3 20 m**, **L2 100 m**, or **L1 ~300 m**).
3. **Ask in Open Chat or Pick a Suggestion**: Type into **Ask WaPOR** — click any capability or seeded equation suggestion (press `(i)` to inspect formula & citation), type natural questions (`"show water productivity and weak zones"`), or enter a custom equation (`"AETI / RET"`).
4. **Inspect Map Layers & the Interactive Analytics Dashboard**: Toggle raw/derived raster overlays, pixel-contoured weak-zone polygons, and open **Dashboard** to explore charts, growth stages, uniformity metrics (`CU`, `DU_lq`, `CV`), and per-area tables.
5. **Download Exports**: Click **GeoJSON**, **Shapefile**, **GeoTIFF**, or **Excel (.xlsx)** right on any chat result card or batch summary.

### Note on the `0.2222` NPP-to-Biomass Factor

In `BIOMASS_WP` (`(0.2222 * NPP) / AETI`) and `NET_BIOMASS_WP` (`(0.2222 * NPP) / T`), WaPOR derives above-ground dry matter biomass productivity (`kgDM/m³`) from Net Primary Production (`NPP`, `gC/m²/day`) using FAO WaPOR's standard carbon-to-dry-matter conversion (`0.45` carbon fraction, `1 gC/m² = 22.22 kgDM/ha`, combined with `1 mm = 10 m³/ha`). Derived outputs always carry `is_derived: true`, `source_variables`, and the explicit `0.2222` formula.

### Troubleshooting Common PC Issues

- **GDAL / `rasterio` DLL errors on Windows**: Always activate `conda activate wapor2` created from `environment.yml` rather than mixing system Python `pip` wheels.
- **Database schema out of date after pulling updates**: Re-run `alembic upgrade head` in the repository root before launching `python api.py`.
- **Region outside L3 20 m coverage**: FAO WaPOR Level-3 covers 37 specific irrigation/monitoring basins. Use **Recommend setup** in chat or switch **RESOLUTION** to **L2 (100 m)** (60°S–60°N) or **L1 (~300 m)** (global).
- **Port 8000 already in use**: Start with `python api.py --host 127.0.0.1 --port 8010` and open `http://127.0.0.1:8010`.

---

## Docker Quickstart

```bash
docker build -t wapor-v3-assistant .
docker run --rm -p 8000:8000 wapor-v3-assistant
```

Then open [http://127.0.0.1:8000](http://127.0.0.1:8000). The container runs as non-root user `wapor` and runs `alembic upgrade head` before starting FastAPI.

---

## Running Automated Tests

```bash
pytest tests/ -m "not live" -v
```

---

## Verification Scope & Attribution

- **Live Numerical Verification**: Cross-checked numerically against live FAO WaPOR v3 outputs on **3 of the 57 catalog variables** (`L3-AETI-D`, `L3-T-D`, `L3-NPP-D` across 3 study polygons, `342/342` rows). The remaining **54 variable codes** are catalog-verified against live FAO GISMGR 2.0 metadata.
- **FAO Data Attribution**: FAO WaPOR v3 portal (`https://data.apps.fao.org/wapor/`) — **CC BY-NC-SA 3.0 IGO**.
- **License**: [MIT License](LICENSE).
