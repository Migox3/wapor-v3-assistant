/* WaPOR v3 Field-Scoped Workspace Client (/field-view)
 * Strictly scoped to a single selected study area: focused map, layers, stats, pixel inspector,
 * chart-all-pixels, and field-scoped chat.
 */

(function () {
  "use strict";

  const PxMod = window.WaPORPixelInspector;
  const params = new URLSearchParams(window.location.search);
  const storageKey = params.get("key");
  const areaIdParam = params.get("area_id");
  const fieldKeyParam = params.get("field_key");
  const initialTabParam = params.get("tab");

  const fvState = {
    fieldKey: fieldKeyParam || null,
    area: null, // { uid, name, geometry, area_ha, area_km2, dbId }
    loadedVariables: [],
    layers: [],
    statsChart: null,
    pixelChart: null,
    allPixelsChart: null,
    allPxPage: 1,
    allPxTotalPages: 1,
    selectedPixelIds: [],
    lastInspectData: null,
    pixelListKey: null,
    compareData: null,
    compareLookup: new Map(), // pixel_id -> ranked or excluded entry
    comparePage: 1,
    comparePageSize: 50,
    compareFilterText: "",
    hoverCells: [], // [{ pixel_id, cell_bounds_wgs84, lat, lon }]
    fieldBounds: null,
    lastHoveredPixelId: null,
    confirmedCrop: null,
    lastCropResult: null,
  };
  window.__WAPOR_FIELD_STATE__ = fvState;

  function el(id) {
    return document.getElementById(id);
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Initialize Leaflet map
  const map = L.map("fvMap", { zoomControl: true, minZoom: 2 }).setView([0, 0], 2);
  window.__WAPOR_FIELD_MAP__ = map;
  const basemaps = {
    satellite: L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", { maxZoom: 19 }),
    light: L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19 }),
    dark: L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}", { maxZoom: 16 }),
  };
  let activeBasemap = basemaps[document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "satellite"].addTo(map);
  el("fvBasemap").value = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "satellite";
  el("fvBasemap").addEventListener("change", () => {
    const next = basemaps[el("fvBasemap").value];
    if (next && next !== activeBasemap) {
      map.removeLayer(activeBasemap);
      activeBasemap = next.addTo(map);
    }
  });

  const fieldBoundaryGroup = L.layerGroup().addTo(map);
  const overlayGroup = L.layerGroup().addTo(map);
  const compareExtremesGroup = L.layerGroup().addTo(map);
  const nlHighlightGroup = L.layerGroup().addTo(map);
  const hoverCellGroup = L.layerGroup().addTo(map);
  const pixelMarkerGroup = L.layerGroup().addTo(map);

  // Theme toggle
  function syncThemeLabel() {
    const dark = document.documentElement.getAttribute("data-theme") === "dark";
    el("fvThemeBtn").textContent = dark ? "Light" : "Dark";
  }
  syncThemeLabel();
  el("fvThemeBtn").addEventListener("click", () => {
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try { localStorage.setItem("wapor_theme", next); } catch (_e) {}
    syncThemeLabel();
  });

  // Tab switching
  const tabDefs = [
    ["fvTabStats", "fvPaneStats"],
    ["fvTabPixels", "fvPanePixels"],
    ["fvTabAllPixels", "fvPaneAllPixels"],
    ["fvTabCrop", "fvPaneCrop"],
    ["fvTabChat", "fvPaneChat"],
  ];
  const tabNameAliasMap = {
    stats: "fvTabStats",
    stats_engine: "fvTabStats",
    pixel_data: "fvTabPixels",
    pixels: "fvTabPixels",
    pixel_inspector: "fvTabPixels",
    all_pixels: "fvTabAllPixels",
    chart_all_pixels: "fvTabAllPixels",
    crop: "fvTabCrop",
    crop_season: "fvTabCrop",
    phenology: "fvTabCrop",
    chat: "fvTabChat",
    field_chat: "fvTabChat",
  };

  function activateTab(tabId) {
    tabDefs.forEach(([tid, pid]) => {
      const on = tid === tabId;
      el(tid).classList.toggle("active", on);
      el(tid).setAttribute("aria-selected", on ? "true" : "false");
      el(pid).classList.toggle("hidden", !on);
    });
    if (tabId === "fvTabPixels" && fvState.area) {
      const curKey = `${el("fvVarSelect").value}|${el("fvStartDate").value}|${el("fvEndDate").value}`;
      if (fvState.pixelListKey !== curKey) {
        loadPixelList();
      }
    }
  }

  function activateTabByName(name) {
    if (!name) return;
    const key = String(name).trim().toLowerCase().replace(/[\s-]+/g, "_");
    const targetId = tabNameAliasMap[key];
    if (targetId) activateTab(targetId);
  }

  tabDefs.forEach(([tid]) => el(tid).addEventListener("click", () => activateTab(tid)));

  // Non-duplicate tab focus & switch handler (called by Pixel-to-Pixel Mode / Open field view)
  function handleExternalFocusMsg(msg) {
    if (!msg || msg.type !== "wapor_field_view_focus") return;
    if (fvState.fieldKey && msg.fieldKey && msg.fieldKey !== fvState.fieldKey) return;
    if (msg.snapshot && Array.isArray(msg.snapshot.loadedVariables)) {
      msg.snapshot.loadedVariables.forEach((v) => {
        if (v && !fvState.loadedVariables.includes(v)) fvState.loadedVariables.push(v);
      });
    }
    if (msg.tab) {
      activateTabByName(msg.tab);
    }
    try {
      window.focus();
    } catch (_e) {}
  }

  window.addEventListener("message", (evt) => {
    if (evt.origin !== window.location.origin) return;
    handleExternalFocusMsg(evt.data);
  });

  if (typeof BroadcastChannel !== "undefined") {
    const syncCh = new BroadcastChannel("wapor_field_view_sync");
    syncCh.addEventListener("message", (evt) => handleExternalFocusMsg(evt.data));
  }

  function updateLegend(overlay) {
    const leg = el("fvLegend");
    if (!overlay) {
      leg.classList.add("hidden");
      return;
    }
    el("fvLegendTitle").textContent = overlay.layer_name || "Layer";
    el("fvLegendBadge").textContent = overlay.is_derived ? "DERIVED" : "RAW";
    el("fvLegendBadge").className = `badge ${overlay.is_derived ? "badge-derived" : "badge-raw"}`;
    if (Array.isArray(overlay.color_stops) && overlay.color_stops.length >= 2) {
      el("fvLegendRamp").style.background = `linear-gradient(90deg, ${overlay.color_stops.join(", ")})`;
    }
    el("fvLegendMin").textContent = String(overlay.min_value ?? "");
    el("fvLegendMid").textContent = String(overlay.mid_value ?? "");
    el("fvLegendMax").textContent = String(overlay.max_value ?? "");
    el("fvLegendUnit").textContent = overlay.unit ? `Unit: ${overlay.unit}` : "";
    el("fvLegendFormula").textContent = overlay.formula || "";
    leg.classList.remove("hidden");
  }

  function addRasterOverlay(overlay, label) {
    if (!overlay || !overlay.image_url || !overlay.bounds) return;
    overlayGroup.clearLayers();
    const imgLyr = L.imageOverlay(overlay.image_url, overlay.bounds, { opacity: 0.85, interactive: false }).addTo(overlayGroup);
    fvState.layers.unshift({ name: label || overlay.layer_name, layer: imgLyr, overlay, visible: true });
    renderFieldLayers();
    updateLegend(overlay);
  }

  function renderFieldLayers() {
    const wrap = el("fvLayersList");
    if (!fvState.layers.length) {
      wrap.textContent = "No computed raster layers yet.";
      return;
    }
    wrap.innerHTML = "";
    fvState.layers.slice(0, 8).forEach((item) => {
      const chip = document.createElement("label");
      chip.className = "fv-layer-chip";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = item.visible;
      cb.addEventListener("change", () => {
        item.visible = cb.checked;
        if (cb.checked) {
          item.layer.addTo(overlayGroup);
          updateLegend(item.overlay);
        } else {
          overlayGroup.removeLayer(item.layer);
        }
      });
      const txt = document.createElement("span");
      txt.textContent = item.name;
      chip.append(cb, txt);
      wrap.appendChild(chip);
    });
  }

  function waitJobSse(jobId, onStep) {
    return new Promise((resolve) => {
      const es = new EventSource(`/jobs/${jobId}/events`);
      es.onmessage = (evt) => {
        try {
          const msg = JSON.parse(evt.data);
          if (msg.type === "step" && onStep) onStep(msg.message);
          else if (msg.type === "done") {
            es.close();
            resolve(msg);
          }
        } catch (_e) {}
      };
      es.onerror = () => {
        es.close();
        resolve({ status: "closed" });
      };
    });
  }

  // Sync Grouping select when Whole selected period is chosen in Stats Engine
  function syncStatsModeControls() {
    const mode = el("fvStatMode").value;
    const isWhole = mode === "whole_selected_period";
    el("fvPeriodGroup").disabled = isWhole;
    const hint = el("fvStatsModeHint");
    if (hint) hint.classList.toggle("hidden", !isWhole);
  }
  el("fvStatMode").addEventListener("change", syncStatsModeControls);
  syncStatsModeControls();

  // Stats Runner (shared between Stats Engine tab and Pixel Data tab)
  async function executeStatsJob(opts) {
    if (!fvState.area) return null;
    const variable = el("fvVarSelect").value;
    const start = el("fvStartDate").value;
    const end = el("fvEndDate").value;
    const stat = opts.stat;
    const mode = opts.mode;
    const period_group = mode === "whole_selected_period" ? "whole_period" : (opts.period_group || "dekad");
    const statusEl = opts.statusEl;

    if (statusEl) statusEl.textContent = `Queuing ${stat} (${mode}) for ${variable}...`;
    const r = await fetch("/analyze/stats", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        region: fvState.area.geometry,
        area_id: fvState.area.dbId || null,
        variable,
        start,
        end,
        stat,
        mode,
        period_group,
      }),
    });
    const launch = await r.json();
    if (!r.ok) throw new Error(launch.detail || "Stats job failed to launch.");
    await waitJobSse(launch.job_id, (m) => { if (statusEl) statusEl.textContent = m; });
    const [stR, resR] = await Promise.all([
      fetch(`/jobs/${launch.job_id}`),
      fetch(`/jobs/${launch.job_id}/result?format=json`),
    ]);
    const stData = await stR.json();
    if (stData.status === "failed") throw new Error(stData.error || "Stats failed.");
    const res = await resR.json();
    if (!fvState.loadedVariables.includes(variable)) fvState.loadedVariables.push(variable);
    if (statusEl) {
      statusEl.textContent = `Completed (${res.summary.valid_pixel_count} valid px, ${res.summary.nodata_pixel_count} NoData excluded, ${res.summary.timesteps_count ?? res.summary.dekad_count} time step(s)).`;
    }

    if (res.mode !== "per_period") {
      const mlR = await fetch(`/jobs/${launch.job_id}/map-layer`);
      if (mlR.ok) {
        const ml = await mlR.json();
        if (ml.raster_overlay) addRasterOverlay(ml.raster_overlay, ml.raster_overlay.layer_name || `${variable} ${stat} (${mode})`);
      }
    }
    return { jobId: launch.job_id, res };
  }

  async function runFieldStats() {
    if (!fvState.area) return;
    try {
      const out = await executeStatsJob({
        stat: el("fvStatType").value,
        mode: el("fvStatMode").value,
        period_group: el("fvPeriodGroup").value,
        statusEl: el("fvStatsStatus"),
      });
      if (out) renderStatsResult(out.jobId, out.res);
    } catch (err) {
      el("fvStatsStatus").textContent = `Error: ${err.message}`;
    }
  }

  async function runPixelDataStats() {
    if (!fvState.area) return;
    const mode = el("fvPxStatMode").value;
    const stat = el("fvPxStatType").value;
    const pg = mode === "per_pixel_per_period" ? "month" : mode === "whole_selected_period" ? "whole_period" : "dekad";
    try {
      const out = await executeStatsJob({
        stat,
        mode,
        period_group: pg,
        statusEl: el("fvPxStatsStatus"),
      });
      if (!out) return;
      const { jobId, res } = out;
      const s = res.summary || {};
      const rng = `${s.date_range_start || (res.actual_period && res.actual_period.start) || ""} → ${s.date_range_end || (res.actual_period && res.actual_period.end) || ""}`;
      const scopeBanner =
        res.mode === "whole_selected_period"
          ? `<div class="fv-sampling-banner" style="margin:6px 0"><strong>Whole selected period (not split by month or dekad)</strong> · <strong>${esc(res.stat_label || res.stat)}</strong> over <strong>${esc(s.valid_pixel_count)} valid pixels</strong> (${esc(s.nodata_pixel_count)} NoData excluded) and <strong>${esc(s.timesteps_count ?? s.dekad_count)} time step(s)</strong> (${esc(rng)}).</div>`
          : "";
      el("fvPxStatsSummary").innerHTML = `
        ${scopeBanner}
        <div class="px-kpi-grid">
          <div class="kpi-card"><div class="kpi-label">Valid Pixels</div><div class="kpi-value">${esc(s.valid_pixel_count)}</div><div class="kpi-unit">${esc(s.nodata_pixel_count)} NoData excl.</div></div>
          <div class="kpi-card"><div class="kpi-label">Time Steps</div><div class="kpi-value">${esc(s.timesteps_count ?? s.dekad_count)}</div><div class="kpi-unit">${esc(s.total_days ?? 0)} days</div></div>
          <div class="kpi-card"><div class="kpi-label">Spatial Mean</div><div class="kpi-value">${esc(s.spatial_mean ?? "—")}</div><div class="kpi-unit">${esc(res.unit)}</div></div>
          <div class="kpi-card"><div class="kpi-label">Range (Min–Max)</div><div class="kpi-value">${esc(s.spatial_min ?? "—")}–${esc(s.spatial_max ?? "—")}</div><div class="kpi-unit">${esc(res.unit)}</div></div>
        </div>
        <p class="fv-conv-text" style="margin-top:6px">${esc(res.conversational_summary || "")}</p>
        <div class="provenance-box" style="margin-top:6px"><strong>Source:</strong> ${esc((res.source_variables || []).join(", "))} · <strong>is_derived:</strong> true · <strong>Formula:</strong> ${esc(res.formula || "")}</div>
        <div class="export-bar" style="margin-top:6px">
          <a class="export-btn" href="/jobs/${jobId}/result?format=geojson" download>GeoJSON</a>
          ${res.mode !== "per_period" ? `<a class="export-btn" href="/jobs/${jobId}/result?format=geotiff" download>GeoTIFF</a>` : ""}
          <a class="export-btn" href="/jobs/${jobId}/result?format=xlsx" download>Excel (.xlsx)</a>
        </div>
      `;
      // Also mirror into Stats Engine tab for easy switching
      renderStatsResult(jobId, res);
    } catch (err) {
      el("fvPxStatsStatus").textContent = `Error: ${err.message}`;
    }
  }

  function renderStatsResult(jobId, res) {
    const s = res.summary || {};
    const bucketsHtml =
      Array.isArray(res.period_buckets) && res.period_buckets.length
        ? `<div class="fv-inline-bar" style="margin:8px 0">
            <span class="mono">Map Period Band:</span>
            <select id="fvBucketSel" class="basemap-select">
              ${res.period_buckets.map((b) => `<option value="${b.band_index}">${esc(b.label)} (mean ${esc(b.spatial_mean)} ${esc(res.unit)})</option>`).join("")}
            </select>
          </div>`
        : "";

    const series = Array.isArray(res.period_series) ? res.period_series : [];
    const wholeBannerHtml =
      res.mode === "whole_selected_period"
        ? `<div class="fv-sampling-banner" style="margin:6px 0"><strong>Whole selected period (not split by month or dekad)</strong> · <strong>${esc(res.stat_label || res.stat)}</strong> across <strong>${esc(s.valid_pixel_count)} valid pixels</strong> (${esc(s.nodata_pixel_count)} NoData excluded) and <strong>${esc(s.timesteps_count ?? s.dekad_count)} time step(s)</strong> (${esc(s.date_range_start || "")} → ${esc(s.date_range_end || "")}).</div>`
        : "";
    const rowsHtml = series
      .map(
        (r) => `<tr>
          <td class="mono">${esc(r.period_label || r.start_date)}</td>
          <td class="mono">${esc(r.valid_pixel_count)}</td>
          <td class="mono">${esc(r.nodata_pixel_count)}</td>
          <td class="mono">${r.min ?? "—"}</td>
          <td class="mono">${r.mean ?? "—"}</td>
          <td class="mono">${r.max ?? "—"}</td>
          <td class="mono">${r.cumulative_total ?? "—"}</td>
        </tr>`
      )
      .join("");
    const periodVisualHtml =
      series.length > 0
        ? `<div class="fv-chart-card"><canvas id="fvStatsCanvas"></canvas></div>
           <div class="px-table-wrap">
             <table class="px-table">
               <thead><tr><th>Period</th><th>Valid Px</th><th>NoData</th><th>Min</th><th>Mean</th><th>Max</th><th>Cum. (${esc(res.cumulative_unit)})</th></tr></thead>
               <tbody>${rowsHtml}</tbody>
             </table>
           </div>`
        : "";

    el("fvStatsResults").innerHTML = `
      <div class="fv-card">
        <div class="result-head">
          <div class="result-title">${esc(res.variable)} — ${esc(res.stat_label || res.stat)} (${esc(res.mode)})</div>
          <span class="badge badge-derived">DERIVED</span>
        </div>
        ${wholeBannerHtml}
        <p class="fv-conv-text">${esc(res.conversational_summary || "")}</p>
        <div class="px-kpi-grid">
          <div class="kpi-card"><div class="kpi-label">Valid Pixels</div><div class="kpi-value">${esc(s.valid_pixel_count)}</div><div class="kpi-unit">${esc(s.nodata_pixel_count)} NoData excl.</div></div>
          <div class="kpi-card"><div class="kpi-label">Spatial Min</div><div class="kpi-value">${esc(s.spatial_min ?? "—")}</div><div class="kpi-unit">${esc(res.unit)}</div></div>
          <div class="kpi-card"><div class="kpi-label">Spatial Mean</div><div class="kpi-value">${esc(s.spatial_mean ?? "—")}</div><div class="kpi-unit">${esc(res.unit)}</div></div>
          <div class="kpi-card"><div class="kpi-label">Spatial Max</div><div class="kpi-value">${esc(s.spatial_max ?? "—")}</div><div class="kpi-unit">${esc(res.unit)}</div></div>
        </div>
        ${bucketsHtml}
        ${periodVisualHtml}
        <div class="provenance-box"><strong>Source:</strong> ${esc((res.source_variables || []).join(", "))} · <strong>is_derived:</strong> true · <strong>Formula:</strong> ${esc(res.formula || "")}</div>
        <div class="export-bar">
          <a class="export-btn" href="/jobs/${jobId}/result?format=geojson" download>GeoJSON</a>
          <a class="export-btn" href="/jobs/${jobId}/result?format=shapefile" download>Shapefile</a>
          ${res.mode !== "per_period" ? `<a class="export-btn" href="/jobs/${jobId}/result?format=geotiff" download>GeoTIFF</a>` : ""}
          <a class="export-btn" href="/jobs/${jobId}/result?format=xlsx" download>Excel (.xlsx)</a>
        </div>
      </div>
    `;

    const bSel = el("fvBucketSel");
    if (bSel) {
      bSel.addEventListener("change", async () => {
        const mlR = await fetch(`/jobs/${jobId}/map-layer?band_index=${encodeURIComponent(bSel.value)}`);
        if (mlR.ok) {
          const ml = await mlR.json();
          if (ml.raster_overlay) addRasterOverlay(ml.raster_overlay, ml.raster_overlay.layer_name);
        }
      });
    }

    if (series.length > 0 && typeof Chart !== "undefined") {
      if (fvState.statsChart) fvState.statsChart.destroy();
      const dark = document.documentElement.getAttribute("data-theme") === "dark";
      const txt = dark ? "#E2E8F0" : "#334155";
      fvState.statsChart = new Chart(el("fvStatsCanvas").getContext("2d"), {
        type: "line",
        data: {
          labels: series.map((r) => r.start_date || r.bucket_key),
          datasets: [
            { label: `Mean (${res.raw_unit})`, data: series.map((r) => r.mean), borderColor: "#0F766E", borderWidth: 2.2, tension: 0.2 },
            { label: `Max (${res.raw_unit})`, data: series.map((r) => r.max), borderColor: "#EA580C", borderWidth: 1.4, borderDash: [4, 3], tension: 0.2 },
            { label: `Min (${res.raw_unit})`, data: series.map((r) => r.min), borderColor: "#2563EB", borderWidth: 1.4, borderDash: [4, 3], tension: 0.2 },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: { legend: { labels: { color: txt } } },
          scales: { x: { ticks: { color: txt } }, y: { ticks: { color: txt } } },
        },
      });
    }
  }

  function renderCompareExtremesOnMap(data) {
    compareExtremesGroup.clearLayers();
    if (!data) return;

    const addHighlight = (px, color, tag) => {
      if (Array.isArray(px.cell_bounds_wgs84) && px.cell_bounds_wgs84.length === 2) {
        L.rectangle(px.cell_bounds_wgs84, {
          color,
          weight: 2.5,
          fillColor: color,
          fillOpacity: 0.34,
          interactive: false,
        }).addTo(compareExtremesGroup);
      }
      if (px.lat != null && px.lon != null) {
        const icon = L.divIcon({
          className: "pixel-id-map-marker",
          html: `<span class="pixel-id-pill compare-extreme-pill" style="border-color:${esc(color)};color:${esc(color)}">#${esc(px.pixel_id)} ${esc(tag)}</span>`,
          iconSize: [68, 22],
          iconAnchor: [34, 11],
        });
        L.marker([px.lat, px.lon], { icon, interactive: false }).addTo(compareExtremesGroup);
      }
    };

    (data.highest_pixels || []).forEach((px) => addHighlight(px, "#059669", "High"));
    (data.lowest_pixels || []).forEach((px) => {
      // Avoid double-labeling if field has only 1 unique value (all pixels both highest and lowest)
      if (!px.is_highest) addHighlight(px, "#DC2626", "Low");
    });
  }

  function updateCompareClickedCallout(pixelId) {
    const box = el("fvCompareClickedCallout");
    if (!box || !fvState.compareData) {
      if (box) box.classList.add("hidden");
      return;
    }
    const entry = fvState.compareLookup.get(Number(pixelId));
    const cmp = fvState.compareData;
    if (!entry) {
      box.classList.add("hidden");
      return;
    }
    if (entry.status === "ranked") {
      const tieNote = entry.is_tied ? ` · Tied (${entry.tie_group_size} pixels share Rank #${entry.rank})` : "";
      const roleNote = entry.is_highest && entry.is_lowest ? " · Highest & Lowest" : entry.is_highest ? " · Highest" : entry.is_lowest ? " · Lowest" : "";
      const diffTxt =
        entry.delta_from_average != null
          ? ` · vs All-Pixels Avg (${cmp.all_pixels_average} ${entry.unit}): ${entry.delta_from_average >= 0 ? "+" : ""}${entry.delta_from_average} ${entry.unit}`
          : "";
      box.innerHTML = `<strong>${esc(entry.label)}</strong> — Rank <strong>#${esc(entry.rank)}</strong> of ${esc(cmp.counts.compared_pixel_count)}: <strong>${esc(entry.value)} ${esc(entry.unit)}</strong> (${esc(cmp.metric_label)}${esc(roleNote)}${esc(tieNote)}${esc(diffTxt)} · ${esc(entry.valid_timesteps)}/${esc(entry.total_timesteps)} valid steps)`;
    } else {
      box.innerHTML = `<strong>${esc(entry.label)}</strong> — <span class="nodata-tag">${esc(entry.status_label || "excluded")}</span> · ${esc(entry.reason)} (left out of ranking)`;
    }
    box.classList.remove("hidden");
  }

  function renderCompareRankedTable() {
    const cmp = fvState.compareData;
    if (!cmp) return;
    const allRanked = cmp.ranked_pixels || [];
    const q = (fvState.compareFilterText || "").trim().replace(/^#/, "");
    const filtered = q ? allRanked.filter((p) => String(p.pixel_id).includes(q)) : allRanked;
    const ps = fvState.comparePageSize;
    const totalPages = Math.max(1, Math.ceil(filtered.length / ps));
    fvState.comparePage = Math.max(1, Math.min(totalPages, fvState.comparePage));
    const startIdx = (fvState.comparePage - 1) * ps;
    const slice = filtered.slice(startIdx, startIdx + ps);

    el("fvComparePageLbl").textContent = `${fvState.comparePage}/${totalPages}`;
    el("fvComparePrevPage").disabled = fvState.comparePage <= 1;
    el("fvCompareNextPage").disabled = fvState.comparePage >= totalPages;
    el("fvCompareValHdr").textContent = `${cmp.metric_label}`;

    const selectedSet = new Set(fvState.selectedPixelIds.map(Number));
    const tbody = el("fvCompareTableBody");
    if (!slice.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="mono">No ranked pixels match this filter.</td></tr>`;
      return;
    }

    tbody.innerHTML = slice
      .map((p) => {
        const tieBadge = p.is_tied ? ` <span class="compare-tie-pill">Tie ×${esc(p.tie_group_size)}</span>` : "";
        const flags = [];
        if (p.is_highest) flags.push('<span class="compare-flag-high">Highest</span>');
        if (p.is_lowest) flags.push('<span class="compare-flag-low">Lowest</span>');
        const diffCell =
          p.delta_from_average != null
            ? `${p.delta_from_average >= 0 ? "+" : ""}${esc(p.delta_from_average)}`
            : "—";
        const activeCls = selectedSet.has(p.pixel_id) ? " compare-row-active" : "";
        return `
          <tr class="compare-rank-row${activeCls}" data-pixel-id="${esc(p.pixel_id)}" tabindex="0" role="button" title="Select ${esc(p.label)} on map and open in Pixel Inspector">
            <td class="mono">#${esc(p.rank)}${tieBadge}</td>
            <td class="mono"><strong>${esc(p.label)}</strong></td>
            <td class="mono">${esc(p.value)} ${esc(p.unit)}</td>
            <td class="mono">${diffCell}</td>
            <td class="mono">${esc(p.valid_timesteps)}/${esc(p.total_timesteps)}</td>
            <td>${flags.join(" ") || "—"}</td>
          </tr>`;
      })
      .join("");

    tbody.querySelectorAll("tr[data-pixel-id]").forEach((tr) => {
      const activateRow = () => {
        const pid = Number(tr.getAttribute("data-pixel-id"));
        if (pid >= 1) selectComparedPixel(pid);
      };
      tr.addEventListener("click", activateRow);
      tr.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          activateRow();
        }
      });
    });
  }

  async function selectComparedPixel(pixelId) {
    const entry = fvState.compareLookup.get(Number(pixelId));
    if (entry && entry.lat != null && entry.lon != null) {
      map.panTo([entry.lat, entry.lon], { animate: true });
    }
    await inspectPixel({ pixel_ids: [Number(pixelId)] });
    updateCompareClickedCallout(Number(pixelId));
    renderCompareRankedTable();
  }

  function renderConfirmedCropBadge(saved) {
    fvState.confirmedCrop = saved || null;
    const badge = el("fvConfirmedCropBadge");
    if (!badge) return;
    if (saved && saved.display_label) {
      badge.textContent = saved.display_label;
      badge.classList.remove("hidden");
    } else {
      badge.textContent = "";
      badge.classList.add("hidden");
    }
  }

  async function loadConfirmedCrop() {
    const fkey = fvState.fieldKey || (fvState.area && (fvState.area.dbId || fvState.area.uid));
    if (!fkey) return;
    try {
      const r = await fetch(`/fields/${encodeURIComponent(fkey)}/crop`);
      if (r.ok) {
        const data = await r.json();
        renderConfirmedCropBadge(data.confirmed_crop || null);
      }
    } catch (_e) {}
  }

  function updateHoverCellsFromPixels(pixels) {
    if (!Array.isArray(pixels) || !pixels.length) return;
    const cells = [];
    for (let i = 0; i < pixels.length; i += 1) {
      const p = pixels[i];
      if (Array.isArray(p.cell_bounds_wgs84) && p.cell_bounds_wgs84.length === 2) {
        cells.push({
          pixel_id: p.pixel_id,
          cell_bounds_wgs84: p.cell_bounds_wgs84,
          lat: p.lat,
          lon: p.lon,
        });
      }
    }
    if (cells.length) fvState.hoverCells = cells;
  }

  function findHoveredCell(lat, lng) {
    const cells = fvState.hoverCells || [];
    for (let i = 0; i < cells.length; i += 1) {
      const b = cells[i].cell_bounds_wgs84;
      if (lat >= b[0][0] && lat <= b[1][0] && lng >= b[0][1] && lng <= b[1][1]) {
        return cells[i];
      }
    }
    return null;
  }

  function clearHoverCell() {
    fvState.lastHoveredPixelId = null;
    hoverCellGroup.clearLayers();
    const mapEl = el("fvMap");
    if (mapEl) mapEl.classList.remove("pixel-clickable-hover");
    const pill = el("fvHoverPixelPill");
    if (pill) pill.textContent = "";
  }

  map.on("mousemove", (ev) => {
    if (!fvState.area) return;
    const lat = ev.latlng.lat;
    const lng = ev.latlng.lng;
    const hit = findHoveredCell(lat, lng);
    const mapEl = el("fvMap");
    const pill = el("fvHoverPixelPill");
    if (hit) {
      if (mapEl) mapEl.classList.add("pixel-clickable-hover");
      if (fvState.lastHoveredPixelId !== hit.pixel_id) {
        fvState.lastHoveredPixelId = hit.pixel_id;
        hoverCellGroup.clearLayers();
        L.rectangle(hit.cell_bounds_wgs84, {
          color: "#FFFFFF",
          weight: 2.2,
          dashArray: "3 3",
          fillColor: "#38BDF8",
          fillOpacity: 0.14,
          className: "pixel-hover-outline",
          interactive: false,
        }).addTo(hoverCellGroup);
        if (pill) pill.textContent = `Pixel #${hit.pixel_id}`;
      }
    } else if (fvState.fieldBounds && fvState.fieldBounds.contains(ev.latlng)) {
      if (mapEl) mapEl.classList.add("pixel-clickable-hover");
      if (fvState.lastHoveredPixelId !== null) {
        fvState.lastHoveredPixelId = null;
        hoverCellGroup.clearLayers();
        if (pill) pill.textContent = "";
      }
    } else {
      clearHoverCell();
    }
  });
  map.on("mouseout", clearHoverCell);

  function getActiveFieldStatMetric() {
    const pxSel = el("fvPxStatType");
    const stSel = el("fvStatType");
    const raw = (pxSel && pxSel.value && pxSel.value !== "all" ? pxSel.value : stSel && stSel.value && stSel.value !== "all" ? stSel.value : "mean");
    return raw || "mean";
  }

  function getActiveFieldStatMode() {
    const pxMode = el("fvPxStatMode");
    const stMode = el("fvStatMode");
    if (el("fvTabPixels") && el("fvTabPixels").classList.contains("active") && pxMode) {
      return pxMode.value || "whole_selected_period";
    }
    return (stMode && stMode.value) || "whole_selected_period";
  }

  async function refreshPixelVsFieldCard(pixelId) {
    const box = el("fvPixelVsFieldCard");
    if (!box || !fvState.area) return;
    const pid = Number(pixelId || (fvState.selectedPixelIds && fvState.selectedPixelIds[0]));
    if (!pid || pid < 1) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    const metric = getActiveFieldStatMetric();
    const mode = (el("fvPxStatMode") && el("fvPxStatMode").value) || "whole_selected_period";
    const rawThresh = el("fvCompareMinSteps") ? el("fvCompareMinSteps").value.trim() : "";
    const minSteps = rawThresh ? Math.max(1, parseInt(rawThresh, 10)) : null;
    try {
      const r = await fetch("/pixels/vs-field", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: fvState.area.geometry,
          variable: el("fvVarSelect").value,
          start: el("fvStartDate").value,
          end: el("fvEndDate").value,
          pixel_id: pid,
          metric,
          mode,
          field_name: fvState.area.name || "Selected Field",
          min_valid_timesteps: minSteps,
        }),
      });
      if (!r.ok) return;
      const vsData = await r.json();
      box.innerHTML = PxMod.renderPixelVsFieldCardHtml(vsData);
      box.classList.remove("hidden");
    } catch (_e) {}
  }

  async function runCropPhenologyAnalysis() {
    if (!fvState.area) return;
    const statusEl = el("fvCropStatus");
    const outEl = el("fvCropResults");
    const includeKcRet = Boolean(el("fvIncludeKcRet") && el("fvIncludeKcRet").checked);
    const fkey = fvState.fieldKey || fvState.area.dbId || fvState.area.uid || "field_default";
    if (statusEl) statusEl.textContent = "Computing derived NPP phenology, seasonal AETI (mm), and FAO reference timing match...";
    try {
      const r = await fetch("/analyze/crop-phenology", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: fvState.area.geometry,
          start: el("fvStartDate").value,
          end: el("fvEndDate").value,
          level: el("fvVarSelect").value.slice(0, 2) || "L3",
          field_key: fkey,
          field_name: fvState.area.name || "Selected Field",
          include_kc_ret_check: includeKcRet,
        }),
      });
      const launch = await r.json();
      if (!r.ok) throw new Error(launch.detail || "Crop phenology job failed to start.");
      let res = launch;
      if (launch && launch.job_id) {
        await waitJobSse(launch.job_id, (m) => { if (statusEl) statusEl.textContent = m; });
        const [stR, resR] = await Promise.all([
          fetch(`/jobs/${launch.job_id}`),
          fetch(`/jobs/${launch.job_id}/result?format=json`),
        ]);
        const stData = await stR.json();
        if (stData.status === "failed") throw new Error(stData.error || "Crop phenology analysis failed.");
        res = await resR.json();
      }
      fvState.lastCropResult = res;
      if (res.confirmed_crop) renderConfirmedCropBadge(res.confirmed_crop);
      if (statusEl) statusEl.textContent = "Completed derived phenology & FAO crop reference check.";
      outEl.innerHTML = PxMod.renderCropPhenologyCardHtml(res, {
        confirmedCrop: fvState.confirmedCrop || res.confirmed_crop,
        cardUid: "fvCropMainCard",
      });
      PxMod.bindCropConfirmHandlers(outEl, {
        fieldKey: fkey,
        fieldName: fvState.area.name || "Selected Field",
        areaId: fvState.area.dbId || null,
        onConfirmed: (saved) => renderConfirmedCropBadge(saved),
      });
    } catch (err) {
      if (statusEl) statusEl.textContent = `Error: ${err.message}`;
    }
  }

  function renderCompareResult(data) {
    fvState.compareData = data;
    fvState.compareLookup = new Map();
    (data.ranked_pixels || []).forEach((p) => fvState.compareLookup.set(Number(p.pixel_id), p));
    (data.excluded_pixels || []).forEach((p) => fvState.compareLookup.set(Number(p.pixel_id), p));
    updateHoverCellsFromPixels([...(data.ranked_pixels || []), ...(data.excluded_pixels || [])]);
    fvState.comparePage = 1;
    fvState.compareFilterText = "";
    if (el("fvCompareSearch")) el("fvCompareSearch").value = "";

    const card = el("fvCompareCard");
    card.classList.remove("hidden");

    const c = data.counts || {};
    el("fvCompareScopeLine").textContent = `Field: ${data.field_name} · Metric: ${data.metric_label} (${data.variable}) · ${data.scope_label}`;
    el("fvCompareThresholdBanner").textContent = `${data.min_valid_timesteps_rule} · Grid ${data.grid_fingerprint}`;

    const reasonsHtml = (data.exclusion_reasons || []).map((r) => `<li>${esc(r)}</li>`).join("");
    el("fvCompareCountsBar").innerHTML = `
      <div><strong>Compared: ${esc(c.compared_pixel_count)} pixel(s)</strong> · <strong>Excluded: ${esc(c.excluded_total_count)} pixel(s)</strong> (${esc(c.excluded_nodata_count)} NoData-only, ${esc(c.excluded_insufficient_data_count)} insufficient data; outside-area masked)</div>
      <ul class="fv-compare-reasons">${reasonsHtml}</ul>
    `;

    // Pinned Highest & Lowest section listed FIRST (showing ALL tied pixels!)
    const renderExtremeGroup = (title, cls, pixels, isTied) => {
      if (!pixels || !pixels.length) {
        return `<div class="compare-extreme-box ${cls}"><div class="compare-extreme-head">${esc(title)}</div><div class="mono">No ranked pixels</div></div>`;
      }
      const tieTag = isTied ? ` <span class="compare-tie-pill">Tied (${pixels.length} pixels)</span>` : "";
      const itemsHtml = pixels
        .map(
          (p) => `<button type="button" class="quick-chip mono compare-extreme-chip" data-pixel-id="${esc(p.pixel_id)}">${esc(p.label)} · Rank #${esc(p.rank)} · ${esc(p.value)} ${esc(p.unit)}</button>`
        )
        .join("");
      return `
        <div class="compare-extreme-box ${cls}">
          <div class="compare-extreme-head"><strong>${esc(title)}</strong>${tieTag}</div>
          <div class="fv-pixel-chips">${itemsHtml}</div>
        </div>`;
    };

    const avgBoxHtml = `
      <div class="compare-extreme-box extreme-avg" id="fvCompareAllAvgBox">
        <div class="compare-extreme-head"><strong>All Pixels Average</strong><span class="badge badge-derived">DERIVED</span></div>
        <div class="compare-avg-value mono">${data.all_pixels_average != null ? `${esc(data.all_pixels_average)} ${esc(data.unit)}` : "—"}</div>
        <div class="fv-status-line">Across all <strong>${esc(c.compared_pixel_count)}</strong> compared valid pixel(s) (${esc(c.excluded_total_count)} excluded)</div>
      </div>`;

    el("fvCompareExtremes").innerHTML =
      avgBoxHtml +
      renderExtremeGroup("Highest Pixel(s)", "extreme-high", data.highest_pixels, data.highest_is_tied) +
      renderExtremeGroup("Lowest Pixel(s)", "extreme-low", data.lowest_pixels, data.lowest_is_tied);

    el("fvCompareExtremes")
      .querySelectorAll("button[data-pixel-id]")
      .forEach((btn) => {
        btn.addEventListener("click", () => selectComparedPixel(Number(btn.getAttribute("data-pixel-id"))));
      });

    renderCompareRankedTable();

    // Excluded pixels section ("insufficient data" & NoData-only)
    const exWrap = el("fvCompareExcludedWrap");
    const excluded = data.excluded_pixels || [];
    if (excluded.length > 0) {
      exWrap.classList.remove("hidden");
      const preview = excluded.slice(0, 40);
      const moreTxt = excluded.length > 40 ? ` (showing first 40 of ${excluded.length})` : "";
      const exItems = preview
        .map(
          (p) => `<button type="button" class="quick-chip mono compare-excluded-chip" data-pixel-id="${esc(p.pixel_id)}" title="${esc(p.reason)}">${esc(p.label)} · ${esc(p.status_label)} (${esc(p.valid_timesteps)}/${esc(p.total_timesteps)})</button>`
        )
        .join("");
      exWrap.innerHTML = `
        <div class="fv-status-line"><strong>Excluded from ranking (${esc(excluded.length)})${esc(moreTxt)}:</strong> marked <code>insufficient data</code> or <code>NoData</code> (never ranked or treated as zero).</div>
        <div class="fv-pixel-chips">${exItems}</div>
      `;
      exWrap.querySelectorAll("button[data-pixel-id]").forEach((btn) => {
        btn.addEventListener("click", () => selectComparedPixel(Number(btn.getAttribute("data-pixel-id"))));
      });
    } else {
      exWrap.classList.add("hidden");
      exWrap.innerHTML = "";
    }

    renderCompareExtremesOnMap(data);
    if (fvState.selectedPixelIds.length > 0) {
      updateCompareClickedCallout(fvState.selectedPixelIds[0]);
    } else {
      el("fvCompareClickedCallout").classList.add("hidden");
    }
  }

  function clearComparePixels() {
    fvState.compareData = null;
    fvState.compareLookup = new Map();
    compareExtremesGroup.clearLayers();
    if (el("fvCompareCard")) el("fvCompareCard").classList.add("hidden");
    if (el("fvCompareClickedCallout")) el("fvCompareClickedCallout").classList.add("hidden");
    if (el("fvBtnComparePixels")) el("fvBtnComparePixels").classList.remove("active");
  }

  async function runComparePixels() {
    if (!fvState.area) return;
    activateTab("fvTabPixels");
    const variable = el("fvVarSelect").value;
    const start = el("fvStartDate").value;
    const end = el("fvEndDate").value;
    const mode = el("fvPxStatMode") ? el("fvPxStatMode").value : "whole_selected_period";
    let chosenMetric = el("fvPxStatType") ? el("fvPxStatType").value : "mean";
    let notePrefix = "";
    if (chosenMetric === "all") {
      chosenMetric = "mean";
      if (el("fvPxStatType")) el("fvPxStatType").value = "mean";
      notePrefix = "Compare Pixels runs one metric at a time — switched to Mean / Average. ";
    }

    const rawThresh = el("fvCompareMinSteps") ? el("fvCompareMinSteps").value.trim() : "";
    const minSteps = rawThresh ? Math.max(1, parseInt(rawThresh, 10)) : null;

    el("fvPxStatsStatus").textContent = `${notePrefix}Comparing all valid pixels in "${fvState.area.name}" on ${chosenMetric} (${start} → ${end})...`;
    if (el("fvBtnComparePixels")) el("fvBtnComparePixels").classList.add("active");

    try {
      const r = await fetch("/pixels/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: fvState.area.geometry,
          variable,
          start,
          end,
          metric: chosenMetric,
          mode,
          field_name: fvState.area.name || "Selected Field",
          min_valid_timesteps: minSteps,
        }),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || "Pixel comparison failed.");
      el("fvPxStatsStatus").textContent = `${notePrefix}${data.plain_summary}`;
      renderCompareResult(data);
    } catch (err) {
      el("fvPxStatsStatus").textContent = `Error: ${err.message}`;
    }
  }

  // Highlight selected pixel chip(s) in the deterministic pixel list
  function syncSelectedPixelChips() {
    const selectedSet = new Set(fvState.selectedPixelIds.map(Number));
    el("fvPixelListWrap")
      .querySelectorAll("button[data-pixel-id]")
      .forEach((btn) => {
        const pid = Number(btn.getAttribute("data-pixel-id"));
        btn.classList.toggle("active", selectedSet.has(pid));
      });
  }

  function renderCurrentPixelDetail() {
    if (!fvState.lastInspectData) return;
    const focusStat = el("fvInspectorStatFocus") ? el("fvInspectorStatFocus").value : "all";
    el("fvPixelDetail").innerHTML = PxMod.renderPixelDetailHtml(fvState.lastInspectData, { focusStat });
  }

  // Pixel Inspector (selects existing deterministic grid-derived ID — never assigns or renumbers on click)
  async function inspectPixel(reqOpts) {
    if (!fvState.area) return;
    activateTab("fvTabPixels");
    const variable = el("fvVarSelect").value;
    el("fvPixelGridMeta").textContent = "Inspecting deterministic pixel...";
    try {
      const r = await fetch("/pixels/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: fvState.area.geometry,
          variable,
          start: el("fvStartDate").value,
          end: el("fvEndDate").value,
          extra_variables: fvState.loadedVariables.filter((v) => v !== variable),
          ...reqOpts,
        }),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || "Pixel inspection failed.");
      fvState.lastInspectData = data;
      fvState.selectedPixelIds = (data.pixels || []).map((px) => Number(px.pixel_id));
      el("fvPixelIdInput").value = fvState.selectedPixelIds.join(", ");
      const dr = data.actual_period ? `${data.actual_period.start} → ${data.actual_period.end}` : "";
      el("fvPixelGridMeta").textContent = `Grid ${data.grid_fingerprint} · ${data.total_valid_pixels}/${data.total_study_area_pixels} valid pixels (${data.nodata_only_pixels} NoData-only) · ${dr}`;
      pixelMarkerGroup.clearLayers();
      (data.pixels || []).forEach((px, idx) => {
        const cmpEntry = fvState.compareData ? fvState.compareLookup.get(Number(px.pixel_id)) : null;
        const col = cmpEntry ? "#2563EB" : PxMod.PIXEL_PALETTE[idx % PxMod.PIXEL_PALETTE.length];
        const badgeTxt = cmpEntry
          ? (cmpEntry.status === "ranked"
              ? `#${px.pixel_id} · R#${cmpEntry.rank} (${cmpEntry.value})`
              : `#${px.pixel_id} · ${cmpEntry.status_label}`)
          : `#${px.pixel_id}`;
        // Visual-only raised 3D highlight centered strictly over the original geographic cell
        PxMod.renderPixelMarkerOnLayerGroup(pixelMarkerGroup, px, col, {
          raised: true,
          pillText: badgeTxt,
          pillClass: cmpEntry ? "compare-selected-pill" : "",
        });
      });
      syncSelectedPixelChips();
      el("fvPixelChartWrap").classList.remove("hidden");
      fvState.pixelChart = PxMod.buildPixelCompareChart(el("fvPixelChart"), data, fvState.pixelChart);
      renderCurrentPixelDetail();
      if (fvState.selectedPixelIds.length > 0) {
        refreshPixelVsFieldCard(fvState.selectedPixelIds[0]);
      }
      if (fvState.compareData && fvState.selectedPixelIds.length > 0) {
        updateCompareClickedCallout(fvState.selectedPixelIds[0]);
        renderCompareRankedTable();
      }
    } catch (err) {
      el("fvPixelGridMeta").textContent = `Error: ${err.message}`;
    }
  }

  async function loadPixelList() {
    if (!fvState.area) return;
    const variable = el("fvVarSelect").value;
    const start = el("fvStartDate").value;
    const end = el("fvEndDate").value;
    const reqKey = `${variable}|${start}|${end}`;
    el("fvPixelGridMeta").textContent = "Loading deterministic pixel index...";
    try {
      const r = await fetch("/pixels/list", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: fvState.area.geometry,
          variable,
          start,
          end,
          page: 1,
          page_size: 400,
          only_valid: true,
        }),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || "Failed to list pixels.");
      fvState.pixelListKey = reqKey;
      updateHoverCellsFromPixels(data.pixels || []);
      const shownChips = (data.pixels || []).slice(0, 48);
      el("fvPixelGridMeta").textContent = `Grid ${data.grid_fingerprint} · Showing ${shownChips.length} of ${data.total_valid_pixels} valid pixels (${data.nodata_only_pixels} NoData-only) · ${start} → ${end}`;
      const wrap = el("fvPixelListWrap");
      wrap.innerHTML = "";
      shownChips.forEach((px) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "quick-chip mono";
        btn.setAttribute("data-pixel-id", String(px.pixel_id));
        btn.textContent = `#${px.pixel_id} (${px.mean ?? "ND"})`;
        btn.title = `Select deterministic Pixel #${px.pixel_id} (r${px.row}, c${px.col})`;
        btn.addEventListener("click", () => inspectPixel({ pixel_ids: [px.pixel_id] }));
        wrap.appendChild(btn);
      });
      syncSelectedPixelChips();
    } catch (err) {
      el("fvPixelGridMeta").textContent = `Error: ${err.message}`;
    }
  }

  async function reloadGridForCurrentDates() {
    if (!fvState.area) return;
    fvState.pixelListKey = null;
    await loadPixelList();
    if (fvState.compareData) {
      await runComparePixels();
    }
    if (fvState.selectedPixelIds.length > 0) {
      await inspectPixel({ pixel_ids: fvState.selectedPixelIds.slice() });
    }
  }

  // Chart All Pixels
  async function loadAllPixelsChart(page) {
    if (!fvState.area) return;
    const reqPage = page || 1;
    const mode = el("fvAllPxMode").value;
    const maxLines = Number(el("fvAllPxMaxLines").value || 25);
    const banner = el("fvAllPxBanner");
    banner.textContent = "Computing all-pixel distribution over every valid pixel in this field...";
    banner.classList.remove("hidden");

    try {
      const r = await fetch("/pixels/chart-all", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: fvState.area.geometry,
          variable: el("fvVarSelect").value,
          start: el("fvStartDate").value,
          end: el("fvEndDate").value,
          display_mode: mode,
          page: reqPage,
          page_size: maxLines,
          max_lines: maxLines,
        }),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || "Chart all pixels failed.");
      fvState.allPxPage = data.page;
      fvState.allPxTotalPages = data.total_pages;
      el("fvAllPxPageLabel").textContent = `Page ${data.page}/${data.total_pages}`;
      el("fvBtnPrevPage").disabled = data.page <= 1;
      el("fvBtnNextPage").disabled = data.page >= data.total_pages;
      banner.innerHTML = `<strong>Represents all ${esc(data.total_valid_pixels)} valid pixels</strong> (${esc(data.nodata_only_pixels)} NoData-only excluded) · ${esc(data.sampling_note)}`;
      fvState.allPixelsChart = PxMod.buildAllPixelsChart(el("fvAllPixelsChart"), data, fvState.allPixelsChart);
    } catch (err) {
      banner.textContent = `Error: ${err.message}`;
    }
  }

  // Field-scoped chat
  el("fvChatForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const msg = el("fvChatInput").value.trim();
    if (!msg || !fvState.area) return;
    el("fvChatInput").value = "";
    const feed = el("fvChatFeed");
    feed.insertAdjacentHTML("beforeend", `<div class="msg msg-user"><div class="msg-bubble">${esc(msg)}</div></div>`);
    const card = document.createElement("div");
    card.className = "msg msg-assistant";
    card.innerHTML = `<div class="msg-bubble">Running on ${esc(fvState.area.name)}...</div>`;
    feed.appendChild(card);
    feed.scrollTop = feed.scrollHeight;

    try {
      const fkey = fvState.fieldKey || fvState.area.dbId || fvState.area.uid || "field_default";
      const r = await fetch("/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          message: msg,
          area_id: fvState.area.dbId || null,
          region: fvState.area.geometry,
          level: el("fvVarSelect").value.slice(0, 2) || "L3",
          start: el("fvStartDate").value,
          end: el("fvEndDate").value,
          active_variable: el("fvVarSelect").value,
          active_stat: getActiveFieldStatMetric(),
          active_mode: getActiveFieldStatMode(),
          field_key: fkey,
          field_name: fvState.area.name || "Selected Field",
          loaded_variables: fvState.loadedVariables,
        }),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || "Chat error");
      if (data.reply_mode !== "job") {
        const evBadge = PxMod.renderEvidenceBadge(data.evidence_type || "WaPOR observation");
        const formattedMsg = PxMod.formatEvidenceTagsHtml(
          esc(data.assistant_message || "")
            .replace(/`([^`]+)`/g, "<code>$1</code>")
            .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
            .replace(/\n/g, "<br>")
        );
        card.innerHTML = `<div class="msg-bubble"><div class="fv-inline-bar" style="margin-bottom:4px"><strong>${esc(data.title || "WaPOR Assistant")}</strong> ${evBadge}</div><div>${formattedMsg}</div></div>`;
        feed.scrollTop = feed.scrollHeight;
        return;
      }
      await waitJobSse(data.job_id);
      const resR = await fetch(`/jobs/${data.job_id}/result?format=json`);
      const res = await resR.json();
      const summaryTxt = res.conversational_summary || data.assistant_message || "Completed.";
      const resEvBadge = PxMod.renderEvidenceBadge(res.evidence_type || (res.is_derived ? "Derived signal" : "WaPOR observation"));
      const formattedSum = PxMod.formatEvidenceTagsHtml(
        esc(summaryTxt)
          .replace(/`([^`]+)`/g, "<code>$1</code>")
          .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
          .replace(/\n/g, "<br>")
      );
      card.innerHTML = `<div class="msg-bubble"><div class="fv-inline-bar" style="margin-bottom:4px">${resEvBadge}</div><div>${formattedSum}</div><div class="provenance-box" style="margin-top:6px"><strong>Source:</strong> ${esc((res.source_variables || []).join(", "))} · <strong>is_derived:</strong> ${res.is_derived ? "true" : "false"}</div></div>`;
      if (data.job_type === "pixel_nl_query") {
        // Highlight matched pixel(s) on map WITHOUT changing UI selectors
        nlHighlightGroup.clearLayers();
        PxMod.renderNLQueryPixelsOnLayerGroup(nlHighlightGroup, res);
        const matched = Array.isArray(res.matched_pixels) ? res.matched_pixels : [];
        if (matched.length > 0) {
          const chipsHtml = matched
            .slice(0, 24)
            .map(
              (p) => `<button type="button" class="quick-chip mono" data-nl-pid="${esc(p.pixel_id)}">#${esc(p.pixel_id)} (${esc(p.value)} ${esc(res.unit)})</button>`
            )
            .join("");
          card.querySelector(".msg-bubble").insertAdjacentHTML(
            "beforeend",
            `<div class="fv-status-line mono" style="margin-top:6px">Matched: <strong>${esc(res.matched_count ?? matched.length)}</strong> pixel(s) · Layer: ${esc(res.variable)} · Stat: ${esc(res.metric_label)} · Unit: ${esc(res.unit)}</div><div class="fv-pixel-chips" style="margin-top:4px">${chipsHtml}</div>`
          );
          card.querySelectorAll("button[data-nl-pid]").forEach((btn) => {
            btn.addEventListener("click", () => inspectPixel({ pixel_ids: [Number(btn.getAttribute("data-nl-pid"))] }));
          });
        }
      } else if (data.job_type === "crop_phenology") {
        fvState.lastCropResult = res;
        if (res.confirmed_crop) renderConfirmedCropBadge(res.confirmed_crop);
        const cropHtml = PxMod.renderCropPhenologyCardHtml(res, {
          confirmedCrop: fvState.confirmedCrop || res.confirmed_crop,
          cardUid: `fvChatCrop_${data.job_id}`,
        });
        card.querySelector(".msg-bubble").insertAdjacentHTML("beforeend", `<div style="margin-top:8px">${cropHtml}</div>`);
        PxMod.bindCropConfirmHandlers(card, {
          fieldKey: fkey,
          fieldName: fvState.area.name || "Selected Field",
          areaId: fvState.area.dbId || null,
          onConfirmed: (saved) => renderConfirmedCropBadge(saved),
        });
        if (el("fvCropResults")) {
          el("fvCropResults").innerHTML = PxMod.renderCropPhenologyCardHtml(res, {
            confirmedCrop: fvState.confirmedCrop || res.confirmed_crop,
            cardUid: "fvCropMainCard",
          });
          PxMod.bindCropConfirmHandlers(el("fvCropResults"), {
            fieldKey: fkey,
            fieldName: fvState.area.name || "Selected Field",
            areaId: fvState.area.dbId || null,
            onConfirmed: (saved) => renderConfirmedCropBadge(saved),
          });
        }
      } else if (data.job_type === "raster_stats") {
        activateTab("fvTabStats");
        renderStatsResult(data.job_id, res);
        const mlR = await fetch(`/jobs/${data.job_id}/map-layer`);
        if (mlR.ok) {
          const ml = await mlR.json();
          if (ml.raster_overlay) addRasterOverlay(ml.raster_overlay, ml.raster_overlay.layer_name);
        }
      } else if (data.job_type === "pixel_inspect") {
        activateTab("fvTabPixels");
        fvState.lastInspectData = res;
        fvState.selectedPixelIds = (res.pixels || []).map((px) => Number(px.pixel_id));
        el("fvPixelIdInput").value = fvState.selectedPixelIds.join(", ");
        pixelMarkerGroup.clearLayers();
        (res.pixels || []).forEach((px, idx) => PxMod.renderPixelMarkerOnLayerGroup(pixelMarkerGroup, px, PxMod.PIXEL_PALETTE[idx % PxMod.PIXEL_PALETTE.length], { raised: true }));
        syncSelectedPixelChips();
        el("fvPixelChartWrap").classList.remove("hidden");
        fvState.pixelChart = PxMod.buildPixelCompareChart(el("fvPixelChart"), res, fvState.pixelChart);
        renderCurrentPixelDetail();
        if (fvState.selectedPixelIds.length > 0) refreshPixelVsFieldCard(fvState.selectedPixelIds[0]);
      } else if (data.job_type === "chart_all_pixels") {
        activateTab("fvTabAllPixels");
        const banner = el("fvAllPxBanner");
        banner.classList.remove("hidden");
        banner.innerHTML = `<strong>Represents all ${esc(res.total_valid_pixels)} valid pixels</strong> · ${esc(res.sampling_note)}`;
        fvState.allPixelsChart = PxMod.buildAllPixelsChart(el("fvAllPixelsChart"), res, fvState.allPixelsChart);
      }
      feed.scrollTop = feed.scrollHeight;
    } catch (err) {
      card.innerHTML = `<div class="msg-bubble"><div class="error-box">${esc(err.message)}</div></div>`;
    }
  });

  // Wire controls
  el("fvBtnRunStats").addEventListener("click", runFieldStats);
  if (el("fvBtnRunPxStats")) el("fvBtnRunPxStats").addEventListener("click", runPixelDataStats);
  if (el("fvBtnComparePixels")) el("fvBtnComparePixels").addEventListener("click", runComparePixels);
  if (el("fvBtnAnalyzeCrop")) el("fvBtnAnalyzeCrop").addEventListener("click", runCropPhenologyAnalysis);
  if (el("fvPxStatType")) {
    el("fvPxStatType").addEventListener("change", () => {
      if (fvState.selectedPixelIds.length > 0) refreshPixelVsFieldCard(fvState.selectedPixelIds[0]);
    });
  }
  if (el("fvPxStatMode")) {
    el("fvPxStatMode").addEventListener("change", () => {
      if (fvState.selectedPixelIds.length > 0) refreshPixelVsFieldCard(fvState.selectedPixelIds[0]);
    });
  }
  if (el("fvBtnExitCompare")) el("fvBtnExitCompare").addEventListener("click", clearComparePixels);
  if (el("fvCompareSearch")) {
    el("fvCompareSearch").addEventListener("input", () => {
      fvState.compareFilterText = el("fvCompareSearch").value || "";
      fvState.comparePage = 1;
      renderCompareRankedTable();
    });
  }
  if (el("fvComparePrevPage")) {
    el("fvComparePrevPage").addEventListener("click", () => {
      fvState.comparePage = Math.max(1, fvState.comparePage - 1);
      renderCompareRankedTable();
    });
  }
  if (el("fvCompareNextPage")) {
    el("fvCompareNextPage").addEventListener("click", () => {
      fvState.comparePage += 1;
      renderCompareRankedTable();
    });
  }
  if (el("fvInspectorStatFocus")) el("fvInspectorStatFocus").addEventListener("change", renderCurrentPixelDetail);
  if (el("fvBtnReloadGrid")) el("fvBtnReloadGrid").addEventListener("click", reloadGridForCurrentDates);
  el("fvVarSelect").addEventListener("change", () => {
    if (el("fvTabPixels").classList.contains("active")) reloadGridForCurrentDates();
  });
  el("fvStartDate").addEventListener("change", () => {
    if (el("fvTabPixels").classList.contains("active")) reloadGridForCurrentDates();
  });
  el("fvEndDate").addEventListener("change", () => {
    if (el("fvTabPixels").classList.contains("active")) reloadGridForCurrentDates();
  });
  el("fvBtnLoadPixelList").addEventListener("click", loadPixelList);
  el("fvBtnInspectIds").addEventListener("click", () => {
    const raw = el("fvPixelIdInput").value || "";
    const ids = (raw.match(/\d+/g) || []).map((n) => Number(n)).filter((n) => n >= 1);
    if (ids.length) inspectPixel({ pixel_ids: ids });
  });
  el("fvBtnLoadAllPixels").addEventListener("click", () => loadAllPixelsChart(1));
  el("fvBtnPrevPage").addEventListener("click", () => loadAllPixelsChart(Math.max(1, fvState.allPxPage - 1)));
  el("fvBtnNextPage").addEventListener("click", () => loadAllPixelsChart(Math.min(fvState.allPxTotalPages, fvState.allPxPage + 1)));

  // Map click -> inspect clicked pixel inside this field
  map.on("click", (ev) => {
    if (!fvState.area) return;
    inspectPixel({ lon: ev.latlng.lng, lat: ev.latlng.lat });
  });

  // Boot: load scoped field snapshot from localStorage or backend /areas/{id}
  async function boot() {
    let payload = null;
    if (storageKey) {
      try {
        const raw = localStorage.getItem(storageKey);
        if (raw) payload = JSON.parse(raw);
      } catch (_e) {}
    }
    if (!payload && areaIdParam) {
      try {
        const r = await fetch(`/areas/${encodeURIComponent(areaIdParam)}`);
        if (r.ok) {
          const a = await r.json();
          payload = { area: { dbId: a.id, name: a.name, geometry: a.geometry_geojson, area_ha: a.area_ha, area_km2: a.area_km2 } };
        }
      } catch (_e) {}
    }
    if (!payload || !payload.area || !payload.area.geometry) {
      el("fvFieldTitle").textContent = "No Study Area Selected";
      el("fvFieldSub").textContent = "Return to Main Explorer, select or draw a field, and click Open field view.";
      return;
    }

    fvState.area = payload.area;
    fvState.fieldKey = fvState.fieldKey || payload.fieldKey || null;
    if (fvState.fieldKey) {
      window.name = `wapor_fv_${String(fvState.fieldKey).replace(/[^a-zA-Z0-9_-]/g, "_")}`;
      const hbKey = `wapor_fv_open_${fvState.fieldKey}`;
      const writeHeartbeat = () => {
        try {
          localStorage.setItem(hbKey, String(Date.now()));
        } catch (_e) {}
      };
      const clearHeartbeat = () => {
        try {
          localStorage.removeItem(hbKey);
        } catch (_e) {}
      };
      writeHeartbeat();
      setInterval(writeHeartbeat, 1500);
      window.addEventListener("pagehide", clearHeartbeat);
      window.addEventListener("beforeunload", clearHeartbeat);
    }
    if (payload.start) el("fvStartDate").value = payload.start;
    if (payload.end) el("fvEndDate").value = payload.end;
    if (payload.activeVariable) {
      const sel = el("fvVarSelect");
      if (!Array.from(sel.options).some((o) => o.value === payload.activeVariable)) {
        const opt = document.createElement("option");
        opt.value = payload.activeVariable;
        opt.textContent = payload.activeVariable;
        sel.prepend(opt);
      }
      sel.value = payload.activeVariable;
    }
    if (Array.isArray(payload.loadedVariables)) {
      fvState.loadedVariables = payload.loadedVariables.slice();
    }

    el("fvFieldTitle").textContent = `Field View — ${fvState.area.name || "Selected Field"}`;
    document.title = `${fvState.area.name || "Field"} — Field View · WaPOR v3 Explorer`;
    el("fvFieldSub").textContent = `${fvState.area.area_ha ?? "?"} ha (${fvState.area.area_km2 ?? "?"} km²) · Raw FAO WaPOR v3 Only`;

    const polyLayer = L.geoJSON(fvState.area.geometry, {
      style: { color: "#0F766E", weight: 2.5, fillColor: "#0F766E", fillOpacity: 0.08 },
    }).addTo(fieldBoundaryGroup);
    const bounds = polyLayer.getBounds();
    if (bounds && bounds.isValid()) {
      fvState.fieldBounds = bounds;
      map.fitBounds(bounds.pad(0.25), { maxZoom: 16 });
    }
    loadConfirmedCrop();

    // Activate requested tab (e.g. Pixel-to-Pixel Mode -> "Pixel Data")
    const reqTab = initialTabParam || payload.requestedTab || null;
    if (reqTab) {
      activateTabByName(reqTab);
    }
  }

  boot();
})();
