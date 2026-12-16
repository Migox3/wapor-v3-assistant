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

  function renderEvidenceBadge(evidenceType) {
    const raw = String(evidenceType || "").trim();
    const low = raw.toLowerCase();
    if (low.includes("fao") || low.includes("reference")) {
      return '<span class="evidence-badge evidence-fao" data-evidence-type="FAO reference">FAO reference</span>';
    }
    if (low.includes("wapor") || low.includes("observation") || low === "raw") {
      return '<span class="evidence-badge evidence-wapor" data-evidence-type="WaPOR observation">WaPOR observation</span>';
    }
    return '<span class="evidence-badge evidence-derived" data-evidence-type="Derived signal">Derived signal</span>';
  }

  function formatEvidenceTagsHtml(escapedHtml) {
    return String(escapedHtml || "")
      .replace(/\[FAO reference\]/g, renderEvidenceBadge("FAO reference"))
      .replace(/\[WaPOR observation\]/g, renderEvidenceBadge("WaPOR observation"))
      .replace(/\[Derived signal\]/g, renderEvidenceBadge("Derived signal"));
  }

  function renderPixelMarkerOnLayerGroup(group, px, accentColor, opts) {
    if (!group || !px || typeof L === "undefined") return;
    const col = accentColor || "#0F766E";
    const raised = !(opts && opts.raised === false);
    const pillText = (opts && opts.pillText) || `#${px.pixel_id}`;
    const pillClass = (opts && opts.pillClass) || "";
    if (Array.isArray(px.cell_bounds_wgs84) && px.cell_bounds_wgs84.length === 2) {
      // Visual-only raised 3D overlay centered strictly over original geographic cell bounds (never moves coordinates!)
      if (raised) {
        L.rectangle(px.cell_bounds_wgs84, {
          color: "#FFFFFF",
          weight: 4.2,
          opacity: 0.92,
          fillOpacity: 0,
          className: "pixel-selected-3d-rect",
          interactive: false,
        }).addTo(group);
      }
      L.rectangle(px.cell_bounds_wgs84, {
        color: raised ? "#0EA5E9" : col,
        weight: raised ? 2.6 : 2,
        fillColor: col,
        fillOpacity: raised ? 0.32 : 0.22,
        className: raised ? "pixel-selected-3d-rect" : "",
        interactive: false,
      }).addTo(group);
    }
    if (px.lat != null && px.lon != null) {
      const icon = L.divIcon({
        className: "pixel-id-map-marker",
        html: `<span class="pixel-id-pill ${raised ? "pixel-selected-3d-pill" : ""} ${esc(pillClass)}" style="border-color:${esc(col)}">${esc(pillText)}</span>`,
        iconSize: [pillText.length > 6 ? 120 : 38, 22],
        iconAnchor: [pillText.length > 6 ? 60 : 19, 11],
      });
      L.marker([px.lat, px.lon], { icon, interactive: false }).addTo(group);
    }
  }

  function renderNLQueryPixelsOnLayerGroup(group, payload) {
    if (!group || !payload || typeof L === "undefined") return;
    group.clearLayers();
    const matched = Array.isArray(payload.matched_pixels) ? payload.matched_pixels : [];
    const color = payload.highlight_color || (payload.query_kind === "range" ? "#F59E0B" : payload.query_kind === "lowest" ? "#DC2626" : "#059669");
    const isRange = payload.query_kind === "range";
    matched.forEach((px, idx) => {
      if (isRange) {
        if (Array.isArray(px.cell_bounds_wgs84) && px.cell_bounds_wgs84.length === 2) {
          L.rectangle(px.cell_bounds_wgs84, {
            color,
            weight: 2.2,
            fillColor: color,
            fillOpacity: 0.42,
            interactive: false,
          }).addTo(group);
        }
        if (matched.length <= 20 && px.lat != null && px.lon != null) {
          const icon = L.divIcon({
            className: "pixel-id-map-marker",
            html: `<span class="pixel-id-pill pixel-nl-range-pill">#${esc(px.pixel_id)}</span>`,
            iconSize: [38, 20],
            iconAnchor: [19, 10],
          });
          L.marker([px.lat, px.lon], { icon, interactive: false }).addTo(group);
        }
      } else {
        const tag = payload.query_kind === "lowest" ? "Low" : "High";
        renderPixelMarkerOnLayerGroup(group, px, color, {
          raised: true,
          pillText: `#${px.pixel_id} ${tag} (${px.value})`,
        });
      }
    });
  }

  function renderPixelVsFieldCardHtml(vsData) {
    if (!vsData || vsData.pixel_id == null) return "";
    const u = vsData.unit || "";
    const pxLabel = vsData.pixel_label || `Pixel #${vsData.pixel_id}`;
    const counts = vsData.counts || {};
    const absTxt = vsData.diff_from_mean_abs_display || (vsData.diff_from_mean_abs != null ? `${vsData.diff_from_mean_abs >= 0 ? "+" : ""}${vsData.diff_from_mean_abs} ${u}` : "N/A");
    const pctTxt =
      vsData.diff_from_mean_pct === "N/A"
        ? "N/A"
        : vsData.diff_from_mean_pct_display || (vsData.diff_from_mean_pct != null ? `${vsData.diff_from_mean_pct >= 0 ? "+" : ""}${vsData.diff_from_mean_pct}%` : "N/A");
    const rankLabel =
      vsData.pixel_status === "ranked"
        ? `Rank #${vsData.rank} of ${vsData.total_ranked} · ${vsData.rank_label || ""}${vsData.is_tied ? ` (Tied ×${vsData.tie_group_size})` : ""}`
        : `${vsData.pixel_status_label || "Excluded"} — ${vsData.pixel_exclusion_reason || "insufficient valid data"}`;

    return `
      <div class="px-vs-field-card" data-pixel-id="${esc(vsData.pixel_id)}">
        <div class="px-vs-head">
          <div>
            <div class="px-vs-title">${esc(pxLabel)} vs Field Statistics — ${esc(vsData.field_name)}</div>
            <div class="fv-status-line mono">${esc(vsData.variable)} · ${esc(vsData.metric_label)} · ${esc(vsData.scope_label)}</div>
          </div>
          <div class="fv-inline-bar">
            ${renderEvidenceBadge("Derived signal")}
            <span class="px-vs-rank-pill mono">${esc(rankLabel)}</span>
          </div>
        </div>
        <div class="px-vs-grid">
          <div class="kpi-card kpi-card-focus">
            <div class="kpi-label">Selected ${esc(pxLabel)}</div>
            <div class="kpi-value">${vsData.pixel_value != null ? esc(vsData.pixel_value) : "NoData"}</div>
            <div class="kpi-unit">${esc(u)}</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Field Mean</div>
            <div class="kpi-value">${vsData.field_mean != null ? esc(vsData.field_mean) : "—"}</div>
            <div class="kpi-unit">${esc(u)} (${esc(vsData.total_ranked ?? 0)} px)</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Highest Pixel</div>
            <div class="kpi-value">${vsData.field_highest != null ? esc(vsData.field_highest) : "—"}</div>
            <div class="kpi-unit">${esc(u)} (${(vsData.field_highest_pixel_ids || []).map((id) => "#" + id).join(", ") || "—"})</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">Lowest Pixel</div>
            <div class="kpi-value">${vsData.field_lowest != null ? esc(vsData.field_lowest) : "—"}</div>
            <div class="kpi-unit">${esc(u)} (${(vsData.field_lowest_pixel_ids || []).map((id) => "#" + id).join(", ") || "—"})</div>
          </div>
        </div>
        <div class="px-vs-diff-row mono">
          <span><strong>Diff vs Field Mean:</strong> ${esc(absTxt)}</span>
          <span><strong>Percent Diff:</strong> <span class="px-vs-pct">${esc(pctTxt)}</span></span>
          <span>${esc(counts.excluded_total_count ?? 0)} NoData/insufficient excl.</span>
        </div>
      </div>
    `;
  }

  function renderCropPhenologyCardHtml(res, opts) {
    if (!res) return "";
    const pheno = res.phenology || {};
    const saeti = res.seasonal_aeti || {};
    const cal = res.crop_calendar || {};
    const sug = res.crop_suggestion || {};
    const kcRet = res.kc_ret_consistency_check || null;
    const confirmed = (opts && opts.confirmedCrop) || res.confirmed_crop || null;
    const cardUid = (opts && opts.cardUid) || `crop_${Math.random().toString(36).slice(2, 8)}`;

    const confirmedHtml = confirmed
      ? `<div class="crop-confirmed-pill" data-crop-confirmed="true">Confirmed: ${esc(confirmed.display_label)}</div>`
      : "";

    const phenoBody = pheno.has_signal
      ? `<div class="mono">Green-up: <strong>${esc(pheno.green_up_start_dekad?.start_date)}</strong> · Peak: <strong>${esc(pheno.peak_dekad?.start_date)}</strong> · Senescence: <strong>${esc(pheno.senescence_dekad?.start_date)}</strong> · Observed length: <strong>~${esc(pheno.observed_season_length_days)} days</strong> (coverage ${esc(pheno.coverage_pct)}%, ${esc(pheno.valid_dekads)}/${esc(pheno.total_dekads)} dekads)</div>`
      : `<div class="mono">No complete green-up/senescence cycle derived (${esc(pheno.valid_dekads ?? 0)}/${esc(pheno.total_dekads ?? 0)} valid dekads, coverage ${esc(pheno.coverage_pct ?? 0)}%).</div>`;

    const aetiTag = saeti.is_partial_season
      ? `<span class="nodata-tag">Partial-season sum (no full-season total)</span>`
      : `<span class="compare-flag-high">Full-window coverage</span>`;

    const kcRetHtml = kcRet
      ? `<div class="crop-section-box">
          <div class="fv-inline-bar">
            <strong>Optional Consistency Check (off by default · never used for crop classification)</strong>
            ${renderEvidenceBadge("Derived signal")}
            ${renderEvidenceBadge("FAO reference")}
          </div>
          <div class="fv-status-line">${esc(kcRet.label)}</div>
          <div class="kc-ret-compare-grid">
            <div class="kc-ret-box">
              <div class="fv-inline-bar">${renderEvidenceBadge("WaPOR observation")} <strong>Observed Seasonal AETI</strong></div>
              <div class="compare-avg-value mono">${esc(saeti.display_label || "—")}</div>
              <div class="fv-status-line">Actual ET + interception (raw ${esc((res.source_variables || [])[1] || "L3-AETI-D")})</div>
            </div>
            <div class="kc-ret-box">
              <div class="fv-inline-bar">${renderEvidenceBadge("Derived signal")} <strong>Reference Requirement (Kc × RET)</strong></div>
              <div class="compare-avg-value mono">${kcRet.estimated_requirement_mm != null ? `${esc(kcRet.estimated_requirement_mm)} mm` : "—"} (${esc(kcRet.covered_days)}/${esc(kcRet.season_total_days)} d)</div>
              <div class="fv-status-line">${esc(kcRet.crop_name)} · FAO-56 Kc (${esc(kcRet.kc_used?.kc_ini)}/${esc(kcRet.kc_used?.kc_mid)}/${esc(kcRet.kc_used?.kc_end)}) × raw L1-RET-D</div>
            </div>
          </div>
          <div class="crop-citation-line">${esc(kcRet.side_by_side_note || "")}</div>
        </div>`
      : "";

    let suggestHtml = "";
    if (sug.ranking_skipped) {
      suggestHtml = `
        <div class="crop-section-box">
          <div class="fv-inline-bar"><strong>Crop Confirmation</strong> ${renderEvidenceBadge("Derived signal")}</div>
          <div class="fv-status-line"><strong>Ranking skipped:</strong> ${esc(sug.skip_reason || "Inadequate coverage or regional reference support.")}</div>
          <div><strong>${esc(sug.question || "Please confirm what crop is planted in this field:")}</strong></div>
        </div>`;
    } else {
      const candsHtml = (sug.candidates || [])
        .map(
          (c) => `
          <div class="crop-candidate-row">
            <div class="fv-inline-bar">
              <strong>Rank #${esc(c.rank)}: ${esc(c.crop_name)}</strong>
              ${c.is_tied ? `<span class="compare-tie-pill">Tied ×${esc(c.tie_group_size)}</span>` : ""}
              ${renderEvidenceBadge("Derived signal")}
              ${renderEvidenceBadge("FAO reference")}
            </div>
            <div class="fv-conv-text">${formatEvidenceTagsHtml(esc(c.reason))}</div>
            <div class="crop-citation-line">Qualifier: ${esc(c.matched_region)}, ${esc(c.matched_planting_period)} (${esc(c.reference_total_days)} days) · <a href="${esc(c.source?.url || "https://www.fao.org/4/x0490e/x0490e0b.htm")}" target="_blank" rel="noopener">${esc(c.source?.title || "FAO-56 Table 11")}</a></div>
          </div>`
        )
        .join("");
      suggestHtml = `
        <div class="crop-section-box">
          <div class="fv-inline-bar"><strong>Candidate Crops (Evidence-Based — Confirm Below)</strong> ${renderEvidenceBadge("Derived signal")}</div>
          ${candsHtml}
          <div style="margin-top:4px"><strong>${esc(sug.question || "Does this look right?")}</strong></div>
        </div>`;
    }

    const candButtons = (sug.candidates || [])
      .map(
        (c) => `<button type="button" class="btn btn-primary btn-xs crop-confirm-btn" data-crop-status="confirmed" data-crop-id="${esc(c.crop_id)}" data-crop-name="${esc(c.crop_name)}">Confirm ${esc(c.crop_name)}</button>`
      )
      .join("");

    return `
      <div class="fv-card crop-phenology-card" id="${esc(cardUid)}">
        <div class="result-head">
          <div>
            <div class="result-title">Crop Phenology &amp; Confirmation — ${esc(res.field_name || "Selected Field")}</div>
            <div class="fv-status-line mono">${esc(res.actual_period?.start || "")} → ${esc(res.actual_period?.end || "")} · Sources: ${esc((res.source_variables || []).join(", "))}</div>
          </div>
          <div class="fv-inline-bar">
            ${renderEvidenceBadge("Derived signal")}
            ${confirmedHtml}
          </div>
        </div>

        <div class="crop-section-box">
          <div class="fv-inline-bar"><strong>Derived NPP Phenology</strong> ${renderEvidenceBadge("Derived signal")} ${renderEvidenceBadge("WaPOR observation")}</div>
          ${phenoBody}
        </div>

        <div class="crop-section-box">
          <div class="fv-inline-bar"><strong>Seasonal AETI Accumulation (overlap-day mm)</strong> ${renderEvidenceBadge("Derived signal")} ${aetiTag}</div>
          <div class="mono"><strong>${esc(saeti.display_label || "—")}</strong> · Valid dekads: ${esc(saeti.valid_dekads ?? 0)} · NoData gaps excluded: ${esc(saeti.nodata_dekads ?? 0)} (${esc(saeti.nodata_gap_days ?? 0)} days)</div>
          <div class="crop-citation-line">${esc(saeti.formula || "")}</div>
        </div>

        <div class="crop-section-box">
          <div class="fv-inline-bar"><strong>Crop Calendar Context</strong> ${renderEvidenceBadge("FAO reference")}</div>
          <div>${esc(cal.message || "Calendar context unavailable for this location.")}</div>
          <div class="crop-citation-line">Source: <a href="${esc((cal.source && cal.source.url) || "https://cropcalendar.apps.fao.org/home")}" target="_blank" rel="noopener">${esc(cal.label || "FAO GIEWS Crop Calendar")}</a></div>
        </div>

        ${kcRetHtml}
        ${suggestHtml}

        <div class="crop-confirm-actions" data-crop-actions="${esc(cardUid)}">
          ${candButtons}
          <input type="text" class="crop-other-input" placeholder="Other crop name..." aria-label="Other crop name" />
          <button type="button" class="btn btn-outline btn-xs crop-confirm-other-btn">Confirm Other Crop</button>
          <button type="button" class="btn btn-outline btn-xs crop-confirm-btn" data-crop-status="unknown" data-crop-id="" data-crop-name="unknown">Unknown</button>
        </div>
        <div class="fv-status-line mono crop-confirm-status"></div>
      </div>
    `;
  }

  function bindCropConfirmHandlers(rootEl, opts) {
    if (!rootEl) return;
    const fieldKey = (opts && opts.fieldKey) || "default_field";
    const fieldName = (opts && opts.fieldName) || "Selected Field";
    const areaId = (opts && opts.areaId) || null;
    const onConfirmed = opts && opts.onConfirmed;
    const statusEl = rootEl.querySelector(".crop-confirm-status");

    async function submitConfirm(status, cropId, cropName) {
      if (statusEl) statusEl.textContent = "Saving crop confirmation...";
      try {
        const resp = await fetch(`/fields/${encodeURIComponent(fieldKey)}/crop`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            confirmation_status: status,
            crop_id: cropId || null,
            crop_name: cropName || (status === "unknown" ? "unknown" : ""),
            area_id: areaId,
            field_name: fieldName,
          }),
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || "Could not save crop confirmation.");
        const saved = data.confirmed_crop;
        if (statusEl) {
          statusEl.innerHTML = `<span class="crop-confirmed-pill">Saved: ${esc(saved.display_label)}</span>`;
        }
        if (typeof onConfirmed === "function") onConfirmed(saved);
      } catch (err) {
        if (statusEl) statusEl.textContent = `Error: ${err.message}`;
      }
    }

    rootEl.querySelectorAll(".crop-confirm-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        submitConfirm(
          btn.getAttribute("data-crop-status") || "confirmed",
          btn.getAttribute("data-crop-id") || "",
          btn.getAttribute("data-crop-name") || ""
        );
      });
    });
    const otherBtn = rootEl.querySelector(".crop-confirm-other-btn");
    const otherInp = rootEl.querySelector(".crop-other-input");
    if (otherBtn && otherInp) {
      otherBtn.addEventListener("click", () => {
        const val = (otherInp.value || "").trim();
        if (!val) {
          if (statusEl) statusEl.textContent = "Please enter the crop name first, or click Unknown.";
          otherInp.focus();
          return;
        }
        submitConfirm("other", null, val);
      });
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
              <div class="fv-inline-bar">
                ${renderEvidenceBadge("WaPOR observation")}
                ${renderEvidenceBadge("Derived signal")}
              </div>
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
    renderEvidenceBadge,
    formatEvidenceTagsHtml,
    renderPixelMarkerOnLayerGroup,
    renderNLQueryPixelsOnLayerGroup,
    renderPixelVsFieldCardHtml,
    renderCropPhenologyCardHtml,
    bindCropConfirmHandlers,
    buildAllPixelsChart,
    buildPixelCompareChart,
    renderPixelDetailHtml,
  };
})();
