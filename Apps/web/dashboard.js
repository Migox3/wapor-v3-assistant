/* WaPOR v3 Interactive Analytics Dashboard
 * Displays computed raw & derived FAO WaPOR v3 results with:
 *   - Multi-run session switcher + "All Runs Overview" summary
 *   - KPI overview cards (tabular monospace typography)
 *   - Interactive Chart Studio (Line / Bar / Area switcher, series toggles, PNG download)
 *   - Sortable, searchable/filterable data table + persistent weak-zones breakdown + CSV download
 *   - Raw-WaPOR-only provenance inspector & one-click GIS/Excel exports
 *   - Full Light & Dark Mode synchronization
 */

(function () {
  "use strict";

  const SERIES_COLORS = [
    "#0F766E",
    "#EA580C",
    "#2563EB",
    "#7C3AED",
    "#059669",
    "#D97706",
    "#DB2777",
    "#0891B2",
  ];

  const dashState = {
    entries: [], // most-recent-first array of normalized dashboard result objects
    activeId: null, // entry id or "__overview__"
    chartType: "line", // "line" | "bar" | "area"
    hiddenSeries: {}, // { [entryId]: Set<number> }
    tableSearch: "",
    sortColIdx: -1,
    sortAsc: true,
    chartInstance: null,
    isOpen: false,
    callbacks: {
      onQuickAction: null,
      onToggleTheme: null,
    },
  };

  function el(id) {
    return document.getElementById(id);
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtNum(val, decimals) {
    if (val === null || val === undefined || val === "" || Number.isNaN(Number(val))) return "—";
    const n = Number(val);
    return decimals != null ? n.toFixed(decimals) : String(n);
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
      bgCanvas: dark ? "#111827" : "#FFFFFF",
    };
  }

  function updateCountBadge() {
    const badge = el("dashboardCountBadge");
    if (badge) {
      badge.textContent = String(dashState.entries.length);
      badge.classList.toggle("has-items", dashState.entries.length > 0);
    }
  }

  // ---------- Result Normalization (Single Job & Multi-Area Batch) ----------
  function buildSingleEntry(payload) {
    const { jobId, jobType, title, areaName, statusData, res, exportsMap, kpis } = payload;
    const meta = (statusData && statusData.metadata) || {};
    const isDerived = Boolean(meta.is_derived ?? (res && res.is_derived));
    const sourceVariables = meta.source_variables || (res && res.source_variables) || [];
    const formula = meta.formula || (res && res.formula) || "";
    const unit = meta.unit || (res && res.unit) || "";
    const period =
      meta.period_start && meta.period_end ? `${meta.period_start} → ${meta.period_end}` : "Catalog / Instant";

    let chart = null;
    let table = { columns: [], rows: [] };
    let weakZonesTable = null;
    let defaultChartType = "line";

    if (jobType === "timeseries" && res && Array.isArray(res.data)) {
      const rows = res.data.map((r) => [
        r.start_date || "",
        r.end_date || "",
        r.days != null ? Number(r.days) : null,
        r.value != null ? Number(Number(r.value).toFixed(4)) : null,
        r.dekad_total != null ? Number(Number(r.dekad_total).toFixed(2)) : null,
        res.variable || "",
        res.unit || "",
      ]);
      table = {
        columns: ["Start Date", "End Date", "Days", "Value", "Dekad Total", "Variable", "Unit"],
        rows,
      };
      if (res.data.length > 0) {
        chart = {
          title: `${res.variable || title} Time Series`,
          unit: res.unit || "",
          labels: res.data.map((r) => r.start_date),
          datasets: [
            {
              label: `${res.variable || "Value"} (${res.unit || ""})`,
              data: res.data.map((r) => (typeof r.value === "number" ? r.value : null)),
              color: SERIES_COLORS[0],
            },
          ],
        };
      }
    } else if (jobType === "area_summary" && res) {
      const breakdown = Array.isArray(res.dekad_breakdown) ? res.dekad_breakdown : [];
      if (breakdown.length > 0) {
        table = {
          columns: ["Start Date", "End Date", "Days", "Mean Rate", "Dekad Total", "Min", "Max"],
          rows: breakdown.map((d) => [
            d.start_date || "",
            d.end_date || "",
            d.days != null ? Number(d.days) : null,
            d.mean != null ? Number(Number(d.mean).toFixed(3)) : null,
            d.dekad_total != null ? Number(Number(d.dekad_total).toFixed(2)) : null,
            d.min != null ? Number(Number(d.min).toFixed(3)) : null,
            d.max != null ? Number(Number(d.max).toFixed(3)) : null,
          ]),
        };
        chart = {
          title: `${res.variable || "Area Summary"} Dekad Breakdown`,
          unit: res.unit || "",
          labels: breakdown.map((d) => d.start_date),
          datasets: [
            {
              label: `Mean Rate (${res.unit || ""})`,
              data: breakdown.map((d) => (typeof d.mean === "number" ? d.mean : null)),
              color: SERIES_COLORS[0],
            },
            {
              label: `Max Pixel (${res.unit || ""})`,
              data: breakdown.map((d) => (typeof d.max === "number" ? d.max : null)),
              color: SERIES_COLORS[1],
            },
          ],
        };
      } else if (res.summary) {
        const s = res.summary;
        const ct = res.period_cumulative_total || {};
        table = {
          columns: ["Metric", "Value", "Unit"],
          rows: [
            ["Period Mean", s.mean != null ? Number(Number(s.mean).toFixed(4)) : null, res.unit || ""],
            ["Minimum", s.min != null ? Number(Number(s.min).toFixed(4)) : null, res.unit || ""],
            ["Maximum", s.max != null ? Number(Number(s.max).toFixed(4)) : null, res.unit || ""],
            ["Std Dev", s.std != null ? Number(Number(s.std).toFixed(4)) : null, res.unit || ""],
            ["Cumulative Total", ct.value != null ? Number(Number(ct.value).toFixed(2)) : null, ct.unit || ""],
          ],
        };
      }
    } else if ((jobType === "derived" || jobType === "custom_formula") && res && Array.isArray(res.timeseries)) {
      // Collect raw input variable keys from first row's `inputs` object (or numerator/denominator)
      const firstRow = res.timeseries[0] || {};
      const inputKeys =
        firstRow.inputs && typeof firstRow.inputs === "object"
          ? Object.keys(firstRow.inputs)
          : [
              ...(firstRow.numerator_value !== undefined ? [res.numerator_variable || "Numerator"] : []),
              ...(firstRow.denominator_value !== undefined ? [res.denominator_variable || "Denominator"] : []),
            ];

      const cols = ["Start Date", "End Date", `Derived (${unit || "val"})`, ...inputKeys];
      const rows = res.timeseries.map((r) => {
        const dVal = r.derived_value !== undefined ? r.derived_value : r.value;
        const rawVals =
          r.inputs && typeof r.inputs === "object"
            ? inputKeys.map((k) => (r.inputs[k] != null ? Number(Number(r.inputs[k]).toFixed(4)) : null))
            : [
                ...(r.numerator_value !== undefined ? [Number(Number(r.numerator_value).toFixed(4))] : []),
                ...(r.denominator_value !== undefined ? [Number(Number(r.denominator_value).toFixed(4))] : []),
              ];
        return [
          r.start_date || "",
          r.end_date || "",
          dVal != null ? Number(Number(dVal).toFixed(4)) : null,
          ...rawVals,
        ];
      });
      table = { columns: cols, rows };

      const datasets = [
        {
          label: `${res.formula || res.indicator_id || "Derived"} (${unit})`,
          data: res.timeseries.map((r) => {
            const v = r.derived_value !== undefined ? r.derived_value : r.value;
            return typeof v === "number" ? v : null;
          }),
          color: SERIES_COLORS[0],
        },
      ];
      // Add raw inputs as toggleable companion series so users can compare raw vs derived
      inputKeys.forEach((k, i) => {
        datasets.push({
          label: `Raw Input: ${k}`,
          data: res.timeseries.map((r) => {
            if (r.inputs && typeof r.inputs === "object") {
              return typeof r.inputs[k] === "number" ? r.inputs[k] : null;
            }
            if (i === 0 && typeof r.numerator_value === "number") return r.numerator_value;
            if (i === 1 && typeof r.denominator_value === "number") return r.denominator_value;
            return null;
          }),
          color: SERIES_COLORS[(i + 1) % SERIES_COLORS.length],
          initiallyHidden: true,
        });
      });
      chart = {
        title: `${res.name || res.formula || title}`,
        unit,
        labels: res.timeseries.map((r) => r.start_date),
        datasets,
      };
    } else if (jobType === "weakpoints" && res && res.indicators) {
      const indKeys = Object.keys(res.indicators);
      const unifRows = [];
      const zoneRows = [];
      const firstInd = res.indicators[indKeys[0]] || {};
      const firstUnif = firstInd.uniformity || [];

      indKeys.forEach((ik) => {
        const ind = res.indicators[ik] || {};
        (ind.uniformity || []).forEach((u) => {
          unifRows.push([
            ik,
            u.start_date || "",
            u.end_date || "",
            u.mean != null ? Number(Number(u.mean).toFixed(3)) : null,
            u.std != null ? Number(Number(u.std).toFixed(3)) : null,
            u.cv != null ? Number(Number(u.cv).toFixed(3)) : null,
            u.cu_pct != null ? Number(Number(u.cu_pct).toFixed(2)) : null,
            u.du_lq_pct != null ? Number(Number(u.du_lq_pct).toFixed(2)) : null,
            u.valid_pixel_count != null ? Number(u.valid_pixel_count) : null,
          ]);
        });
        const pZones = ind.persistent_zones || ind.persistent_weak_zones || [];
        pZones.forEach((z, idx) => {
          const consec = z.consecutive_dekad_count ?? z.consecutive_dekads;
          zoneRows.push([
            z.persistent_zone_id != null ? `Z${z.persistent_zone_id}` : z.zone_id || `Z${idx + 1}`,
            ik,
            z.area_ha != null ? Number(Number(z.area_ha).toFixed(2)) : null,
            z.pixel_count != null ? Number(z.pixel_count) : null,
            z.mean_value != null ? Number(Number(z.mean_value).toFixed(3)) : null,
            z.mean_z_score != null ? Number(Number(z.mean_z_score).toFixed(2)) : null,
            consec != null ? Number(consec) : null,
            `${z.start_date || ""} → ${z.end_date || ""}`,
          ]);
        });
      });

      table = {
        columns: ["Indicator", "Start Date", "End Date", "Mean", "Std Dev", "CV", "CU (%)", "DUlq (%)", "Valid Pixels"],
        rows: unifRows,
      };
      if (zoneRows.length > 0) {
        weakZonesTable = {
          columns: ["Zone", "Indicator", "Area (ha)", "Pixels", "Mean Val", "Mean Z", "Consec. Dekads", "Persistence Window"],
          rows: zoneRows,
        };
      }
      if (firstUnif.length > 0) {
        chart = {
          title: `${indKeys[0]} Spatial Uniformity Over Time`,
          unit: "%",
          labels: firstUnif.map((u) => u.start_date),
          datasets: [
            {
              label: `${indKeys[0]} Christiansen CU (%)`,
              data: firstUnif.map((u) => (typeof u.cu_pct === "number" ? u.cu_pct : null)),
              color: SERIES_COLORS[0],
            },
            {
              label: `${indKeys[0]} Low-Quarter DUlq (%)`,
              data: firstUnif.map((u) => (typeof u.du_lq_pct === "number" ? u.du_lq_pct : null)),
              color: SERIES_COLORS[1],
            },
          ],
        };
      }
    } else if (jobType === "raster_stats" && res) {
      const pseries = Array.isArray(res.period_series) ? res.period_series : [];
      table = {
        columns: [
          "Period",
          "Days",
          "Valid Pixels",
          "NoData",
          `Min (${res.raw_unit || ""})`,
          `Mean (${res.raw_unit || ""})`,
          `Max (${res.raw_unit || ""})`,
          `Cum. Total (${res.cumulative_unit || ""})`,
        ],
        rows: pseries.map((r) => [
          r.period_label || r.start_date || "",
          r.number_of_days != null ? Number(r.number_of_days) : null,
          r.valid_pixel_count != null ? Number(r.valid_pixel_count) : null,
          r.nodata_pixel_count != null ? Number(r.nodata_pixel_count) : null,
          r.min != null ? Number(Number(r.min).toFixed(3)) : null,
          r.mean != null ? Number(Number(r.mean).toFixed(3)) : null,
          r.max != null ? Number(Number(r.max).toFixed(3)) : null,
          r.cumulative_total != null ? Number(Number(r.cumulative_total).toFixed(2)) : null,
        ]),
      };
      if (pseries.length > 0) {
        chart = {
          title: `${res.variable || ""} ${res.stat || ""} (${res.mode || ""})`,
          unit: res.raw_unit || res.unit || "",
          labels: pseries.map((r) => r.start_date || r.bucket_key || r.period_label),
          datasets: [
            { label: `Mean (${res.raw_unit || ""})`, data: pseries.map((r) => r.mean), color: SERIES_COLORS[0] },
            { label: `Max (${res.raw_unit || ""})`, data: pseries.map((r) => r.max), color: SERIES_COLORS[1] },
            { label: `Min (${res.raw_unit || ""})`, data: pseries.map((r) => r.min), color: SERIES_COLORS[2] },
          ],
        };
      }
    } else if (jobType === "pixel_inspect" && res && Array.isArray(res.pixels) && res.pixels.length > 0) {
      const p0 = res.pixels[0];
      const rows = [];
      res.pixels.forEach((px) => {
        (px.timeseries || []).forEach((t) => {
          rows.push([
            px.label || `Pixel #${px.pixel_id}`,
            t.start_date || "",
            t.number_of_days != null ? Number(t.number_of_days) : null,
            t.value != null ? Number(Number(t.value).toFixed(4)) : null,
            t.dekad_total != null ? Number(Number(t.dekad_total).toFixed(2)) : null,
            t.delta_prev != null ? Number(Number(t.delta_prev).toFixed(4)) : null,
            t.is_nodata ? "NoData" : "Valid",
          ]);
        });
      });
      table = {
        columns: ["Pixel", "Start Date", "Days", `Value (${res.raw_unit || ""})`, `Step Total (${res.cumulative_unit || ""})`, "Δ Prev", "Status"],
        rows,
      };
      chart = {
        title: `Pixel Inspector — ${res.pixels.map((p) => p.label).join(" vs ")}`,
        unit: res.raw_unit || res.unit || "",
        labels: (p0.timeseries || []).map((t) => t.start_date),
        datasets: res.pixels.map((px, i) => ({
          label: `${px.label} (${res.variable || ""})`,
          data: (px.timeseries || []).map((t) => t.value),
          color: SERIES_COLORS[i % SERIES_COLORS.length],
        })),
      };
    } else if (jobType === "chart_all_pixels" && res && Array.isArray(res.aggregate_envelope)) {
      const env = res.aggregate_envelope;
      table = {
        columns: ["Date", "Valid Pixels", "NoData", "Min", "p25", "Mean", "Median", "p75", "Max"],
        rows: env.map((r) => [
          r.start_date || "",
          r.valid_pixel_count != null ? Number(r.valid_pixel_count) : null,
          r.nodata_pixel_count != null ? Number(r.nodata_pixel_count) : null,
          r.min, r.p25, r.mean, r.p50, r.p75, r.max,
        ]),
      };
      chart = {
        title: `All ${res.total_valid_pixels || 0} Valid Pixels (${res.variable || ""})`,
        unit: res.raw_unit || res.unit || "",
        labels: res.labels || env.map((r) => r.start_date),
        datasets: [
          { label: `Mean (All ${res.total_valid_pixels} px)`, data: env.map((r) => r.mean), color: SERIES_COLORS[0] },
          { label: "Max (All px)", data: env.map((r) => r.max), color: SERIES_COLORS[1] },
          { label: "Min (All px)", data: env.map((r) => r.min), color: SERIES_COLORS[2] },
          ...(res.pixel_lines || []).slice(0, 8).map((ln, idx) => ({
            label: ln.label,
            data: ln.values || [],
            color: SERIES_COLORS[(idx + 3) % SERIES_COLORS.length],
          })),
        ],
      };
    } else if (jobType === "growth_stages" && res && Array.isArray(res.phases)) {
      defaultChartType = "bar";
      table = {
        columns: ["Growth Phase", "Period", "Dekads", "Days", "AETI Total (mm)", "T Total (mm)", "T / AETI (%)", "Mean AETI (mm/d)"],
        rows: res.phases.map((p) => [
          p.phase_label || p.phase_id || "",
          `${p.start_date || ""} → ${p.end_date || ""}`,
          p.dekad_count != null ? Number(p.dekad_count) : null,
          p.total_days != null ? Number(p.total_days) : null,
          p.aeti_total_mm != null ? Number(Number(p.aeti_total_mm).toFixed(1)) : null,
          p.t_total_mm != null ? Number(Number(p.t_total_mm).toFixed(1)) : null,
          p.t_over_aeti_pct != null ? Number(Number(p.t_over_aeti_pct).toFixed(1)) : null,
          p.mean_aeti_mm_day != null ? Number(Number(p.mean_aeti_mm_day).toFixed(2)) : null,
        ]),
      };
      chart = {
        title: "Crop Growth Stages Water Consumption",
        unit: "mm",
        labels: res.phases.map((p) => p.phase_label || p.phase_id),
        datasets: [
          {
            label: "Phase AETI Total (mm)",
            data: res.phases.map((p) => (typeof p.aeti_total_mm === "number" ? p.aeti_total_mm : 0)),
            color: SERIES_COLORS[0],
          },
          {
            label: "Phase Transpiration T (mm)",
            data: res.phases.map((p) => (typeof p.t_total_mm === "number" ? p.t_total_mm : 0)),
            color: SERIES_COLORS[4],
          },
        ],
      };
    } else if (jobType === "list_variables" && res && Array.isArray(res.variables)) {
      table = {
        columns: ["Code", "Level", "Frequency", "Variable", "Unit"],
        rows: res.variables.map((v) => [v.code || "", v.level || "", v.frequency || "", v.long_name || v.name || "", v.unit || ""]),
      };
    } else if (jobType === "list_l3_regions" && res && Array.isArray(res.regions)) {
      table = {
        columns: ["Code", "Region Name", "Country / Area", "Resolution"],
        rows: res.regions.map((r) => [r.code || "", r.name || "", r.country || r.location || "", r.resolution || "20 m"]),
      };
    } else if (jobType === "recommend" && res && res.recommendation) {
      const r = res.recommendation;
      const direct = res.direct_variables || [];
      table = {
        columns: ["Variable Code", "Level", "Description", "Unit"],
        rows: direct.map((v) =>
          typeof v === "string"
            ? [v, r.recommended_level || "L3", "Direct raw WaPOR v3 variable", ""]
            : [v.code || "", v.level || "", v.long_name || v.description || "", v.unit || ""]
        ),
      };
    }

    const hasRaster =
      ["timeseries", "area_summary", "derived", "weakpoints", "growth_stages"].includes(jobType) ||
      (jobType === "custom_formula" && res && res.mode === "raster");

    const exportsObj = {
      geojson: (exportsMap && exportsMap.geojson) || `/jobs/${jobId}/result?format=geojson`,
      shapefile: (exportsMap && exportsMap.shapefile) || `/jobs/${jobId}/result?format=shapefile`,
      geotiff: hasRaster ? (exportsMap && exportsMap.geotiff) || `/jobs/${jobId}/result?format=geotiff` : null,
      xlsx: (exportsMap && exportsMap.xlsx) || `/jobs/${jobId}/result?format=xlsx`,
    };

    const hiddenSet = new Set();
    if (chart && chart.datasets) {
      chart.datasets.forEach((ds, idx) => {
        if (ds.initiallyHidden) hiddenSet.add(idx);
      });
    }

    return {
      id: `job_${jobId}`,
      kind: "single",
      jobId,
      jobType,
      title: title || jobType,
      areaLabel: areaName || "Selected Study Area",
      timestamp: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
      isDerived,
      sourceVariables,
      formula,
      unit,
      period,
      plainDefinition: (res && res.plain_definition) || (res && res.recommendation && (res.recommendation.level_rationale || res.recommendation.rationale)) || "",
      kpis: kpis || [],
      chart,
      defaultChartType,
      table,
      weakZonesTable,
      exports: exportsObj,
      hiddenInit: hiddenSet,
    };
  }

  function buildBatchEntry(payload) {
    const { batchState, areas, title } = payload;
    const meta = batchState.metadata || {};
    const isDerived = Boolean(meta.is_derived);
    const rows = batchState.comparison_rows || [];
    const combSeries = batchState.combined_series || [];
    const unit = meta.unit || (rows[0] && rows[0].unit) || "";
    const period =
      meta.period_start && meta.period_end ? `${meta.period_start} → ${meta.period_end}` : "Multi-Area Batch";

    const totalHa = rows.reduce((acc, r) => acc + (Number(r.area_ha) || 0), 0);
    const meanVals = rows.map((r) => r.val_mean).filter((v) => typeof v === "number");
    const avgAll = meanVals.length ? (meanVals.reduce((a, b) => a + b, 0) / meanVals.length).toFixed(2) : "—";

    const kpis = [
      { label: "Areas Analyzed", value: batchState.area_count, unit: `${batchState.completed_count} completed` },
      { label: "Total Footprint", value: totalHa.toFixed(1), unit: "ha" },
    ];
    if (batchState.job_type === "weakpoints") {
      const cus = rows.map((r) => r.cu_pct).filter((v) => typeof v === "number");
      const zonesSum = rows.reduce((acc, r) => acc + (Number(r.weak_zones) || 0), 0);
      kpis.push({
        label: "Mean CU",
        value: cus.length ? (cus.reduce((a, b) => a + b, 0) / cus.length).toFixed(1) : "—",
        unit: "%",
      });
      kpis.push({ label: "Total Weak Zones", value: zonesSum, unit: "persistent" });
    } else if (avgAll !== "—") {
      kpis.push({ label: "Cross-Area Mean", value: avgAll, unit });
    }

    const tableRows = rows.map((r) => [
      r.area_name || "",
      r.status || "completed",
      r.area_ha != null ? Number(Number(r.area_ha).toFixed(2)) : null,
      r.val_mean != null ? Number(Number(r.val_mean).toFixed(3)) : r.cu_pct != null ? Number(r.cu_pct) : r.aeti_mm != null ? Number(r.aeti_mm) : null,
      r.val_min != null ? Number(Number(r.val_min).toFixed(3)) : r.du_lq_pct != null ? Number(r.du_lq_pct) : r.t_share_pct != null ? Number(r.t_share_pct) : null,
      r.val_max != null ? Number(Number(r.val_max).toFixed(3)) : r.weak_zones != null ? Number(r.weak_zones) : null,
      r.unit || unit,
    ]);

    const isWeak = batchState.job_type === "weakpoints";
    const isGrowth = batchState.job_type === "growth_stages";
    const table = {
      columns: [
        "Study Area",
        "Status",
        "Area (ha)",
        isWeak ? "CU (%)" : isGrowth ? "Season AETI (mm)" : "Mean",
        isWeak ? "DUlq (%)" : isGrowth ? "T / AETI (%)" : "Min",
        isWeak ? "Weak Zones" : "Max",
        "Unit",
      ],
      rows: tableRows,
    };

    let chart = null;
    if (combSeries.length > 0 && Array.isArray(batchState.area_names)) {
      chart = {
        title: `${title || batchState.job_type} — Multi-Area Comparison`,
        unit,
        labels: combSeries.map((pt) => pt.start_date),
        datasets: batchState.area_names.map((nm, idx) => ({
          label: nm,
          data: combSeries.map((pt) => (typeof pt.values[nm] === "number" ? pt.values[nm] : null)),
          color: (areas && areas[idx] && areas[idx].color) || SERIES_COLORS[idx % SERIES_COLORS.length],
        })),
      };
    } else if (rows.length > 0) {
      chart = {
        title: `${title || batchState.job_type} — By Study Area`,
        unit,
        labels: rows.map((r) => r.area_name),
        datasets: [
          {
            label: isWeak ? "CU (%)" : isGrowth ? "AETI (mm)" : `Mean (${unit})`,
            data: rows.map((r) => r.val_mean ?? r.cu_pct ?? r.aeti_mm ?? 0),
            color: SERIES_COLORS[0],
          },
        ],
      };
    }

    const ex = batchState.exports || {};
    return {
      id: `batch_${batchState.batch_id}`,
      kind: "batch",
      batchId: batchState.batch_id,
      jobType: batchState.job_type,
      title: `${title || batchState.job_type} (${batchState.area_count} Areas)`,
      areaLabel: (batchState.area_names || []).join(", "),
      timestamp: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
      isDerived,
      sourceVariables: meta.source_variables || [],
      formula: meta.formula || "",
      unit,
      period,
      plainDefinition: `Multi-area batch execution across ${batchState.area_count} study areas (1 tracked job per area).`,
      kpis,
      chart,
      defaultChartType: combSeries.length > 1 ? "line" : "bar",
      table,
      weakZonesTable: null,
      exports: {
        geojson: ex.geojson || `/batches/${batchState.batch_id}/export?format=geojson`,
        shapefile: null,
        geotiff: ex.geotiff || `/batches/${batchState.batch_id}/export?format=geotiff`,
        xlsx: ex.xlsx || `/batches/${batchState.batch_id}/export?format=xlsx`,
      },
      hiddenInit: new Set(),
    };
  }

  // ---------- Rendering ----------
  function destroyChart() {
    if (dashState.chartInstance) {
      dashState.chartInstance.destroy();
      dashState.chartInstance = null;
    }
  }

  function renderTabs() {
    const strip = el("dashResultTabs");
    if (!strip) return;
    strip.innerHTML = "";

    if (dashState.entries.length >= 2) {
      const ovBtn = document.createElement("button");
      ovBtn.type = "button";
      ovBtn.className = "dash-tab" + (dashState.activeId === "__overview__" ? " active" : "");
      ovBtn.setAttribute("data-dash-tab", "__overview__");
      ovBtn.innerHTML = `<span class="dash-tab-title">All Runs Overview</span><span class="dash-tab-sub">${dashState.entries.length} analyses</span>`;
      ovBtn.addEventListener("click", () => selectEntry("__overview__"));
      strip.appendChild(ovBtn);
    }

    dashState.entries.forEach((entry) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "dash-tab" + (dashState.activeId === entry.id ? " active" : "");
      btn.setAttribute("data-dash-tab", entry.id);
      btn.innerHTML = `
        <span class="dash-tab-title">${escapeHtml(entry.title)}</span>
        <span class="dash-tab-sub">${escapeHtml(entry.areaLabel)} · ${escapeHtml(entry.timestamp)}</span>
      `;
      btn.addEventListener("click", () => selectEntry(entry.id));
      strip.appendChild(btn);
    });
  }

  function selectEntry(entryId) {
    dashState.activeId = entryId;
    dashState.tableSearch = "";
    dashState.sortColIdx = -1;
    dashState.sortAsc = true;
    const entry = dashState.entries.find((e) => e.id === entryId);
    if (entry) {
      dashState.chartType = entry.defaultChartType || "line";
    }
    const searchInput = el("dashTableSearch");
    if (searchInput) searchInput.value = "";
    renderDashboard();
  }

  function renderOverview() {
    const emptyEl = el("dashEmptyState");
    const detailEl = el("dashDetailView");
    const overviewEl = el("dashOverviewView");
    if (emptyEl) emptyEl.classList.add("hidden");
    if (detailEl) detailEl.classList.add("hidden");
    if (overviewEl) overviewEl.classList.remove("hidden");
    destroyChart();

    const badgeEl = el("dashActiveBadge");
    if (badgeEl) {
      badgeEl.textContent = `${dashState.entries.length} RUNS`;
      badgeEl.className = "badge badge-raw";
    }

    const grid = el("dashOverviewGrid");
    if (!grid) return;
    grid.innerHTML = dashState.entries
      .map((entry) => {
        const topKpi = entry.kpis && entry.kpis[0] ? `${entry.kpis[0].label}: ${entry.kpis[0].value} ${entry.kpis[0].unit || ""}` : entry.period;
        const badgeCls = entry.isDerived ? "badge-derived" : "badge-raw";
        const badgeLbl = entry.isDerived ? "DERIVED" : "RAW WaPOR";
        return `
          <article class="dash-overview-card">
            <div class="dash-ov-head">
              <div>
                <div class="dash-ov-title">${escapeHtml(entry.title)}</div>
                <div class="dash-ov-sub">${escapeHtml(entry.areaLabel)} · ${escapeHtml(entry.timestamp)}</div>
              </div>
              <span class="badge ${badgeCls}">${badgeLbl}</span>
            </div>
            <div class="dash-ov-metric mono">${escapeHtml(topKpi)}</div>
            <div class="dash-ov-meta"><strong>Source:</strong> ${escapeHtml((entry.sourceVariables || []).join(", ") || "FAO WaPOR v3")}</div>
            <div class="dash-ov-actions">
              <button type="button" class="btn btn-primary btn-xs dash-ov-inspect" data-entry-id="${escapeHtml(entry.id)}">Inspect Charts &amp; Table</button>
              ${entry.exports.xlsx ? `<a class="export-btn" href="${entry.exports.xlsx}" download>Excel</a>` : ""}
              ${entry.exports.geojson ? `<a class="export-btn" href="${entry.exports.geojson}" download>GeoJSON</a>` : ""}
            </div>
          </article>
        `;
      })
      .join("");

    grid.querySelectorAll(".dash-ov-inspect").forEach((btn) => {
      btn.addEventListener("click", () => selectEntry(btn.getAttribute("data-entry-id")));
    });
  }

  function renderChartForEntry(entry) {
    const chartSec = el("dashChartSection");
    const togglesWrap = el("dashSeriesToggles");
    const titleEl = el("dashChartTitle");
    const canvas = el("dashMainChart");
    if (!chartSec || !canvas) return;

    destroyChart();
    if (!entry.chart || !entry.chart.labels || entry.chart.labels.length === 0 || typeof Chart === "undefined") {
      chartSec.classList.add("hidden");
      return;
    }

    chartSec.classList.remove("hidden");
    if (titleEl) titleEl.textContent = entry.chart.title || entry.title;

    // Update chart type buttons
    document.querySelectorAll(".dash-chart-type-btn").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-chart-type") === dashState.chartType);
    });

    const hiddenSet = dashState.hiddenSeries[entry.id] || new Set();
    dashState.hiddenSeries[entry.id] = hiddenSet;

    if (togglesWrap) {
      togglesWrap.innerHTML = "";
      entry.chart.datasets.forEach((ds, idx) => {
        const lbl = document.createElement("label");
        lbl.className = "dash-series-chip";
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = !hiddenSet.has(idx);
        cb.addEventListener("change", () => {
          if (cb.checked) hiddenSet.delete(idx);
          else hiddenSet.add(idx);
          renderChartForEntry(entry);
        });
        const dot = document.createElement("span");
        dot.className = "layer-swatch";
        dot.style.background = ds.color || SERIES_COLORS[idx % SERIES_COLORS.length];
        const txt = document.createElement("span");
        txt.textContent = ds.label;
        lbl.append(cb, dot, txt);
        togglesWrap.appendChild(lbl);
      });
    }

    const tc = getThemeColors();
    const isArea = dashState.chartType === "area";
    const chartJsType = dashState.chartType === "bar" ? "bar" : "line";

    const visibleDatasets = entry.chart.datasets
      .map((ds, idx) => ({ ds, idx }))
      .filter(({ idx }) => !hiddenSet.has(idx))
      .map(({ ds, idx }) => {
        const col = ds.color || SERIES_COLORS[idx % SERIES_COLORS.length];
        return {
          label: ds.label,
          data: ds.data,
          borderColor: col,
          backgroundColor: chartJsType === "bar" ? col + "BB" : isArea ? col + "33" : col + "18",
          borderWidth: 2.2,
          fill: isArea,
          tension: 0.25,
          pointRadius: entry.chart.labels.length > 25 ? 2 : 3.5,
          pointHoverRadius: 5.5,
        };
      });

    dashState.chartInstance = new Chart(canvas.getContext("2d"), {
      type: chartJsType,
      data: {
        labels: entry.chart.labels,
        datasets: visibleDatasets,
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: {
            display: true,
            position: "top",
            labels: { color: tc.text, boxWidth: 12, font: { family: "Inter", size: 12 } },
          },
          tooltip: {
            backgroundColor: tc.tooltipBg,
            titleColor: tc.tooltipText,
            bodyColor: tc.tooltipText,
            borderColor: tc.tooltipBorder,
            borderWidth: 1,
            padding: 10,
          },
        },
        scales: {
          x: {
            ticks: { color: tc.text, maxTicksLimit: 12, font: { family: "JetBrains Mono", size: 11 } },
            grid: { color: tc.grid },
          },
          y: {
            ticks: { color: tc.text, font: { family: "JetBrains Mono", size: 11 } },
            grid: { color: tc.grid },
          },
        },
      },
    });
  }

  function getFilteredSortedRows(table) {
    if (!table || !Array.isArray(table.rows)) return [];
    const q = (dashState.tableSearch || "").trim().toLowerCase();
    let rows = table.rows.slice();
    if (q) {
      rows = rows.filter((r) => r.some((cell) => String(cell == null ? "" : cell).toLowerCase().includes(q)));
    }
    if (dashState.sortColIdx >= 0) {
      const ci = dashState.sortColIdx;
      const dir = dashState.sortAsc ? 1 : -1;
      rows.sort((a, b) => {
        const va = a[ci];
        const vb = b[ci];
        if (va == null && vb == null) return 0;
        if (va == null) return 1;
        if (vb == null) return -1;
        const na = Number(va);
        const nb = Number(vb);
        if (!Number.isNaN(na) && !Number.isNaN(nb) && String(va).trim() !== "" && String(vb).trim() !== "") {
          return (na - nb) * dir;
        }
        return String(va).localeCompare(String(vb)) * dir;
      });
    }
    return rows;
  }

  function renderTableForEntry(entry) {
    const tblSec = el("dashTableSection");
    const thead = el("dashTableHead");
    const tbody = el("dashTableBody");
    const countEl = el("dashTableCount");
    if (!tblSec || !thead || !tbody) return;

    if (!entry.table || !entry.table.columns || entry.table.columns.length === 0) {
      tblSec.classList.add("hidden");
      return;
    }
    tblSec.classList.remove("hidden");

    const filteredRows = getFilteredSortedRows(entry.table);
    if (countEl) {
      countEl.textContent = `Showing ${filteredRows.length} of ${entry.table.rows.length} rows`;
    }

    thead.innerHTML = "";
    const trHead = document.createElement("tr");
    const sampleRow = entry.table.rows.find((r) => r.some((v) => v !== null && v !== undefined)) || [];
    entry.table.columns.forEach((col, idx) => {
      const th = document.createElement("th");
      const activeSort = dashState.sortColIdx === idx;
      const isNumCol = typeof sampleRow[idx] === "number";
      const arrow = activeSort ? (dashState.sortAsc ? " ▲" : " ▼") : " ⇅";
      th.className = "sortable-th" + (activeSort ? " sorted" : "") + (isNumCol ? " num-th" : "");
      th.setAttribute("data-col-idx", String(idx));
      th.innerHTML = `${escapeHtml(col)}<span class="sort-indicator">${arrow}</span>`;
      th.addEventListener("click", () => {
        if (dashState.sortColIdx === idx) {
          dashState.sortAsc = !dashState.sortAsc;
        } else {
          dashState.sortColIdx = idx;
          dashState.sortAsc = true;
        }
        renderTableForEntry(entry);
      });
      trHead.appendChild(th);
    });
    thead.appendChild(trHead);

    tbody.innerHTML = "";
    if (filteredRows.length === 0) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td colspan="${entry.table.columns.length}" class="dash-empty-row">No rows match "${escapeHtml(dashState.tableSearch)}".</td>`;
      tbody.appendChild(tr);
      return;
    }

    filteredRows.forEach((row) => {
      const tr = document.createElement("tr");
      row.forEach((cell) => {
        const td = document.createElement("td");
        const isNum = typeof cell === "number";
        if (isNum) td.className = "num";
        td.textContent = cell === null || cell === undefined ? "—" : String(cell);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
  }

  function renderWeakZonesSection(entry) {
    const sec = el("dashWeakZonesSection");
    const thead = el("dashWeakZonesHead");
    const tbody = el("dashWeakZonesBody");
    if (!sec || !thead || !tbody) return;
    if (!entry.weakZonesTable || !entry.weakZonesTable.rows || entry.weakZonesTable.rows.length === 0) {
      sec.classList.add("hidden");
      return;
    }
    sec.classList.remove("hidden");
    const sampleWz = entry.weakZonesTable.rows[0] || [];
    thead.innerHTML = `<tr>${entry.weakZonesTable.columns
      .map((c, i) => `<th class="${typeof sampleWz[i] === "number" ? "num-th" : ""}">${escapeHtml(c)}</th>`)
      .join("")}</tr>`;
    tbody.innerHTML = entry.weakZonesTable.rows
      .map(
        (r) =>
          `<tr>${r
            .map((c) => `<td class="${typeof c === "number" ? "num" : ""}">${escapeHtml(c == null ? "—" : String(c))}</td>`)
            .join("")}</tr>`
      )
      .join("");
  }

  function renderDetail(entry) {
    const emptyEl = el("dashEmptyState");
    const detailEl = el("dashDetailView");
    const overviewEl = el("dashOverviewView");
    if (emptyEl) emptyEl.classList.add("hidden");
    if (overviewEl) overviewEl.classList.add("hidden");
    if (detailEl) detailEl.classList.remove("hidden");

    const titleEl = el("dashEntryTitle");
    const subEl = el("dashEntrySub");
    const badgeEl = el("dashActiveBadge");
    if (titleEl) titleEl.textContent = entry.title;
    if (subEl) subEl.textContent = `${entry.areaLabel} · ${entry.period}${entry.plainDefinition ? " — " + entry.plainDefinition : ""}`;
    if (badgeEl) {
      badgeEl.textContent = entry.isDerived ? "DERIVED" : "RAW WaPOR";
      badgeEl.className = `badge ${entry.isDerived ? "badge-derived" : "badge-raw"}`;
    }

    const kpiGrid = el("dashKpiGrid");
    if (kpiGrid) {
      const kpis = entry.kpis && entry.kpis.length ? entry.kpis : [{ label: "Dataset Period", value: entry.period, unit: entry.unit || "FAO WaPOR v3" }];
      kpiGrid.innerHTML = kpis
        .map(
          (k) => `
          <div class="dash-kpi-card">
            <div class="dash-kpi-label">${escapeHtml(k.label)}</div>
            <div class="dash-kpi-value mono">${escapeHtml(String(k.value))}</div>
            <div class="dash-kpi-unit">${escapeHtml(k.unit || "")}</div>
          </div>
        `
        )
        .join("");
    }

    renderChartForEntry(entry);
    renderTableForEntry(entry);
    renderWeakZonesSection(entry);

    const provEl = el("dashProvenance");
    if (provEl) {
      const src = (entry.sourceVariables || []).join(", ") || "FAO WaPOR v3";
      provEl.innerHTML =
        `<strong>Raw Source Variables:</strong> ${escapeHtml(src)} · ` +
        `<strong>is_derived:</strong> ${entry.isDerived ? "true" : "false"} · ` +
        `<strong>Period:</strong> ${escapeHtml(entry.period)}` +
        (entry.unit ? ` · <strong>Unit:</strong> ${escapeHtml(entry.unit)}` : "") +
        (entry.formula ? `<br><strong>Formula:</strong> ${escapeHtml(entry.formula)}` : "") +
        `<br><strong>Attribution:</strong> FAO WaPOR v3 Portal (CC BY-NC-SA 3.0 IGO) — Raw satellite values only.`;
    }

    const expEl = el("dashExportButtons");
    if (expEl) {
      const ex = entry.exports || {};
      const links = [];
      if (ex.geojson) links.push(`<a class="export-btn" href="${ex.geojson}" download>GeoJSON</a>`);
      if (ex.shapefile) links.push(`<a class="export-btn" href="${ex.shapefile}" download>Shapefile (.zip)</a>`);
      if (ex.geotiff) links.push(`<a class="export-btn" href="${ex.geotiff}" download>GeoTIFF (.tif)</a>`);
      if (ex.xlsx) links.push(`<a class="export-btn" href="${ex.xlsx}" download>Excel (.xlsx)</a>`);
      expEl.innerHTML = links.join("");
    }
  }

  function renderDashboard() {
    updateCountBadge();
    renderTabs();

    if (dashState.entries.length === 0) {
      destroyChart();
      const emptyEl = el("dashEmptyState");
      const detailEl = el("dashDetailView");
      const overviewEl = el("dashOverviewView");
      if (emptyEl) emptyEl.classList.remove("hidden");
      if (detailEl) detailEl.classList.add("hidden");
      if (overviewEl) overviewEl.classList.add("hidden");
      const badgeEl = el("dashActiveBadge");
      if (badgeEl) {
        badgeEl.textContent = "READY";
        badgeEl.className = "badge badge-raw";
      }
      return;
    }

    if (dashState.activeId === "__overview__" && dashState.entries.length >= 2) {
      renderOverview();
      return;
    }

    const entry = dashState.entries.find((e) => e.id === dashState.activeId) || dashState.entries[0];
    dashState.activeId = entry.id;
    renderDetail(entry);
  }

  // ---------- CSV & PNG Downloads ----------
  function downloadVisibleTableCsv() {
    const entry = dashState.entries.find((e) => e.id === dashState.activeId);
    if (!entry || !entry.table || !entry.table.columns.length) return;
    const rows = getFilteredSortedRows(entry.table);
    const csvEscape = (v) => {
      const s = v === null || v === undefined ? "" : String(v);
      return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
    };
    const lines = [entry.table.columns.map(csvEscape).join(",")];
    rows.forEach((r) => lines.push(r.map(csvEscape).join(",")));
    const blob = new Blob([lines.join("\r\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `wapor_${entry.id}_table.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function downloadChartPng() {
    const canvas = el("dashMainChart");
    const entry = dashState.entries.find((e) => e.id === dashState.activeId);
    if (!canvas || !entry) return;
    // Composite over solid background matching active theme so PNG is crisp
    const tc = getThemeColors();
    const out = document.createElement("canvas");
    out.width = canvas.width;
    out.height = canvas.height;
    const ctx = out.getContext("2d");
    ctx.fillStyle = tc.bgCanvas;
    ctx.fillRect(0, 0, out.width, out.height);
    ctx.drawImage(canvas, 0, 0);
    const a = document.createElement("a");
    a.href = out.toDataURL("image/png");
    a.download = `wapor_${entry.id}_chart.png`;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  // ---------- Public API & Event Wiring ----------
  function open(targetEntryId) {
    const overlay = el("dashboardOverlay");
    if (!overlay) return;
    if (targetEntryId) {
      const match = dashState.entries.find((e) => e.id === targetEntryId);
      if (match) {
        dashState.activeId = match.id;
        dashState.chartType = match.defaultChartType || "line";
      }
    } else if (!dashState.activeId && dashState.entries.length > 0) {
      dashState.activeId = dashState.entries[0].id;
      dashState.chartType = dashState.entries[0].defaultChartType || "line";
    }
    dashState.isOpen = true;
    overlay.classList.remove("hidden");
    overlay.setAttribute("aria-hidden", "false");
    renderDashboard();
  }

  function close() {
    const overlay = el("dashboardOverlay");
    if (!overlay) return;
    dashState.isOpen = false;
    overlay.classList.add("hidden");
    overlay.setAttribute("aria-hidden", "true");
  }

  function recordSingleResult(payload) {
    const entry = buildSingleEntry(payload);
    dashState.hiddenSeries[entry.id] = entry.hiddenInit || new Set();
    dashState.entries = [entry, ...dashState.entries.filter((e) => e.id !== entry.id)];
    dashState.activeId = entry.id;
    dashState.chartType = entry.defaultChartType || "line";
    updateCountBadge();
    if (dashState.isOpen) renderDashboard();
    return entry.id;
  }

  function recordBatchResult(payload) {
    const entry = buildBatchEntry(payload);
    dashState.hiddenSeries[entry.id] = entry.hiddenInit || new Set();
    dashState.entries = [entry, ...dashState.entries.filter((e) => e.id !== entry.id)];
    dashState.activeId = entry.id;
    dashState.chartType = entry.defaultChartType || "line";
    updateCountBadge();
    if (dashState.isOpen) renderDashboard();
    return entry.id;
  }

  function refreshTheme() {
    if (!dashState.isOpen) return;
    const entry = dashState.entries.find((e) => e.id === dashState.activeId);
    if (entry && dashState.activeId !== "__overview__") {
      renderChartForEntry(entry);
    }
  }

  function init(callbacks) {
    dashState.callbacks = callbacks || {};

    const btnOpen = el("btnOpenDashboard");
    const btnClose = el("btnCloseDashboard");
    const btnCloseFooter = el("btnDashBackToMap");
    const btnTheme = el("btnDashThemeToggle");
    const overlay = el("dashboardOverlay");
    const searchInput = el("dashTableSearch");
    const btnCsv = el("btnDashExportCsv");
    const btnPng = el("btnDashExportPng");
    const btnEmptyDemo = el("btnDashEmptyQuickRun");
    const btnEmptyMap = el("btnDashEmptyBackMap");

    if (btnOpen) btnOpen.addEventListener("click", () => open());
    if (btnClose) btnClose.addEventListener("click", close);
    if (btnCloseFooter) btnCloseFooter.addEventListener("click", close);
    if (btnEmptyMap) btnEmptyMap.addEventListener("click", close);
    if (btnTheme) {
      btnTheme.addEventListener("click", () => {
        if (typeof dashState.callbacks.onToggleTheme === "function") {
          dashState.callbacks.onToggleTheme();
        }
      });
    }
    if (btnEmptyDemo) {
      btnEmptyDemo.addEventListener("click", () => {
        close();
        if (typeof dashState.callbacks.onQuickAction === "function") {
          dashState.callbacks.onQuickAction({
            action_type: "load_sample_and_run",
            sample_id: "sample_bekaa",
            prompt: "calculate evapotranspiration (AETI)",
            suggestion_id: "ts_aeti",
          });
        }
      });
    }
    if (overlay) {
      overlay.addEventListener("click", (evt) => {
        if (evt.target === overlay) close();
      });
    }
    document.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape" && dashState.isOpen) close();
    });

    document.querySelectorAll(".dash-chart-type-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        dashState.chartType = btn.getAttribute("data-chart-type") || "line";
        const entry = dashState.entries.find((e) => e.id === dashState.activeId);
        if (entry) renderChartForEntry(entry);
      });
    });

    if (searchInput) {
      searchInput.addEventListener("input", () => {
        dashState.tableSearch = searchInput.value || "";
        const entry = dashState.entries.find((e) => e.id === dashState.activeId);
        if (entry) renderTableForEntry(entry);
      });
    }

    if (btnCsv) btnCsv.addEventListener("click", downloadVisibleTableCsv);
    if (btnPng) btnPng.addEventListener("click", downloadChartPng);

    updateCountBadge();
  }

  window.WaPORDashboard = {
    init,
    open,
    close,
    recordSingleResult,
    recordBatchResult,
    refreshTheme,
    getEntries: () => dashState.entries.slice(),
    isOpen: () => dashState.isOpen,
  };
})();
