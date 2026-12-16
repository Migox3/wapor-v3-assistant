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
- **Per-Pixel, Per-Period & Whole-Selected-Period Statistics Engine**: Compute **maximum, mean / average (unified single option), minimum, simple raw sum, and unit-correct cumulative totals** (`rate × dekad days`, e.g. `mm`) **per pixel over time** (map layer), **per period across the field** (table + chart), **per pixel per period** (monthly/dekadal multiband map switcher), or for the **Whole selected period** (one aggregate per pixel across the full selected date range, e.g. November–March without splitting by month or dekad), strictly masked to your study area with NoData excluded and counted.
- **Pixel-to-Pixel Mode, Compare Pixels & Deterministic Pixel Inspector**: Click **Pixel-to-Pixel Mode** to jump directly into the selected field's scoped **Pixel Data** tab (focusing the existing tab without opening a duplicate). Every valid pixel already has a deterministic 1-based `#ID` invariant across dates, layer reloads, and restarts, with scale factor and NoData read from each layer's own raster metadata. Run **Compare Pixels** to rank all valid pixels on one chosen metric (e.g. Mean / Average over the Whole selected period) with **All Pixels Average**, highest/lowest map highlights, explicit shared-rank tie handling, pointer hover + cell outline, and a minimum-valid-timesteps threshold that marks incomplete pixels as `insufficient data` instead of misranking them. Clicking any pixel renders a visual-only **raised 3D highlight** over its exact cell and opens the **Selected Pixel vs Field Statistics** card (pixel value vs field mean/high/low on the exact same scope, absolute & percent difference with `N/A` when field mean is zero, and rank percentile).
- **Natural-Language Pixel Queries & Range Highlighting (English)**: Ask free-form questions in chat such as `"Which pixel has the highest average actual evapotranspiration?"`, `"Which pixel has the lowest value?"`, or `"Highlight the pixels whose value is between 0.3 and 0.6"` (inclusive endpoints, NoData excluded, distinct amber map highlight, match count & resolved units). Explicit metric/layer/period mentions override UI selectors for that query only without changing the UI; ambiguous pixel queries ask one short clarifying question instead of guessing.
- **Bundled FAO Crop Reference, Offline GIEWS Calendar, Derived Phenology & User Confirmation**: Ships static versioned [`data/crop_reference.json`](data/crop_reference.json) (Winter wheat & Grain maize stage lengths and `Kc` coefficients citing FAO-56 Tables 11–12 & Training Manual 3 Tables 6–7, with region/planting qualifiers and zero calibration parameters or unverified NPP/AETI ranges) and offline [`data/crop_calendar_giews.json`](data/crop_calendar_giews.json) (FAO GIEWS Crop Calendar). Derives `L*-NPP-D` green-up/peak/senescence, observed season length, and exact overlap-day seasonal AETI accumulation in `mm` (`valid_mean_rate × actual_overlap_days`, NoData excluded, partial seasons labeled plainly without a full-season total). Proposes confirmation-gated crop candidates only when coverage and regional/calendar support are adequate (never auto-labels), persists user confirmations per field (`0004_add_field_crops_table`), and keeps the optional `Kc × RET` consistency check off by default and strictly separate from classification.
- **Strict Evidence-Type Separation**: Every number and statement across chat, pixel cards, and crop panels carries an explicit badge: **`FAO reference`** (cited book value with qualifier), **`WaPOR observation`** (raw satellite raster data), or **`Derived signal`** (`is_derived: true`).
- **Field-Scoped View ("Open field view")**: Launch a dedicated separate browser tab (`/field-view`) focused exclusively on one selected study area—its map, layers, stats, Pixel Data & inspector, chart-all-pixels, and field chat.
- **Open Conversational Chat + Context-Aware Autocomplete**: Type any agro-hydrological question, equation, variable code, stats query, or pixel `#` request while autocomplete suggests capabilities dynamically discovered from the 14 MCP tools, loaded layers, and SQLite/PostgreSQL equations catalog.
- **14 Persisted Scientific Equations & Info Modal**: Seeded via Alembic migration (`0003_add_equations_table`) across categories (*Water Fractions & Deficit*, *Water Productivity & Biomass*, *Water Balance & Stress Indices*, *Uniformity & Spatial Equity*, *Irrigation Adequacy*). Click the `(i)` icon next to any suggestion to view the formula, variable definitions, interpretation guide, limits, and cited scientific source.
- **Safe User-Defined Custom Formulas (`POST /analyze/formula`)**: AST-whitelisted formula engine (`+`, `-`, `*`, `/`, `**`, comparisons, `abs`, `sqrt`, `log`, `exp`, `min`, `max`, `clip`, `where`, max 300 chars, max 60 AST nodes, exponents `-10..10`) — **never calls `eval`, `exec`, or `compile`**. Supports both zonal timeseries and true multi-resolution per-pixel `mode="raster"` GeoTIFF rendering on the map.
- **Interactive Analytics Dashboard**: Dedicated dashboard view with KPI cards, multi-area timeseries charts, equation/growth-stage breakdowns, spatial weak-zone tables (`CU`, `DU_lq`, `CV`, pixel-contoured weak-zone polygons), and batch comparison charts.
- **One-Click Exports**: Export single jobs or multi-area batches directly to **GeoJSON**, **Shapefile (.zip)**, **GeoTIFF**, and multi-sheet **Excel (.xlsx)** (`Metadata` + per-indicator/per-area sheets).

---

## Complete PC Setup & User Guide

### Easiest 1-Click Installation (Recommended — No Conda or Python Setup Needed)

#### Windows (Double-Click)
1. Download ZIP (green **Code → Download ZIP**) or `git clone https://github.com/Migox3/wapor-v3-assistant.git` and extract anywhere (even inside Arabic/Unicode folder paths).
2. Double-click **`start_windows.bat`** (or run `powershell -ExecutionPolicy Bypass -File install_and_run.ps1`).
3. It automatically installs a self-contained Python 3.11 + GDAL (`libgdal-netcdf`) runtime into a pure-ASCII folder via standalone `micromamba` (no admin rights required), runs `alembic upgrade head`, starts the server, and opens **`http://127.0.0.1:8000`** in your browser. Subsequent launches start in seconds!

#### macOS / Linux (One Command)
```bash
git clone https://github.com/Migox3/wapor-v3-assistant.git
cd wapor-v3-assistant
chmod +x install_and_run.sh
./install_and_run.sh
```

---

### Manual Conda Installation (Advanced / Developers)

#### 1. Prerequisites

- **Git** and **Miniforge / Anaconda / Miniconda** (recommended on Windows & Linux because geospatial libraries `gdal`, `libgdal-netcdf`, `rasterio`, `pyogrio`, `shapely`, `pyproj` install cleanly from `conda-forge`).
- Internet access during analysis so the backend can fetch live FAO WaPOR v3 GeoTIFFs from GISMGR 2.0 (offline cache & tests run without network access).

#### 2. Clone & Create the Environment

```bash
git clone https://github.com/Migox3/wapor-v3-assistant.git
cd wapor-v3-assistant
conda env create -f environment.yml
conda activate wapor2
```

*(Alternatively with an existing Python >= 3.11 + GDAL setup: `pip install -r requirements.txt`.)*

### 3. Initialize the Database (SQLite by default, PostgreSQL-ready)

Apply all Alembic migrations (creates `study_areas`, `analysis_jobs`, `chat_messages`, `equations` seeded with all 14 FAO/hydrological equations, and `field_crop_confirmations` tables):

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

- **Remote COG TLS / CA bundle errors on Windows (Arabic or non-ASCII folder names)**: `wapor_client.py` automatically detects non-ASCII or stale CA bundle paths (`GDAL_CURL_CA_BUNDLE` / `CURL_CA_BUNDLE` / `SSL_CERT_FILE`), stages a verified pure-ASCII PEM copy (`C:\ProgramData\wapor_v3\ssl\cacert.pem` or `C:\Users\Public`), and keeps TLS verification strictly ON. Using **`start_windows.bat`** also installs the runtime into a pure-ASCII directory automatically.
- **GDAL / `rasterio` DLL errors on Windows**: Use **`start_windows.bat`** or activate `conda activate wapor2` created from `environment.yml` rather than mixing system Python `pip` wheels.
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
