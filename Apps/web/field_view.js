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

  const fvState = {
    area: null, // { name, geometry, area_ha, area_km2, dbId }
    loadedVariables: [],
    layers: [],
    statsChart: null,
    pixelChart: null,
    allPixelsChart: null,
    allPxPage: 1,
    allPxTotalPages: 1,
  };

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
    ["fvTabChat", "fvPaneChat"],
  ];
  function activateTab(tabId) {
    tabDefs.forEach(([tid, pid]) => {
      const on = tid === tabId;
      el(tid).classList.toggle("active", on);
      el(pid).classList.toggle("hidden", !on);
    });
  }
  tabDefs.forEach(([tid]) => el(tid).addEventListener("click", () => activateTab(tid)));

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

  // Stats Runner
  async function runFieldStats() {
    if (!fvState.area) return;
    const variable = el("fvVarSelect").value;
    const start = el("fvStartDate").value;
    const end = el("fvEndDate").value;
    const stat = el("fvStatType").value;
    const mode = el("fvStatMode").value;
    const period_group = el("fvPeriodGroup").value;
    el("fvStatsStatus").textContent = `Queuing ${stat} (${mode}) for ${variable}...`;

    try {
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
      await waitJobSse(launch.job_id, (m) => { el("fvStatsStatus").textContent = m; });
      const [stR, resR] = await Promise.all([
        fetch(`/jobs/${launch.job_id}`),
        fetch(`/jobs/${launch.job_id}/result?format=json`),
      ]);
      const stData = await stR.json();
      if (stData.status === "failed") throw new Error(stData.error || "Stats failed.");
      const res = await resR.json();
      if (!fvState.loadedVariables.includes(variable)) fvState.loadedVariables.push(variable);
      el("fvStatsStatus").textContent = `Completed (${res.summary.valid_pixel_count} valid px, ${res.summary.nodata_pixel_count} NoData excluded).`;

      // Draw on map if per_pixel or per_pixel_per_period
      if (res.mode !== "per_period") {
        const mlR = await fetch(`/jobs/${launch.job_id}/map-layer`);
        if (mlR.ok) {
          const ml = await mlR.json();
          if (ml.raster_overlay) addRasterOverlay(ml.raster_overlay, `${variable} ${stat} (${mode})`);
        }
      }

      renderStatsResult(launch.job_id, res);
    } catch (err) {
      el("fvStatsStatus").textContent = `Error: ${err.message}`;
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

    el("fvStatsResults").innerHTML = `
      <div class="fv-card">
        <div class="result-head">
          <div class="result-title">${esc(res.variable)} — ${esc(res.stat)} (${esc(res.mode)})</div>
          <span class="badge badge-derived">DERIVED</span>
        </div>
        <p class="fv-conv-text">${esc(res.conversational_summary || "")}</p>
        <div class="px-kpi-grid">
          <div class="kpi-card"><div class="kpi-label">Valid Pixels</div><div class="kpi-value">${esc(s.valid_pixel_count)}</div><div class="kpi-unit">${esc(s.nodata_pixel_count)} NoData excl.</div></div>
          <div class="kpi-card"><div class="kpi-label">Spatial Min</div><div class="kpi-value">${esc(s.spatial_min ?? "—")}</div><div class="kpi-unit">${esc(res.unit)}</div></div>
          <div class="kpi-card"><div class="kpi-label">Spatial Mean</div><div class="kpi-value">${esc(s.spatial_mean ?? "—")}</div><div class="kpi-unit">${esc(res.unit)}</div></div>
          <div class="kpi-card"><div class="kpi-label">Spatial Max</div><div class="kpi-value">${esc(s.spatial_max ?? "—")}</div><div class="kpi-unit">${esc(res.unit)}</div></div>
        </div>
        ${bucketsHtml}
        <div class="fv-chart-card"><canvas id="fvStatsCanvas"></canvas></div>
        <div class="px-table-wrap">
          <table class="px-table">
            <thead><tr><th>Period</th><th>Valid Px</th><th>NoData</th><th>Min</th><th>Mean</th><th>Max</th><th>Cum. (${esc(res.cumulative_unit)})</th></tr></thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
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

  // Pixel Inspector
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
      el("fvPixelGridMeta").textContent = `Grid ${data.grid_fingerprint} · ${data.total_valid_pixels}/${data.total_study_area_pixels} valid pixels (${data.nodata_only_pixels} NoData-only)`;
      pixelMarkerGroup.clearLayers();
      (data.pixels || []).forEach((px, idx) => {
        PxMod.renderPixelMarkerOnLayerGroup(pixelMarkerGroup, px, PxMod.PIXEL_PALETTE[idx % PxMod.PIXEL_PALETTE.length]);
      });
      el("fvPixelChartWrap").classList.remove("hidden");
      fvState.pixelChart = PxMod.buildPixelCompareChart(el("fvPixelChart"), data, fvState.pixelChart);
      el("fvPixelDetail").innerHTML = PxMod.renderPixelDetailHtml(data);
    } catch (err) {
      el("fvPixelGridMeta").textContent = `Error: ${err.message}`;
    }
  }

  async function loadPixelList() {
    if (!fvState.area) return;
    el("fvPixelGridMeta").textContent = "Loading deterministic pixel index...";
    try {
      const r = await fetch("/pixels/list", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: fvState.area.geometry,
          variable: el("fvVarSelect").value,
          start: el("fvStartDate").value,
          end: el("fvEndDate").value,
          page: 1,
          page_size: 48,
          only_valid: true,
        }),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || "Failed to list pixels.");
      el("fvPixelGridMeta").textContent = `Grid ${data.grid_fingerprint} · Showing ${data.pixels.length} of ${data.total_valid_pixels} valid pixels (${data.nodata_only_pixels} NoData-only)`;
      const wrap = el("fvPixelListWrap");
      wrap.innerHTML = "";
      (data.pixels || []).forEach((px) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "quick-chip mono";
        btn.textContent = `#${px.pixel_id} (${px.mean ?? "ND"})`;
        btn.addEventListener("click", () => inspectPixel({ pixel_ids: [px.pixel_id] }));
        wrap.appendChild(btn);
      });
    } catch (err) {
      el("fvPixelGridMeta").textContent = `Error: ${err.message}`;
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
          loaded_variables: fvState.loadedVariables,
        }),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || "Chat error");
      if (data.reply_mode !== "job") {
        card.innerHTML = `<div class="msg-bubble">${esc(data.assistant_message || "")}</div>`;
        return;
      }
      await waitJobSse(data.job_id);
      const resR = await fetch(`/jobs/${data.job_id}/result?format=json`);
      const res = await resR.json();
      const summaryTxt = res.conversational_summary || data.assistant_message || "Completed.";
      card.innerHTML = `<div class="msg-bubble"><div>${esc(summaryTxt)}</div><div class="provenance-box" style="margin-top:6px"><strong>Source:</strong> ${esc((res.source_variables || []).join(", "))} · <strong>is_derived:</strong> ${res.is_derived ? "true" : "false"}</div></div>`;
      if (data.job_type === "raster_stats") {
        activateTab("fvTabStats");
        renderStatsResult(data.job_id, res);
        const mlR = await fetch(`/jobs/${data.job_id}/map-layer`);
        if (mlR.ok) {
          const ml = await mlR.json();
          if (ml.raster_overlay) addRasterOverlay(ml.raster_overlay, ml.raster_overlay.layer_name);
        }
      } else if (data.job_type === "pixel_inspect") {
        activateTab("fvTabPixels");
        pixelMarkerGroup.clearLayers();
        (res.pixels || []).forEach((px, idx) => PxMod.renderPixelMarkerOnLayerGroup(pixelMarkerGroup, px, PxMod.PIXEL_PALETTE[idx % PxMod.PIXEL_PALETTE.length]));
        el("fvPixelChartWrap").classList.remove("hidden");
        fvState.pixelChart = PxMod.buildPixelCompareChart(el("fvPixelChart"), res, fvState.pixelChart);
        el("fvPixelDetail").innerHTML = PxMod.renderPixelDetailHtml(res);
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
    el("fvFieldSub").textContent = `${fvState.area.area_ha ?? "?"} ha (${fvState.area.area_km2 ?? "?"} km²) · Raw FAO WaPOR v3 Only`;

    const polyLayer = L.geoJSON(fvState.area.geometry, {
      style: { color: "#0F766E", weight: 2.5, fillColor: "#0F766E", fillOpacity: 0.08 },
    }).addTo(fieldBoundaryGroup);
    const bounds = polyLayer.getBounds();
    if (bounds && bounds.isValid()) {
      map.fitBounds(bounds.pad(0.25), { maxZoom: 16 });
    }
  }

  boot();
})();
