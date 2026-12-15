/* WaPOR v3 Deterministic Pixel Inspector & Chart-All-Pixels Module
 * Shared between the main Explorer view (index.html) and the Field-Scoped View (field_view.html).
 * Guarantees:
 *   - Every valid pixel inside the study area has a deterministic 1-based ID (`Pixel #1..#N`).
 *   - Clicking any pixel highlights its exact footprint and displays a small `#id` label marker on Leaflet.
 *   - Shows all layer values per timestep, period-over-period change, and NoData-excluded statistics.
 *   - "Chart all pixels" renders exact all-pixel mean + min–max/IQR envelopes over ALL valid pixels
 *     with transparent Sampled / Paged controls, individual pixel toggles, legend, and hover highlight.
 */

(function () {
  "use strict";

  const PIXEL_PALETTE = [
    "#0F766E", "#EA580C", "#2563EB", "#7C3AED", "#059669",
    "#D97706", "#DB2777", "#0891B2", "#4F46E5", "#65A30D",
    "#DC2626", "#0284C7", "#9333EA", "#CA8A04", "#0D9488",
  ];

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmt(v, d) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "NoData";
    return d != null ? Number(v).toFixed(d) : String(v);
  }

  function getThemeColors() {
    const dark = document.documentElement.getAttribute("data-theme") === "dark";
    return {
      dark,
      text: dark ? "#E2E8F0" : "#334155",
      grid: dark ? "rgba(148, 163, 184, 0.16)" : "rgba(15, 23, 42, 0.08)",
      tooltipBg: dark ? "#0F172A" : "#FFFFFF",
      tooltipText: dark ? "#F8FAFC" : "#0F172A",
      tooltipBorder: dark ? "#334155" : "#CBD5E1",
      meanLine: dark ? "#2DD4BF" : "#0F766E",
      minmaxFill: dark ? "rgba(45, 212, 191, 0.12)" : "rgba(15, 118, 110, 0.10)",
      iqrFill: dark ? "rgba(56, 189, 248, 0.22)" : "rgba(37, 99, 235, 0.16)",
    };
  }

  function renderPixelMarkerOnLayerGroup(group, px, accentColor) {
    if (!group || !px || typeof L === "undefined") return;
    const col = accentColor || "#0F766E";
    if (Array.isArray(px.cell_bounds_wgs84) && px.cell_bounds_wgs84.length === 2) {
      L.rectangle(px.cell_bounds_wgs84, {
        color: col,
        weight: 2,
        fillColor: col,
        fillOpacity: 0.22,
        interactive: false,
      }).addTo(group);
    }
    if (px.lat != null && px.lon != null) {
      const icon = L.divIcon({
        className: "pixel-id-map-marker",
        html: `<span class="pixel-id-pill" style="border-color:${esc(col)}">#${esc(px.pixel_id)}</span>`,
        iconSize: [34, 20],
        iconAnchor: [17, 10],
      });
      L.marker([px.lat, px.lon], { icon, interactive: false }).addTo(group);
    }
  }

  function buildAllPixelsChart(canvasEl, payload, existingChart) {
    if (existingChart && typeof existingChart.destroy === "function") {
      existingChart.destroy();
    }
    if (!canvasEl || typeof Chart === "undefined" || !payload) return null;
    const tc = getThemeColors();
    const env = Array.isArray(payload.aggregate_envelope) ? payload.aggregate_envelope : [];
    const labels = payload.labels || env.map((r) => r.start_date);
    const lines = Array.isArray(payload.pixel_lines) ? payload.pixel_lines : [];

    const datasets = [
      {
        label: `All ${payload.total_valid_pixels} Valid Pixels — Max`,
        data: env.map((r) => r.max),
        borderColor: "rgba(148,163,184,0.45)",
        backgroundColor: tc.minmaxFill,
        borderWidth: 1,
        borderDash: [4, 4],
        pointRadius: 0,
        fill: false,
        tension: 0.2,
      },
      {
        label: `All ${payload.total_valid_pixels} Valid Pixels — Min (Min–Max Band)`,
        data: env.map((r) => r.min),
        borderColor: "rgba(148,163,184,0.45)",
        backgroundColor: tc.minmaxFill,
        borderWidth: 1,
        borderDash: [4, 4],
        pointRadius: 0,
        fill: "-1",
        tension: 0.2,
      },
      {
        label: `IQR p75 (All ${payload.total_valid_pixels} px)`,
        data: env.map((r) => r.p75),
        borderColor: "rgba(37,99,235,0.4)",
        backgroundColor: tc.iqrFill,
        borderWidth: 1,
        pointRadius: 0,
        fill: false,
        tension: 0.2,
      },
      {
        label: `IQR p25 (p25–p75 Band)`,
        data: env.map((r) => r.p25),
        borderColor: "rgba(37,99,235,0.4)",
        backgroundColor: tc.iqrFill,
        borderWidth: 1,
        pointRadius: 0,
        fill: "-1",
        tension: 0.2,
      },
      {
        label: `Field Mean (All ${payload.total_valid_pixels} Valid Pixels)`,
        data: env.map((r) => r.mean),
        borderColor: tc.meanLine,
        backgroundColor: tc.meanLine,
        borderWidth: 2.8,
        pointRadius: 2.5,
        fill: false,
        tension: 0.2,
      },
    ];

    lines.forEach((ln, idx) => {
      const color = PIXEL_PALETTE[idx % PIXEL_PALETTE.length];
      datasets.push({
        label: ln.label || `Pixel #${ln.pixel_id}`,
        data: ln.values || [],
        borderColor: color,
        backgroundColor: color,
        borderWidth: 1.35,
        hoverBorderWidth: 3.2,
        pointRadius: 1.5,
        pointHoverRadius: 5,
        fill: false,
        tension: 0.2,
        hidden: false,
      });
    });

    return new Chart(canvasEl.getContext("2d"), {
      type: "line",
      data: { labels, datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: "nearest", intersect: false },
        plugins: {
          legend: {
            display: true,
            position: "bottom",
            labels: { boxWidth: 10, color: tc.text, font: { family: "Inter", size: 10 } },
          },
          tooltip: {
            backgroundColor: tc.tooltipBg,
            titleColor: tc.tooltipText,
            bodyColor: tc.tooltipText,
            borderColor: tc.tooltipBorder,
            borderWidth: 1,
          },
        },
        scales: {
          x: { ticks: { maxTicksLimit: 8, color: tc.text, font: { family: "JetBrains Mono", size: 10 } }, grid: { color: tc.grid } },
          y: {
            title: { display: Boolean(payload.unit), text: payload.unit || "", color: tc.text, font: { family: "Inter", size: 11 } },
            ticks: { color: tc.text, font: { family: "JetBrains Mono", size: 10 } },
            grid: { color: tc.grid },
          },
        },
      },
    });
  }

  function buildPixelCompareChart(canvasEl, payload, existingChart) {
    if (existingChart && typeof existingChart.destroy === "function") {
      existingChart.destroy();
    }
    if (!canvasEl || typeof Chart === "undefined" || !payload || !Array.isArray(payload.pixels) || !payload.pixels.length) {
      return null;
    }
    const tc = getThemeColors();
    const firstTs = payload.pixels[0].timeseries || [];
    const labels = firstTs.map((t) => t.start_date);
    const datasets = payload.pixels.map((px, idx) => {
      const col = PIXEL_PALETTE[idx % PIXEL_PALETTE.length];
      return {
        label: `${px.label} (${payload.variable || ""})`,
        data: (px.timeseries || []).map((t) => t.value),
        borderColor: col,
        backgroundColor: col,
        borderWidth: 2.2,
        pointRadius: 3,
        fill: false,
        tension: 0.25,
      };
    });
    // Include extra layers for single-pixel inspection if present
    if (payload.pixels.length === 1 && Array.isArray(payload.pixels[0].extra_layers)) {
      payload.pixels[0].extra_layers.forEach((ex, i) => {
        const col = PIXEL_PALETTE[(i + 2) % PIXEL_PALETTE.length];
        datasets.push({
          label: `${payload.pixels[0].label} — ${ex.variable} (${ex.unit || ""})`,
          data: (ex.timeseries || []).map((t) => t.value),
          borderColor: col,
          backgroundColor: col,
          borderDash: [5, 3],
          borderWidth: 1.8,
          pointRadius: 2.5,
          fill: false,
          tension: 0.25,
        });
      });
    }

    return new Chart(canvasEl.getContext("2d"), {
      type: "line",
      data: { labels, datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { display: true, labels: { boxWidth: 10, color: tc.text, font: { family: "Inter", size: 11 } } },
          tooltip: {
            backgroundColor: tc.tooltipBg,
            titleColor: tc.tooltipText,
            bodyColor: tc.tooltipText,
            borderColor: tc.tooltipBorder,
            borderWidth: 1,
          },
        },
        scales: {
          x: { ticks: { maxTicksLimit: 8, color: tc.text, font: { family: "JetBrains Mono", size: 10 } }, grid: { color: tc.grid } },
          y: {
            title: { display: Boolean(payload.unit), text: payload.unit || "", color: tc.text, font: { family: "Inter", size: 11 } },
            ticks: { color: tc.text, font: { family: "JetBrains Mono", size: 10 } },
            grid: { color: tc.grid },
          },
        },
      },
    });
  }

  function renderPixelDetailHtml(payload, opts) {
    if (!payload || !Array.isArray(payload.pixels) || !payload.pixels.length) {
      return '<div class="layers-empty">Click any pixel inside the study area or pick a pixel # to inspect.</div>';
    }
    const focusStat = (opts && opts.focusStat) || "all";
    const u = payload.raw_unit || payload.unit || "";
    const cu = payload.cumulative_unit || u;
    const periodStart = (payload.actual_period && payload.actual_period.start) || "";
    const periodEnd = (payload.actual_period && payload.actual_period.end) || "";
    const isWholePeriod = !payload.month_filter;

    return payload.pixels
      .map((px) => {
        const st = px.stats || {};
        const drStart = (st.date_range && st.date_range.start) || periodStart;
        const drEnd = (st.date_range && st.date_range.end) || periodEnd;
        const rangeLabel = drStart && drEnd ? `${drStart} → ${drEnd}` : "selected range";
        const scopeTitle = isWholePeriod
          ? `Whole selected period (${rangeLabel}, not split by month or dekad)`
          : `Filtered period: ${payload.month_filter} (${rangeLabel})`;

        const focusBannerMap = {
          mean: `Mean / Average over whole selected period (${rangeLabel}): <strong>${esc(fmt(st.mean, 3))} ${esc(u)}</strong>`,
          min: `Minimum over whole selected period (${rangeLabel}): <strong>${esc(fmt(st.min, 3))} ${esc(u)}</strong>`,
          max: `Maximum over whole selected period (${rangeLabel}): <strong>${esc(fmt(st.max, 3))} ${esc(u)}</strong>`,
          cumulative_total: `Unit-correct cumulative total (${esc(st.cumulative_total_label || cu)}) over ${rangeLabel}: <strong>${esc(fmt(st.cumulative_total, 2))} ${esc(cu)}</strong>`,
          sum: `Simple sum of stored values (${esc(st.sum_raw_label || u)}) over ${rangeLabel}: <strong>${esc(fmt(st.sum_raw_values, 3))} ${esc(u)}</strong>`,
        };
        const focusBannerHtml =
          focusStat !== "all" && focusBannerMap[focusStat]
            ? `<div class="fv-sampling-banner" style="margin:6px 0">${focusBannerMap[focusStat]} · ${esc(px.label)} · ${esc(st.valid_timesteps)}/${esc(st.total_timesteps)} valid time steps (${esc(st.nodata_timesteps)} NoData excluded).</div>`
            : "";

        const rowsHtml = (px.timeseries || [])
          .map(
            (t) => `
          <tr>
            <td class="mono">${esc(t.start_date)}</td>
            <td class="mono">${t.is_nodata ? '<span class="nodata-tag">NoData</span>' : esc(fmt(t.value, 3))}</td>
            <td class="mono">${t.dekad_total != null ? esc(fmt(t.dekad_total, 2)) : "—"}</td>
            <td class="mono">${t.delta_prev != null ? (t.delta_prev >= 0 ? "+" : "") + esc(fmt(t.delta_prev, 3)) : "—"}</td>
          </tr>`
          )
          .join("");

        const extraHtml =
          Array.isArray(px.extra_layers) && px.extra_layers.length
            ? `<div class="px-extra-layers">
                <div class="px-section-label">Other Loaded Layers at ${esc(px.label)}</div>
                ${px.extra_layers
                  .map(
                    (ex) => `<div class="px-extra-row mono"><strong>${esc(ex.variable)}</strong>: mean ${esc(fmt(ex.stats?.mean, 3))} ${esc(ex.unit)} · cum ${esc(fmt(ex.stats?.cumulative_total, 2))} ${esc(ex.cumulative_unit)} (valid ${esc(ex.stats?.valid_timesteps)}/${esc(ex.stats?.total_timesteps)})</div>`
                  )
                  .join("")}
              </div>`
            : "";

        return `
          <div class="px-card" data-pixel-id="${esc(px.pixel_id)}">
            <div class="px-card-head">
              <div>
                <span class="pixel-id-badge mono">${esc(px.label)}</span>
                <span class="px-coords mono">r${esc(px.row)}, c${esc(px.col)} · ${esc(Number(px.lat).toFixed(5))}°N, ${esc(Number(px.lon).toFixed(5))}°E</span>
              </div>
              <span class="badge badge-derived">DERIVED STATS</span>
            </div>
            <div class="px-scope-line mono">${esc(scopeTitle)}</div>
            ${focusBannerHtml}
            <div class="px-kpi-grid px-kpi-grid-5">
              <div class="kpi-card${focusStat === "mean" ? " kpi-card-focus" : ""}"><div class="kpi-label">Mean / Average</div><div class="kpi-value">${esc(fmt(st.mean, 3))}</div><div class="kpi-unit">${esc(u)}</div></div>
              <div class="kpi-card${focusStat === "min" ? " kpi-card-focus" : ""}"><div class="kpi-label">Minimum</div><div class="kpi-value">${esc(fmt(st.min, 3))}</div><div class="kpi-unit">${esc(u)}</div></div>
              <div class="kpi-card${focusStat === "max" ? " kpi-card-focus" : ""}"><div class="kpi-label">Maximum</div><div class="kpi-value">${esc(fmt(st.max, 3))}</div><div class="kpi-unit">${esc(u)}</div></div>
              <div class="kpi-card${focusStat === "cumulative_total" ? " kpi-card-focus" : ""}"><div class="kpi-label">Cum. Total (unit-correct)</div><div class="kpi-value">${esc(fmt(st.cumulative_total, 2))}</div><div class="kpi-unit">${esc(cu)} (rate × days)</div></div>
              <div class="kpi-card${focusStat === "sum" ? " kpi-card-focus" : ""}"><div class="kpi-label">Simple Sum (stored)</div><div class="kpi-value">${esc(fmt(st.sum_raw_values, 3))}</div><div class="kpi-unit">${esc(u)} (raw sum)</div></div>
            </div>
            <div class="px-meta-line mono">
              Valid steps: <strong>${esc(st.valid_timesteps)}/${esc(st.total_timesteps)}</strong> (${esc(st.valid_days ?? 0)} days) · NoData excluded: <strong>${esc(st.nodata_timesteps)}</strong> · Change (1st→last): ${st.first_to_last_change != null ? (st.first_to_last_change >= 0 ? "+" : "") + esc(fmt(st.first_to_last_change, 3)) : "—"}
            </div>
            ${extraHtml}
            <div class="px-table-wrap">
              <table class="px-table">
                <thead><tr><th>Date</th><th>Value (${esc(u)})</th><th>Step Total (${esc(cu)})</th><th>Δ Prev</th></tr></thead>
                <tbody>${rowsHtml}</tbody>
              </table>
            </div>
          </div>`;
      })
      .join("");
  }

  window.WaPORPixelInspector = {
    PIXEL_PALETTE,
    renderPixelMarkerOnLayerGroup,
    buildAllPixelsChart,
    buildPixelCompareChart,
    renderPixelDetailHtml,
  };
})();
