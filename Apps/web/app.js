/* WaPOR v3 Chat + Interactive Map Assistant Client
 * Features:
 *   - Global world-view start screen (zoom 2 at [0, 0]) with floating chat box over map
 *   - Photoshop-style selection tools (Polygon with snap, Rect, Circle, Lasso, Vertex Edit, Undo/Redo, Clear)
 *   - Magic Wand auto-boundary preview (OSM parcel / WaPOR pixel similarity + tolerance slider + Accept/Adjust/Reject)
 *   - Import GeoJSON, KML, zipped Shapefile, GeoPackage + live geometry validation (self-intersections & area caps)
 *   - Multi-area session management + 1-click batch analysis (indicators & custom formulas) + combined table & exports
 *   - Light/Dark Mode (system preference + localStorage persistence, dark basemap & live Chart.js theming)
 */

(function () {
  "use strict";

  const SESSION_ID = "web_" + Math.random().toString(36).slice(2, 10);
  const THEME_STORAGE_KEY = "wapor_theme";
  const AREA_COLORS = [
    "#0F766E",
    "#EA580C",
    "#2563EB",
    "#7C3AED",
    "#059669",
    "#D97706",
    "#DB2777",
    "#0891B2",
  ];

  const GeomTools = window.WaPORGeometry;
  const historyStack = GeomTools.createHistoryStack(40);

  // Application state
  const state = {
    theme: document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light",
    lastLightBasemap: "satellite",
    areas: [], // { uid, dbId, name, color, selected, geometry, area_ha, area_km2, centroid_lon, centroid_lat, validation }
    focusedAreaUid: null,
    areaCounter: 0,
    savedAreas: [],
    sampleAreas: [],
    suggestions: [],
    activeSuggestionIdx: -1,
    selectedSuggestionId: null,
    layers: [], // { id, name, kind, leafletLayer, visible, opacity, legend?, swatch }
    charts: {}, // id -> Chart instance
    wandPreview: null, // { lon, lat, geometry, source_used, source_code, area_ha, area_km2, suggested_name, tolerance_pct }
    activeVariable: null, // e.g. "L3-AETI-D" once a layer is loaded
    loadedVariables: [], // list of raw WaPOR v3 variables loaded in this session
    pixelInspectMode: false,
    pxChartInstance: null,
    pxAllPage: 1,
    pxAllTotalPages: 1,
    lastPxInspectData: null,
    selectedPxIds: [],
  };

  // DOM references
  const areaSelect = document.getElementById("areaSelect");
  const startDateInput = document.getElementById("startDate");
  const endDateInput = document.getElementById("endDate");
  const levelSelect = document.getElementById("levelSelect");
  const vectorUpload = document.getElementById("vectorUpload");
  const btnThemeToggle = document.getElementById("btnThemeToggle");
  const themeToggleLabel = document.getElementById("themeToggleLabel");
  const basemapSelect = document.getElementById("basemapSelect");
  const tabAreas = document.getElementById("tabAreas");
  const tabLayers = document.getElementById("tabLayers");
  const areasPane = document.getElementById("areasPane");
  const layersPane = document.getElementById("layersPane");
  const areasCountBadge = document.getElementById("areasCountBadge");
  const layersCountBadge = document.getElementById("layersCountBadge");
  const areasList = document.getElementById("areasList");
  const areasFooter = document.getElementById("areasFooter");
  const selectedAreasSummary = document.getElementById("selectedAreasSummary");
  const btnSelectAllAreas = document.getElementById("btnSelectAllAreas");
  const btnDeselectAllAreas = document.getElementById("btnDeselectAllAreas");
  const layersList = document.getElementById("layersList");
  const areaHudName = document.getElementById("areaHudName");
  const areaHudMeta = document.getElementById("areaHudMeta");
  const mapLegend = document.getElementById("mapLegend");
  const legendTitle = document.getElementById("legendTitle");
  const legendBadge = document.getElementById("legendBadge");
  const legendRamp = document.getElementById("legendRamp");
  const legendMin = document.getElementById("legendMin");
  const legendMid = document.getElementById("legendMid");
  const legendMax = document.getElementById("legendMax");
  const legendUnit = document.getElementById("legendUnit");
  const legendFormula = document.getElementById("legendFormula");
  const chatFeed = document.getElementById("chatFeed");
  const chatForm = document.getElementById("chatForm");
  const chatInput = document.getElementById("chatInput");
  const suggestionsPopover = document.getElementById("suggestionsPopover");
  const btnDrawPoly = document.getElementById("btnDrawPoly");
  const btnDrawRect = document.getElementById("btnDrawRect");
  const btnDrawCircle = document.getElementById("btnDrawCircle");
  const btnDrawLasso = document.getElementById("btnDrawLasso");
  const btnEditVertices = document.getElementById("btnEditVertices");
  const btnMagicWand = document.getElementById("btnMagicWand");
  const btnPixelInspector = document.getElementById("btnPixelInspector");
  const btnPixelToPixelMode = document.getElementById("btnPixelToPixelMode");
  const btnOpenFieldView = document.getElementById("btnOpenFieldView");
  const pixelInspectorPanel = document.getElementById("pixelInspectorPanel");
  const btnPixelPanelClose = document.getElementById("btnPixelPanelClose");
  const btnChartAllPixels = document.getElementById("btnChartAllPixels");
  const pxJumpInput = document.getElementById("pxJumpInput");
  const btnPxInspectIds = document.getElementById("btnPxInspectIds");
  const btnPxLoadList = document.getElementById("btnPxLoadList");
  const pxWholeStatSelect = document.getElementById("pxWholeStatSelect");
  const btnPxRunWholeMap = document.getElementById("btnPxRunWholeMap");
  const pxMetaLine = document.getElementById("pxMetaLine");
  const pxListChips = document.getElementById("pxListChips");
  const pxChartWrap = document.getElementById("pxChartWrap");
  const pxInspectorCanvas = document.getElementById("pxInspectorCanvas");
  const pxAllControls = document.getElementById("pxAllControls");
  const pxAllMode = document.getElementById("pxAllMode");
  const btnPxPrevPage = document.getElementById("btnPxPrevPage");
  const pxAllPageLbl = document.getElementById("pxAllPageLbl");
  const btnPxNextPage = document.getElementById("btnPxNextPage");
  const pxSamplingNote = document.getElementById("pxSamplingNote");
  const pxDetailBody = document.getElementById("pxDetailBody");
  const pxVsFieldCard = document.getElementById("pxVsFieldCard");
  const btnUndo = document.getElementById("btnUndo");
  const btnRedo = document.getElementById("btnRedo");
  const btnClearAreas = document.getElementById("btnClearAreas");
  const btnZoomArea = document.getElementById("btnZoomArea");
  const btnSaveArea = document.getElementById("btnSaveArea");
  const drawHintBar = document.getElementById("drawHintBar");
  const magicWandPanel = document.getElementById("magicWandPanel");
  const btnWandClose = document.getElementById("btnWandClose");
  const wandSource = document.getElementById("wandSource");
  const wandTolerance = document.getElementById("wandTolerance");
  const wandTolVal = document.getElementById("wandTolVal");
  const wandPreviewBox = document.getElementById("wandPreviewBox");
  const wandPreviewMeta = document.getElementById("wandPreviewMeta");
  const btnWandAccept = document.getElementById("btnWandAccept");
  const btnWandAdjust = document.getElementById("btnWandAdjust");
  const btnWandReject = document.getElementById("btnWandReject");
  const btnClearChat = document.getElementById("btnClearChat");
  const chatPanel = document.getElementById("chatPanel");
  const btnToggleChat = document.getElementById("btnToggleChat");
  const btnShowChat = document.getElementById("btnShowChat");

  // ---------- 1. Initialize Leaflet Global World Map (zoom 2 centered at 0, 0) ----------
  const map = L.map("map", { zoomControl: true, minZoom: 2, worldCopyJump: true }).setView([0, 0], 2);
  window.__WAPOR_MAP__ = map;
  const pixelMarkerGroup = L.layerGroup().addTo(map);
  const nlHighlightGroup = L.layerGroup().addTo(map);

  const basemaps = {
    satellite: L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      { attribution: "Tiles &copy; Esri — Source: Esri, Maxar, Earthstar Geographics", maxZoom: 19 }
    ),
    light: L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap contributors",
      maxZoom: 19,
    }),
    dark: L.layerGroup([
      L.tileLayer(
        "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
        { attribution: "Tiles &copy; Esri — Esri, HERE, Garmin, FAO, NOAA, USGS", maxZoom: 16 }
      ),
      L.tileLayer(
        "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}",
        { maxZoom: 16, pane: "overlayPane" }
      ),
    ]),
    terrain: L.tileLayer("https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenTopoMap (CC-BY-SA)",
      maxZoom: 17,
    }),
  };

  let activeBasemapKey = state.theme === "dark" ? "dark" : "satellite";
  let activeBasemap = basemaps[activeBasemapKey].addTo(map);
  basemapSelect.value = activeBasemapKey;

  function setBasemap(key) {
    const next = basemaps[key];
    if (!next) return;
    if (next !== activeBasemap) {
      map.removeLayer(activeBasemap);
      activeBasemap = next.addTo(map);
    }
    activeBasemapKey = key;
    basemapSelect.value = key;
    if (key !== "dark") {
      state.lastLightBasemap = key;
    }
  }

  basemapSelect.addEventListener("change", () => setBasemap(basemapSelect.value));

  // ---------- 2. Light / Dark Mode Theme System ----------
  function getChartThemeColors() {
    const dark = state.theme === "dark";
    return {
      text: dark ? "#E2E8F0" : "#334155",
      grid: dark ? "rgba(148, 163, 184, 0.16)" : "rgba(15, 23, 42, 0.08)",
      tooltipBg: dark ? "#0F172A" : "#FFFFFF",
      tooltipText: dark ? "#F8FAFC" : "#0F172A",
      tooltipBorder: dark ? "#334155" : "#CBD5E1",
    };
  }

  function refreshAllChartsTheme() {
    const tc = getChartThemeColors();
    Object.values(state.charts).forEach((chart) => {
      if (!chart || !chart.options) return;
      if (chart.options.plugins && chart.options.plugins.legend && chart.options.plugins.legend.labels) {
        chart.options.plugins.legend.labels.color = tc.text;
      }
      if (chart.options.plugins && chart.options.plugins.tooltip) {
        chart.options.plugins.tooltip.backgroundColor = tc.tooltipBg;
        chart.options.plugins.tooltip.titleColor = tc.tooltipText;
        chart.options.plugins.tooltip.bodyColor = tc.tooltipText;
        chart.options.plugins.tooltip.borderColor = tc.tooltipBorder;
      }
      if (chart.options.scales) {
        ["x", "y"].forEach((axis) => {
          if (chart.options.scales[axis]) {
            chart.options.scales[axis].ticks = { ...(chart.options.scales[axis].ticks || {}), color: tc.text };
            chart.options.scales[axis].grid = { ...(chart.options.scales[axis].grid || {}), color: tc.grid };
          }
        });
      }
      chart.update("none");
    });
  }

  function applyTheme(nextTheme, persist) {
    const normalized = nextTheme === "dark" ? "dark" : "light";
    state.theme = normalized;
    document.documentElement.setAttribute("data-theme", normalized);
    if (themeToggleLabel) {
      themeToggleLabel.textContent = normalized === "dark" ? "Light" : "Dark";
    }
    if (persist) {
      try {
        localStorage.setItem(THEME_STORAGE_KEY, normalized);
      } catch (_e) {
        // ignore storage restrictions
      }
    }
    // Sync map style automatically with theme
    if (normalized === "dark") {
      setBasemap("dark");
    } else if (activeBasemapKey === "dark") {
      setBasemap(state.lastLightBasemap || "satellite");
    }
    refreshAllChartsTheme();
    if (window.WaPORDashboard) {
      window.WaPORDashboard.refreshTheme();
    }
  }

  // Initialize theme label on load
  applyTheme(state.theme, false);

  if (btnThemeToggle) {
    btnThemeToggle.addEventListener("click", () => {
      applyTheme(state.theme === "dark" ? "light" : "dark", true);
    });
  }

  if (window.matchMedia) {
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const onSystemChange = (evt) => {
      try {
        if (!localStorage.getItem(THEME_STORAGE_KEY)) {
          applyTheme(evt.matches ? "dark" : "light", false);
        }
      } catch (_e) {
        // ignore
      }
    };
    if (typeof mq.addEventListener === "function") {
      mq.addEventListener("change", onSystemChange);
    }
  }

  // Dock tabs & chat panel visibility
  function switchDockTab(which) {
    const showAreas = which === "areas";
    tabAreas.classList.toggle("active", showAreas);
    tabLayers.classList.toggle("active", !showAreas);
    tabAreas.setAttribute("aria-selected", showAreas ? "true" : "false");
    tabLayers.setAttribute("aria-selected", !showAreas ? "true" : "false");
    areasPane.classList.toggle("hidden", !showAreas);
    layersPane.classList.toggle("hidden", showAreas);
  }

  tabAreas.addEventListener("click", () => switchDockTab("areas"));
  tabLayers.addEventListener("click", () => switchDockTab("layers"));

  if (btnToggleChat && btnShowChat && chatPanel) {
    btnToggleChat.addEventListener("click", () => {
      chatPanel.classList.add("hidden");
      btnShowChat.classList.remove("hidden");
    });
    btnShowChat.addEventListener("click", () => {
      chatPanel.classList.remove("hidden");
      btnShowChat.classList.add("hidden");
      chatInput.focus();
    });
  }

  // ---------- 3. Multi-Area Collection, Undo/Redo & Geometry Validation ----------
  const areasLayerGroup = new L.FeatureGroup().addTo(map);
  const wandPreviewLayerGroup = new L.LayerGroup().addTo(map);

  function serializeAreasSnapshot() {
    return {
      focusedAreaUid: state.focusedAreaUid,
      areas: state.areas.map((a) => ({
        uid: a.uid,
        dbId: a.dbId,
        name: a.name,
        color: a.color,
        selected: a.selected,
        geometry: a.geometry,
        area_ha: a.area_ha,
        area_km2: a.area_km2,
        centroid_lon: a.centroid_lon,
        centroid_lat: a.centroid_lat,
        validation: a.validation || null,
      })),
    };
  }

  function updateUndoRedoButtons() {
    btnUndo.disabled = !historyStack.canUndo();
    btnRedo.disabled = !historyStack.canRedo();
  }

  function pushHistory() {
    historyStack.push(serializeAreasSnapshot());
    updateUndoRedoButtons();
  }

  function restoreSnapshot(snap) {
    if (!snap) return;
    selectionEngine.deactivate();
    state.areas = (snap.areas || []).map((a) => ({ ...a }));
    state.focusedAreaUid = snap.focusedAreaUid || (state.areas[0] ? state.areas[0].uid : null);
    syncAreasOnMap();
    renderAreasPanel();
    updateAreaHud();
    updateUndoRedoButtons();
  }

  btnUndo.addEventListener("click", () => {
    const prev = historyStack.undo(serializeAreasSnapshot());
    if (prev) restoreSnapshot(prev);
  });

  btnRedo.addEventListener("click", () => {
    const next = historyStack.redo(serializeAreasSnapshot());
    if (next) restoreSnapshot(next);
  });

  document.addEventListener("keydown", (evt) => {
    if (evt.target && ["INPUT", "TEXTAREA", "SELECT"].includes(evt.target.tagName)) return;
    if ((evt.ctrlKey || evt.metaKey) && !evt.altKey) {
      const k = evt.key.toLowerCase();
      if (k === "z" && !evt.shiftKey) {
        evt.preventDefault();
        const prev = historyStack.undo(serializeAreasSnapshot());
        if (prev) restoreSnapshot(prev);
      } else if (k === "y" || (k === "z" && evt.shiftKey)) {
        evt.preventDefault();
        const next = historyStack.redo(serializeAreasSnapshot());
        if (next) restoreSnapshot(next);
      }
    }
  });

  function computeSimpleAreaStats(geom) {
    const layer = L.geoJSON(geom);
    const bounds = layer.getBounds();
    const center = bounds.getCenter();
    const dLatM = (bounds.getNorth() - bounds.getSouth()) * 111320;
    const dLonM = (bounds.getEast() - bounds.getWest()) * 111320 * Math.cos((center.lat * Math.PI) / 180);
    const approxKm2 = Math.max(0.0001, (dLatM * dLonM) / 1e6);
    return {
      area_km2: Number(approxKm2.toFixed(4)),
      area_ha: Number((approxKm2 * 100).toFixed(2)),
      centroid_lon: Number(center.lng.toFixed(5)),
      centroid_lat: Number(center.lat.toFixed(5)),
    };
  }

  async function validateAreaOnBackend(areaObj, autoRepair) {
    try {
      const resp = await fetch("/areas/validate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: areaObj.geometry,
          level: levelSelect.value || "L3",
          auto_repair: Boolean(autoRepair),
        }),
      });
      if (!resp.ok) return null;
      const v = await resp.json();
      areaObj.validation = v;
      if (v.area_ha > 0) {
        areaObj.area_ha = v.area_ha;
        areaObj.area_km2 = v.area_km2;
      }
      if (typeof v.centroid_lon === "number") areaObj.centroid_lon = v.centroid_lon;
      if (typeof v.centroid_lat === "number") areaObj.centroid_lat = v.centroid_lat;
      if (autoRepair && v.valid && v.geometry) {
        areaObj.geometry = v.geometry;
      }
      syncAreasOnMap();
      renderAreasPanel();
      updateAreaHud();
      return v;
    } catch (_err) {
      return null;
    }
  }

  async function addStudyArea(geometry, name, dbId, statsOverride, options) {
    const opts = options || {};
    if (!opts.skipHistory) pushHistory();

    state.areaCounter += 1;
    const uid = "area_" + Date.now().toString(36) + "_" + state.areaCounter;
    const color = AREA_COLORS[(state.areas.length) % AREA_COLORS.length];
    const stats = statsOverride || computeSimpleAreaStats(geometry);
    const areaObj = {
      uid,
      dbId: dbId || null,
      name: (name || `Field ${state.areaCounter}`).trim(),
      color,
      selected: true,
      geometry,
      area_ha: stats.area_ha,
      area_km2: stats.area_km2,
      centroid_lon: stats.centroid_lon,
      centroid_lat: stats.centroid_lat,
      validation: opts.validation || null,
    };

    state.areas.push(areaObj);
    state.focusedAreaUid = uid;
    syncAreasOnMap();
    renderAreasPanel();
    updateAreaHud();

    if (opts.fitBounds !== false) {
      zoomToAreas([areaObj]);
    }

    if (!opts.skipValidate) {
      const v = await validateAreaOnBackend(areaObj, false);
      if (v && !v.valid) {
        appendValidationWarning(areaObj, v);
      }
    }
    return areaObj;
  }

  function getFocusedArea() {
    return (
      state.areas.find((a) => a.uid === state.focusedAreaUid) ||
      state.areas.find((a) => a.selected) ||
      state.areas[0] ||
      null
    );
  }

  function getSelectedAreas() {
    return state.areas.filter((a) => a.selected);
  }

  function getAllSnapVertices(excludeUid) {
    const pts = [];
    state.areas.forEach((a) => {
      if (excludeUid && a.uid === excludeUid) return;
      const verts = GeomTools.extractOuterVertices(a.geometry);
      verts.forEach((v) => pts.push(v));
    });
    return pts;
  }

  function syncAreasOnMap() {
    areasLayerGroup.clearLayers();
    state.areas.forEach((a) => {
      const isFocused = a.uid === state.focusedAreaUid;
      const hasErr = a.validation && a.validation.valid === false;
      const strokeColor = hasErr ? "#DC2626" : a.color;
      const lyr = L.geoJSON(a.geometry, {
        style: {
          color: strokeColor,
          weight: isFocused ? 3 : 2,
          dashArray: a.selected ? null : "5 5",
          fillColor: strokeColor,
          fillOpacity: a.selected ? 0.17 : 0.05,
        },
      });
      lyr.bindTooltip(`${a.name} (${a.area_ha} ha)`, { sticky: true });
      lyr.on("click", () => {
        if (selectionEngine.getActiveTool()) return;
        state.focusedAreaUid = a.uid;
        syncAreasOnMap();
        renderAreasPanel();
        updateAreaHud();
      });
      lyr.addTo(areasLayerGroup);
    });

    if (state.areas.length > 0) {
      upsertMapLayer({
        id: "study_areas_group",
        name: `Study Areas (${state.areas.length})`,
        kind: "vector",
        leafletLayer: areasLayerGroup,
        visible: true,
        opacity: 1.0,
        swatch: state.areas[0].color || "#0F766E",
      });
    } else {
      removeMapLayer("study_areas_group");
    }
  }

  function zoomToAreas(list) {
    const targets = list && list.length ? list : getSelectedAreas().length ? getSelectedAreas() : state.areas;
    if (!targets.length) return;
    const fg = L.featureGroup(targets.map((a) => L.geoJSON(a.geometry)));
    const b = fg.getBounds();
    if (b.isValid()) {
      map.fitBounds(b, { padding: [44, 44], maxZoom: 16 });
    }
  }

  function renderAreasPanel() {
    areasCountBadge.textContent = String(state.areas.length);
    if (state.areas.length === 0) {
      areasList.innerHTML = `<div class="layers-empty">Use Polygon, Rect, Circle, Lasso, Magic Wand, Import (GeoJSON/KML/SHP), or Add Area above to add one or more study areas.</div>`;
      areasFooter.classList.add("hidden");
      return;
    }

    areasList.innerHTML = "";
    state.areas.forEach((a) => {
      const card = document.createElement("div");
      card.className = "area-item" + (a.uid === state.focusedAreaUid ? " focused" : "");

      const top = document.createElement("div");
      top.className = "area-item-top";

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = a.selected;
      cb.title = "Include this area in calculations";
      cb.addEventListener("change", () => {
        a.selected = cb.checked;
        syncAreasOnMap();
        renderAreasPanel();
        updateAreaHud();
      });

      const swatch = document.createElement("span");
      swatch.className = "layer-swatch";
      swatch.style.background = a.color;

      const nameBtn = document.createElement("button");
      nameBtn.type = "button";
      nameBtn.className = "area-item-name";
      nameBtn.textContent = a.name;
      nameBtn.title = `${a.name} — click to focus & zoom`;
      nameBtn.addEventListener("click", () => {
        state.focusedAreaUid = a.uid;
        syncAreasOnMap();
        renderAreasPanel();
        updateAreaHud();
        zoomToAreas([a]);
      });

      const actions = document.createElement("div");
      actions.className = "area-item-actions";

      const btnRename = document.createElement("button");
      btnRename.type = "button";
      btnRename.className = "mini-icon-btn";
      btnRename.title = "Rename area";
      btnRename.textContent = "✎";
      btnRename.addEventListener("click", async () => {
        const nextName = window.prompt("Rename study area:", a.name);
        if (!nextName || !nextName.trim() || nextName.trim() === a.name) return;
        pushHistory();
        a.name = nextName.trim();
        if (a.dbId) {
          try {
            await fetch(`/areas/${a.dbId}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ name: a.name }),
            });
            refreshAreasDropdown();
          } catch (_e) {
            // keep local rename
          }
        }
        syncAreasOnMap();
        renderAreasPanel();
        updateAreaHud();
      });

      const btnDel = document.createElement("button");
      btnDel.type = "button";
      btnDel.className = "mini-icon-btn danger";
      btnDel.title = "Remove area from session";
      btnDel.textContent = "×";
      btnDel.addEventListener("click", () => {
        pushHistory();
        state.areas = state.areas.filter((item) => item.uid !== a.uid);
        if (state.focusedAreaUid === a.uid) {
          state.focusedAreaUid = state.areas[0] ? state.areas[0].uid : null;
        }
        if (selectionEngine.getActiveTool() === "edit") {
          selectionEngine.deactivate();
        }
        syncAreasOnMap();
        renderAreasPanel();
        updateAreaHud();
      });

      const btnFieldViewArea = document.createElement("button");
      btnFieldViewArea.type = "button";
      btnFieldViewArea.className = "mini-icon-btn";
      btnFieldViewArea.title = "Open field view for this study area";
      btnFieldViewArea.textContent = "↗";
      btnFieldViewArea.addEventListener("click", () => openFieldViewForArea(a));

      actions.append(btnFieldViewArea, btnRename, btnDel);
      top.append(cb, swatch, nameBtn, actions);
      card.appendChild(top);

      const meta = document.createElement("div");
      meta.className = "area-item-meta";
      meta.innerHTML = `<span>${a.area_ha} ha (${a.area_km2} km²)</span><span>${a.dbId ? "Saved" : "Session"}</span>`;
      card.appendChild(meta);

      // Show actionable geometry validation warning inline when invalid
      if (a.validation && a.validation.valid === false) {
        const warn = document.createElement("div");
        warn.className = "area-validation-warn";
        warn.innerHTML = `<div><strong>${escapeHtml(a.validation.code)}:</strong> ${escapeHtml(a.validation.reason)}</div>`;
        if (a.validation.code === "SELF_INTERSECTION" && a.validation.repaired_geometry) {
          const fixBtn = document.createElement("button");
          fixBtn.type = "button";
          fixBtn.className = "btn btn-primary btn-xs";
          fixBtn.textContent = "Auto-Fix Geometry";
          fixBtn.addEventListener("click", async () => {
            pushHistory();
            await validateAreaOnBackend(a, true);
            appendInfoMessage(`Repaired self-intersection on "${a.name}".`);
          });
          warn.appendChild(fixBtn);
        } else if (a.validation.code === "AREA_TOO_LARGE" && a.validation.recommended_level) {
          const lvlBtn = document.createElement("button");
          lvlBtn.type = "button";
          lvlBtn.className = "btn btn-outline btn-xs";
          lvlBtn.textContent = `Switch to ${a.validation.recommended_level}`;
          lvlBtn.addEventListener("click", async () => {
            levelSelect.value = a.validation.recommended_level;
            await revalidateAllAreas();
            appendInfoMessage(`Switched WaPOR resolution to ${levelSelect.value}.`);
          });
          warn.appendChild(lvlBtn);
        }
        card.appendChild(warn);
      }

      areasList.appendChild(card);
    });

    const selCount = getSelectedAreas().length;
    selectedAreasSummary.textContent =
      selCount >= 2 ? `${selCount} selected · Batch Run` : `${selCount} of ${state.areas.length} selected`;
    areasFooter.classList.remove("hidden");
  }

  btnSelectAllAreas.addEventListener("click", () => {
    state.areas.forEach((a) => (a.selected = true));
    syncAreasOnMap();
    renderAreasPanel();
    updateAreaHud();
  });

  btnDeselectAllAreas.addEventListener("click", () => {
    state.areas.forEach((a) => (a.selected = false));
    syncAreasOnMap();
    renderAreasPanel();
    updateAreaHud();
  });

  function updateAreaHud() {
    const sel = getSelectedAreas();
    if (state.areas.length === 0) {
      areaHudName.textContent = "Global View — No area selected";
      areaHudMeta.textContent = "Draw on the map, import GeoJSON/KML/Shapefile, or add a study area above.";
      return;
    }
    if (sel.length >= 2) {
      const totHa = sel.reduce((sum, a) => sum + Number(a.area_ha || 0), 0);
      areaHudName.textContent = `${sel.length} Study Areas Selected (Batch Mode)`;
      areaHudMeta.textContent = `Total ${totHa.toFixed(1)} ha · Calculations run 1 job per area with combined table & exports.`;
      return;
    }
    const target = sel[0] || getFocusedArea();
    areaHudName.textContent = target.name;
    areaHudMeta.textContent = `${target.area_ha} ha (${target.area_km2} km²) · ${target.centroid_lat}°N, ${target.centroid_lon}°E`;
  }

  function appendValidationWarning(areaObj, v) {
    const wrap = document.createElement("div");
    wrap.className = "msg msg-assistant";
    const bubble = document.createElement("div");
    bubble.className = "msg-bubble";
    bubble.appendChild(
      buildAdviceElement({
        code: v.code || "GEOMETRY_WARNING",
        reason: `${areaObj.name}: ${v.reason}`,
        suggestion: v.suggestion || "Edit the vertices or switch resolution.",
      })
    );
    wrap.appendChild(bubble);
    chatFeed.appendChild(wrap);
    scrollFeedBottom();
  }

  async function revalidateAllAreas() {
    for (const a of state.areas) {
      await validateAreaOnBackend(a, false);
    }
  }

  // ---------- 4. Photoshop Selection Tools & Magic Wand Preview ----------
  const toolButtonMap = {
    polygon: btnDrawPoly,
    rectangle: btnDrawRect,
    circle: btnDrawCircle,
    lasso: btnDrawLasso,
    edit: btnEditVertices,
    magic_wand: btnMagicWand,
  };

  const selectionEngine = window.createWaPORSelectionEngine(map, {
    getSnapCandidates() {
      const activeTool = selectionEngine ? selectionEngine.getActiveTool() : null;
      return getAllSnapVertices(activeTool === "edit" ? state.focusedAreaUid : null);
    },
    async onShapeCreated(geometry, toolName) {
      const labels = {
        polygon: "Polygon Field",
        rectangle: "Rectangle Block",
        circle: "Circular Pivot",
        lasso: "Lasso Parcel",
      };
      const base = labels[toolName] || "Drawn Area";
      await addStudyArea(geometry, `${base} ${state.areaCounter + 1}`, null, null, { fitBounds: false });
    },
    async onEditCommitted(areaUid, newGeometry) {
      const target = state.areas.find((a) => a.uid === areaUid);
      if (!target) return;
      pushHistory();
      target.geometry = newGeometry;
      const stats = computeSimpleAreaStats(newGeometry);
      target.area_ha = stats.area_ha;
      target.area_km2 = stats.area_km2;
      target.centroid_lon = stats.centroid_lon;
      target.centroid_lat = stats.centroid_lat;
      syncAreasOnMap();
      renderAreasPanel();
      updateAreaHud();
      await validateAreaOnBackend(target, false);
      if (target.dbId) {
        try {
          await fetch(`/areas/${target.dbId}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ region: target.geometry }),
          });
        } catch (_e) {
          // ignore network hiccup on auto-sync
        }
      }
    },
    async onMagicWandClick(latlng) {
      await runMagicWandPreview(latlng.lng, latlng.lat);
    },
    onToolChanged(activeTool) {
      Object.entries(toolButtonMap).forEach(([k, btn]) => {
        if (btn) btn.classList.toggle("active", k === activeTool);
      });
      if (activeTool === "magic_wand") {
        magicWandPanel.classList.remove("hidden");
      } else if (!state.wandPreview) {
        magicWandPanel.classList.add("hidden");
      }
    },
    onStatusHint(msg) {
      if (msg) {
        drawHintBar.textContent = msg;
        drawHintBar.classList.remove("hidden");
      } else {
        drawHintBar.classList.add("hidden");
      }
    },
  });

  btnDrawPoly.addEventListener("click", () => selectionEngine.activateTool("polygon"));
  btnDrawRect.addEventListener("click", () => selectionEngine.activateTool("rectangle"));
  btnDrawCircle.addEventListener("click", () => selectionEngine.activateTool("circle"));
  btnDrawLasso.addEventListener("click", () => selectionEngine.activateTool("lasso"));
  btnEditVertices.addEventListener("click", () => {
    const focused = getFocusedArea();
    if (!focused) {
      appendErrorMessage("Add or draw a study area first, then click Edit to move, add, or delete vertices.");
      return;
    }
    if (selectionEngine.getActiveTool() === "edit") {
      selectionEngine.deactivate();
    } else {
      selectionEngine.activateTool("edit", focused);
    }
  });
  btnMagicWand.addEventListener("click", () => {
    selectionEngine.activateTool("magic_wand");
  });

  // Magic Wand Preview Controls
  function clearWandPreview() {
    wandPreviewLayerGroup.clearLayers();
    state.wandPreview = null;
    wandPreviewBox.classList.add("hidden");
  }

  wandTolerance.addEventListener("input", () => {
    wandTolVal.textContent = `${wandTolerance.value}%`;
  });

  wandTolerance.addEventListener("change", () => {
    if (state.wandPreview && wandSource.value !== "osm") {
      runMagicWandPreview(state.wandPreview.lon, state.wandPreview.lat);
    }
  });

  btnWandClose.addEventListener("click", () => {
    clearWandPreview();
    selectionEngine.deactivate();
    magicWandPanel.classList.add("hidden");
  });

  btnWandReject.addEventListener("click", () => {
    clearWandPreview();
    appendInfoMessage("Magic Wand preview discarded. Click another field or adjust tolerance.");
  });

  btnWandAdjust.addEventListener("click", () => {
    if (state.wandPreview) {
      runMagicWandPreview(state.wandPreview.lon, state.wandPreview.lat);
    }
  });

  btnWandAccept.addEventListener("click", async () => {
    if (!state.wandPreview || !state.wandPreview.geometry) return;
    const prev = state.wandPreview;
    clearWandPreview();
    selectionEngine.deactivate();
    magicWandPanel.classList.add("hidden");
    await addStudyArea(prev.geometry, prev.suggested_name || "Magic Wand Field", null, {
      area_ha: prev.area_ha,
      area_km2: prev.area_km2,
      centroid_lon: prev.centroid_lon,
      centroid_lat: prev.centroid_lat,
    });
    appendInfoMessage(`Added "${prev.suggested_name}" (${prev.area_ha} ha) via ${prev.source_used}.`);
  });

  async function runMagicWandPreview(lon, lat) {
    magicWandPanel.classList.remove("hidden");
    wandPreviewBox.classList.remove("hidden");
    wandPreviewMeta.textContent = `Detecting field boundary at (${lat.toFixed(4)}, ${lon.toFixed(4)})...`;
    btnWandAccept.disabled = true;

    try {
      const resp = await fetch("/magic-wand", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          lon,
          lat,
          tolerance_pct: Number(wandTolerance.value || 15),
          source: wandSource.value || "auto",
          start: startDateInput.value || "2024-11-21",
          end: endDateInput.value || "2025-05-31",
        }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "Magic Wand could not detect a boundary at that point.");

      wandPreviewLayerGroup.clearLayers();
      const previewPoly = L.geoJSON(data.geometry, {
        style: {
          color: "#F59E0B",
          weight: 3,
          dashArray: "7 5",
          fillColor: "#FBBF24",
          fillOpacity: 0.28,
        },
      }).addTo(wandPreviewLayerGroup);
      if (previewPoly.getBounds().isValid()) {
        map.fitBounds(previewPoly.getBounds(), { padding: [50, 50], maxZoom: 17 });
      }

      state.wandPreview = { ...data, lon, lat };
      wandPreviewMeta.innerHTML =
        `<strong>${escapeHtml(data.suggested_name || "Detected Field")}</strong> · ` +
        `<span class="mono">${data.area_ha} ha</span><br>` +
        `Source: ${escapeHtml(data.source_used || data.source_code)}`;
      btnWandAccept.disabled = false;
    } catch (err) {
      wandPreviewLayerGroup.clearLayers();
      state.wandPreview = null;
      wandPreviewMeta.innerHTML = `<span style="color:var(--color-danger)">${escapeHtml(err.message)}</span>`;
      btnWandAccept.disabled = true;
    }
  }

  btnClearAreas.addEventListener("click", () => {
    pixelMarkerGroup.clearLayers();
    if (state.areas.length === 0) return;
    pushHistory();
    selectionEngine.deactivate();
    clearWandPreview();
    state.areas = [];
    state.focusedAreaUid = null;
    syncAreasOnMap();
    renderAreasPanel();
    updateAreaHud();
  });

  btnZoomArea.addEventListener("click", () => zoomToAreas());

  btnSaveArea.addEventListener("click", async () => {
    const target = getFocusedArea();
    if (!target || !target.geometry) {
      appendErrorMessage("Draw, import, or add an area before saving to the database.");
      return;
    }
    const chosenName = window.prompt("Name for this study area:", target.name || "My Study Area");
    if (!chosenName || !chosenName.trim()) return;
    try {
      const resp = await fetch("/areas", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: chosenName.trim(), region: target.geometry }),
      });
      const saved = await resp.json();
      if (!resp.ok) throw new Error(saved.detail || "Could not save area.");
      target.dbId = saved.id;
      target.name = saved.name;
      target.area_ha = saved.area_ha;
      target.area_km2 = saved.area_km2;
      target.centroid_lon = saved.centroid_lon;
      target.centroid_lat = saved.centroid_lat;
      syncAreasOnMap();
      renderAreasPanel();
      updateAreaHud();
      await refreshAreasDropdown();
      appendInfoMessage(`Saved study area "${saved.name}" (${saved.area_ha} ha) to the database.`);
    } catch (err) {
      appendErrorMessage(err.message);
    }
  });

  // Upload GeoJSON / KML / Zipped Shapefile / GeoPackage
  vectorUpload.addEventListener("change", async () => {
    const file = vectorUpload.files && vectorUpload.files[0];
    if (!file) return;
    const fd = new FormData();
    fd.append("file", file);
    try {
      const lvl = encodeURIComponent(levelSelect.value || "L3");
      const resp = await fetch(`/upload-vector?level=${lvl}`, { method: "POST", body: fd });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "Upload failed.");
      const cleanName = (data.filename || "Imported Area").replace(/\.(geojson|json|kml|zip|gpkg)$/i, "");
      const added = await addStudyArea(
        data.geometry,
        cleanName,
        null,
        {
          area_ha: data.area_ha,
          area_km2: data.area_km2,
          centroid_lon: data.centroid_lon,
          centroid_lat: data.centroid_lat,
        },
        { validation: data.validation || null, skipValidate: Boolean(data.validation) }
      );
      appendInfoMessage(`Imported "${data.filename}" (${data.area_ha} ha, source CRS: ${data.source_crs}).`);
      if (data.validation && !data.validation.valid) {
        appendValidationWarning(added, data.validation);
      }
    } catch (err) {
      appendErrorMessage(err.message);
    } finally {
      vectorUpload.value = "";
    }
  });

  // ---------- 5. Map Layers & Legend Management ----------
  function upsertMapLayer(layerObj) {
    const existingIdx = state.layers.findIndex((l) => l.id === layerObj.id);
    if (existingIdx >= 0) {
      const old = state.layers[existingIdx];
      if (old.leafletLayer !== layerObj.leafletLayer && map.hasLayer(old.leafletLayer)) {
        map.removeLayer(old.leafletLayer);
      }
      state.layers[existingIdx] = layerObj;
    } else {
      state.layers.unshift(layerObj);
    }
    if (layerObj.visible && !map.hasLayer(layerObj.leafletLayer)) {
      layerObj.leafletLayer.addTo(map);
    }
    renderLayersPanel();
    updateActiveLegend();
  }

  function removeMapLayer(layerId) {
    const idx = state.layers.findIndex((l) => l.id === layerId);
    if (idx >= 0) {
      const lyr = state.layers[idx];
      if (map.hasLayer(lyr.leafletLayer)) map.removeLayer(lyr.leafletLayer);
      state.layers.splice(idx, 1);
      renderLayersPanel();
      updateActiveLegend();
    }
  }

  function renderLayersPanel() {
    layersCountBadge.textContent = String(state.layers.length);
    if (state.layers.length === 0) {
      layersList.innerHTML = `<div class="layers-empty">Computed raster &amp; vector layers appear here with opacity controls.</div>`;
      return;
    }
    layersList.innerHTML = "";
    state.layers.forEach((lyr) => {
      const row = document.createElement("div");
      row.className = "layer-row";

      const top = document.createElement("div");
      top.className = "layer-row-top";

      const label = document.createElement("label");
      label.className = "layer-toggle";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = lyr.visible;
      cb.addEventListener("change", () => {
        lyr.visible = cb.checked;
        if (lyr.visible) lyr.leafletLayer.addTo(map);
        else map.removeLayer(lyr.leafletLayer);
        updateActiveLegend();
      });

      const swatch = document.createElement("span");
      swatch.className = "layer-swatch";
      swatch.style.background = lyr.swatch || "#0F766E";

      const txt = document.createElement("span");
      txt.textContent = lyr.name;
      txt.title = lyr.name;

      label.append(cb, swatch, txt);
      top.appendChild(label);
      row.appendChild(top);

      if (lyr.kind === "raster") {
        const opRow = document.createElement("div");
        opRow.className = "layer-opacity-row";
        const opLbl = document.createElement("span");
        opLbl.textContent = "Opacity";
        const slider = document.createElement("input");
        slider.type = "range";
        slider.min = "0.2";
        slider.max = "1";
        slider.step = "0.05";
        slider.value = String(lyr.opacity);
        slider.addEventListener("input", () => {
          lyr.opacity = Number(slider.value);
          if (typeof lyr.leafletLayer.setOpacity === "function") {
            lyr.leafletLayer.setOpacity(lyr.opacity);
          }
        });
        opRow.append(opLbl, slider);
        row.appendChild(opRow);
      }

      layersList.appendChild(row);
    });
  }

  function updateActiveLegend() {
    const activeRaster = state.layers.find((l) => l.kind === "raster" && l.visible && l.legend);
    if (!activeRaster) {
      mapLegend.classList.add("hidden");
      return;
    }
    const lg = activeRaster.legend;
    legendTitle.textContent = lg.layer_name;
    legendBadge.textContent = lg.is_derived ? "DERIVED" : "RAW WaPOR";
    legendBadge.className = `badge ${lg.is_derived ? "badge-derived" : "badge-raw"}`;
    legendRamp.style.background = `linear-gradient(to right, ${lg.color_stops.join(", ")})`;
    legendMin.textContent = String(lg.min_value);
    legendMid.textContent = String(lg.mid_value);
    legendMax.textContent = String(lg.max_value);
    legendUnit.textContent = lg.unit ? `Unit: ${lg.unit}` : "";
    legendFormula.textContent = lg.formula ? `${(lg.source_variables || []).join(", ")} | ${lg.formula}` : "";
    mapLegend.classList.remove("hidden");
  }

  async function drawJobOnMap(jobId, fallbackTitle, skipZoom) {
    try {
      const resp = await fetch(`/jobs/${jobId}/map-layer`);
      if (!resp.ok) return false;
      const ml = await resp.json();
      let drewSomething = false;

      if (ml.raster_overlay && ml.raster_overlay.image_url) {
        const ro = ml.raster_overlay;
        const overlay = L.imageOverlay(ro.image_url, ro.bounds, { opacity: 0.85, interactive: false });
        upsertMapLayer({
          id: `raster_${jobId}`,
          name: fallbackTitle || ro.layer_name,
          kind: "raster",
          leafletLayer: overlay,
          visible: true,
          opacity: 0.85,
          swatch: ro.color_stops ? ro.color_stops[3] : "#0F766E",
          legend: ro,
        });
        if (!skipZoom) map.fitBounds(ro.bounds, { padding: [44, 44] });
        drewSomething = true;
      }

      if (ml.vector_geojson && Array.isArray(ml.vector_geojson.features)) {
        const weakFeats = ml.vector_geojson.features.filter(
          (f) => f.properties && f.properties.layer_type === "persistent_weak_zone"
        );
        if (weakFeats.length > 0) {
          // Separate weak-zone layer toggles per indicator & area so multiple indicators never pile up
          const byIndicator = new Map();
          weakFeats.forEach((f) => {
            const indKey = String((f.properties && f.properties.indicator) || "Weak Zones");
            if (!byIndicator.has(indKey)) byIndicator.set(indKey, []);
            byIndicator.get(indKey).push(f);
          });

          const weakPalette = ["#EA580C", "#A855F7", "#E11D48", "#D97706"];
          const areaPrefix =
            (weakFeats[0].properties && weakFeats[0].properties.area_name) ||
            (fallbackTitle && fallbackTitle.includes(":") ? fallbackTitle.split(":")[0].trim() : "");

          let indIdx = 0;
          byIndicator.forEach((feats, indName) => {
            const swatch = weakPalette[indIdx % weakPalette.length];
            const weakLayer = L.geoJSON(
              { type: "FeatureCollection", features: feats },
              {
                style: {
                  color: swatch,
                  weight: 2,
                  fillColor: swatch,
                  fillOpacity: 0.32,
                },
                onEachFeature: (feature, lyr) => {
                  const p = feature.properties || {};
                  lyr.bindPopup(
                    `<strong>Weak Zone (${escapeHtml(p.indicator || "")})</strong>` +
                      (p.area_name ? `<br>Area: ${escapeHtml(p.area_name)}` : "") +
                      `<br>Footprint: ${p.area_ha} ha (${p.pixel_count} px)<br>` +
                      `Mean: ${p.mean_value} ${escapeHtml(p.unit || "")} (z=${p.mean_z_score})<br>` +
                      `Persistent: ${p.consecutive_dekads} dekads (${p.start_date} to ${p.end_date})`
                  );
                },
              }
            );
            const cleanInd = indName.replace(/[^a-zA-Z0-9_-]+/g, "_");
            const layerLabel = areaPrefix
              ? `${areaPrefix} · ${indName} Weak (${feats.length})`
              : `${indName} Weak Zones (${feats.length})`;
            upsertMapLayer({
              id: `weakzones_${jobId}_${cleanInd}`,
              name: layerLabel,
              kind: "vector",
              leafletLayer: weakLayer,
              // Show primary indicator immediately; keep secondary indicator toggleable off so layers don't pile up
              visible: indIdx === 0,
              opacity: 1.0,
              swatch,
            });
            indIdx += 1;
          });
          drewSomething = true;
        }
      }
      return drewSomething;
    } catch (_err) {
      return false;
    }
  }

  // ---------- 6. Saved & Sample Areas Dropdown (Adds to Multi-Area Session) ----------
  async function refreshAreasDropdown() {
    try {
      const [savedRes, sampleRes] = await Promise.all([fetch("/areas"), fetch("/sample-areas")]);
      const savedData = savedRes.ok ? await savedRes.json() : { areas: [] };
      const sampleData = sampleRes.ok ? await sampleRes.json() : { samples: [] };
      state.savedAreas = savedData.areas || [];
      state.sampleAreas = sampleData.samples || [];

      areaSelect.innerHTML = `<option value="">-- Add saved / sample area --</option>`;

      if (state.savedAreas.length > 0) {
        const grpSaved = document.createElement("optgroup");
        grpSaved.label = "Saved Areas (Database)";
        state.savedAreas.forEach((a) => {
          const opt = document.createElement("option");
          opt.value = `saved:${a.id}`;
          opt.textContent = `${a.name} (${a.area_ha} ha)`;
          grpSaved.appendChild(opt);
        });
        areaSelect.appendChild(grpSaved);
      }

      if (state.sampleAreas.length > 0) {
        const grpSample = document.createElement("optgroup");
        grpSample.label = "Quick-Start Sample Areas";
        state.sampleAreas.forEach((s) => {
          const opt = document.createElement("option");
          opt.value = `sample:${s.id}`;
          opt.textContent = s.name;
          grpSample.appendChild(opt);
        });
        areaSelect.appendChild(grpSample);
      }
    } catch (_err) {
      // Offline fallback
    }
  }

  areaSelect.addEventListener("change", async () => {
    const val = areaSelect.value;
    if (!val) return;
    if (val.startsWith("saved:")) {
      const id = val.slice(6);
      const found = state.savedAreas.find((a) => a.id === id);
      if (found) {
        await addStudyArea(found.geometry, found.name, found.id, {
          area_ha: found.area_ha,
          area_km2: found.area_km2,
          centroid_lon: found.centroid_lon,
          centroid_lat: found.centroid_lat,
        });
      }
    } else if (val.startsWith("sample:")) {
      const id = val.slice(7);
      const found = state.sampleAreas.find((s) => s.id === id);
      if (found) {
        await addStudyArea(found.geometry, found.name, null);
      }
    }
    areaSelect.value = "";
  });

  levelSelect.addEventListener("change", () => {
    if (!suggestionsPopover.classList.contains("hidden")) {
      fetchSuggestions(chatInput.value);
    }
    if (state.areas.length > 0) {
      revalidateAllAreas();
    }
  });

  // ---------- 7. Live MCP-Driven Autocomplete Suggestions & Equation Info Modal ----------
  let suggestionTimer = null;
  let activeInfoItem = null;

  const eqInfoModal = document.getElementById("equationInfoModal");
  const eqInfoCode = document.getElementById("eqInfoCode");
  const eqInfoCategory = document.getElementById("eqInfoCategory");
  const eqInfoDerivedBadge = document.getElementById("eqInfoDerivedBadge");
  const eqInfoTitle = document.getElementById("eqInfoTitle");
  const eqInfoFormula = document.getElementById("eqInfoFormula");
  const eqInfoUnitRow = document.getElementById("eqInfoUnitRow");
  const eqInfoDesc = document.getElementById("eqInfoDesc");
  const eqInfoInterpWrap = document.getElementById("eqInfoInterpWrap");
  const eqInfoInterp = document.getElementById("eqInfoInterp");
  const eqInfoVarsWrap = document.getElementById("eqInfoVarsWrap");
  const eqInfoVars = document.getElementById("eqInfoVars");
  const eqInfoParamsWrap = document.getElementById("eqInfoParamsWrap");
  const eqInfoParams = document.getElementById("eqInfoParams");
  const eqInfoSource = document.getElementById("eqInfoSource");
  const eqInfoSourceNotes = document.getElementById("eqInfoSourceNotes");
  const btnEqInfoClose = document.getElementById("btnEqInfoClose");
  const btnEqInfoDismiss = document.getElementById("btnEqInfoDismiss");
  const btnEqInfoUse = document.getElementById("btnEqInfoUse");

  function openEquationInfoModal(item) {
    if (!eqInfoModal || !item) return;
    activeInfoItem = item;
    const info = item.info || item;
    const isDerived = Boolean(info.is_derived ?? item.is_derived);

    eqInfoCode.textContent = info.code || item.equation_code || item.id || "INFO";
    eqInfoCategory.textContent = info.category || item.category || "FAO WaPOR v3";
    eqInfoDerivedBadge.textContent = isDerived ? "DERIVED" : "RAW";
    eqInfoDerivedBadge.className = `badge ${isDerived ? "badge-derived" : "badge-raw"}`;
    eqInfoTitle.textContent = info.name || item.label || "Indicator Details";
    eqInfoFormula.textContent = info.formula_display || item.formula || "Raw FAO WaPOR v3 dataset";

    const modeLabelMap = {
      formula: "Directly computable on raw WaPOR v3",
      parameterized: "Raw WaPOR v3 + user-editable crop/system parameters",
      external_input: "Raw WaPOR v3 + user-measured applied irrigation (Ia)",
      spatial: "Pixel-level spatial diagnostic on raw WaPOR v3 rasters",
      raw: "Official raw FAO WaPOR v3 dataset",
    };
    const modeDesc = modeLabelMap[info.computable_mode] || (isDerived ? "Derived from raw WaPOR v3" : "Raw WaPOR v3");
    eqInfoUnitRow.innerHTML = `Unit: <strong class="mono">${escapeHtml(info.unit || item.unit || "—")}</strong> · ${escapeHtml(modeDesc)}`;

    eqInfoDesc.textContent = info.description || item.one_line_explanation || "No description available.";

    if (info.interpretation) {
      eqInfoInterpWrap.classList.remove("hidden");
      eqInfoInterp.textContent = info.interpretation;
    } else {
      eqInfoInterpWrap.classList.add("hidden");
    }

    const vars = info.required_wapor_vars || item.source_variables || [];
    if (vars.length) {
      eqInfoVarsWrap.classList.remove("hidden");
      eqInfoVars.innerHTML = vars.map((v) => `<span class="eq-var-chip">${escapeHtml(v)}</span>`).join("");
    } else {
      eqInfoVarsWrap.classList.add("hidden");
    }

    const params = info.parameters || [];
    if (params.length) {
      eqInfoParamsWrap.classList.remove("hidden");
      eqInfoParams.innerHTML = params
        .map(
          (p) => `
          <div class="eq-param-row">
            <strong>${escapeHtml(p.symbol)}</strong> — ${escapeHtml(p.name)}
            ${p.default !== undefined && p.default !== null ? `<span class="mono"> (default: ${escapeHtml(String(p.default))} ${escapeHtml(p.unit || "")})</span>` : ""}
            ${p.required ? `<span class="badge badge-derived">FIELD INPUT</span>` : ""}
            ${p.note ? `<span class="eq-param-note">${escapeHtml(p.note)}</span>` : ""}
          </div>`
        )
        .join("");
    } else {
      eqInfoParamsWrap.classList.add("hidden");
    }

    eqInfoSource.textContent =
      info.source_citation || "FAO WaPOR v3 Official Database (GISMGR 2.0 API, CC BY-NC-SA 3.0 IGO).";
    eqInfoSourceNotes.textContent =
      info.source_notes || "Strict Raw FAO WaPOR v3 policy: every derived result records its exact formula and raw source variables.";

    hideSuggestions();
    eqInfoModal.classList.remove("hidden");
    btnEqInfoClose && btnEqInfoClose.focus();
  }

  function closeEquationInfoModal() {
    if (!eqInfoModal) return;
    eqInfoModal.classList.add("hidden");
  }

  if (btnEqInfoClose) btnEqInfoClose.addEventListener("click", closeEquationInfoModal);
  if (btnEqInfoDismiss) btnEqInfoDismiss.addEventListener("click", closeEquationInfoModal);
  if (eqInfoModal) {
    eqInfoModal.addEventListener("click", (e) => {
      if (e.target === eqInfoModal) closeEquationInfoModal();
    });
  }
  if (btnEqInfoUse) {
    btnEqInfoUse.addEventListener("click", () => {
      const item = activeInfoItem;
      closeEquationInfoModal();
      if (!item) return;
      if (item.equation_id && item.computable_mode !== "spatial") {
        promptParameterizedEquationCard(item);
      } else {
        applySuggestionToInput(item);
      }
    });
  }
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && eqInfoModal && !eqInfoModal.classList.contains("hidden")) {
      closeEquationInfoModal();
    }
  });

  async function fetchSuggestions(query) {
    try {
      const hasAreaNow = getSelectedAreas().length > 0 || Boolean(getFocusedArea());
      const params = new URLSearchParams({
        q: query || "",
        level: levelSelect.value || "L3",
        limit: "12",
        has_area: hasAreaNow ? "true" : "false",
      });
      if (state.activeVariable) {
        params.set("loaded_variable", state.activeVariable);
      }
      const resp = await fetch(`/suggestions?${params.toString()}`);
      if (!resp.ok) return;
      const data = await resp.json();
      state.suggestions = data.suggestions || [];
      state.activeSuggestionIdx = state.suggestions.length > 0 ? 0 : -1;
      renderSuggestionsPopover(query);
    } catch (_err) {
      hideSuggestions();
    }
  }

  function highlightMatch(text, query) {
    const safeText = escapeHtml(text);
    const q = (query || "").trim();
    if (!q) return safeText;
    const escaped = q.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return safeText.replace(new RegExp(`(${escaped})`, "ig"), "<mark>$1</mark>");
  }

  function renderSuggestionsPopover(query) {
    if (!state.suggestions.length) {
      hideSuggestions();
      return;
    }
    suggestionsPopover.innerHTML = "";
    const hdr = document.createElement("div");
    hdr.className = "suggestions-header";
    hdr.innerHTML = `<span>MCP Capabilities &amp; Equations (${state.suggestions.length})</span><span>Click ⓘ for info &amp; source</span>`;
    suggestionsPopover.appendChild(hdr);

    state.suggestions.forEach((item, idx) => {
      const row = document.createElement("div");
      row.setAttribute("role", "option");
      row.className = "suggestion-item" + (idx === state.activeSuggestionIdx ? " selected" : "");
      row.setAttribute("aria-selected", idx === state.activeSuggestionIdx ? "true" : "false");

      const badgeClass = item.is_derived ? "badge-derived" : "badge-raw";
      const badgeText = item.is_derived ? "DERIVED" : "RAW";
      const eqBadgeHtml = item.equation_code
        ? `<span class="eq-badge">${escapeHtml(item.equation_code)}</span>`
        : "";

      row.innerHTML = `
        <div class="suggestion-main">
          <div class="suggestion-top">
            <span class="suggestion-label">${highlightMatch(item.label, query)}</span>
            <span class="suggestion-badges">
              ${eqBadgeHtml}
              <span class="mcp-chip">${escapeHtml(item.mcp_tool)}</span>
              <span class="badge ${badgeClass}">${badgeText}</span>
            </span>
          </div>
          <div class="suggestion-desc">${escapeHtml(item.one_line_explanation)}</div>
        </div>
        <button
          type="button"
          class="suggestion-info-btn"
          title="What is this &amp; source?"
          aria-label="Explain ${escapeHtml(item.label)} and show source"
        >i</button>
      `;

      const infoBtn = row.querySelector(".suggestion-info-btn");
      infoBtn.addEventListener("mousedown", (e) => {
        e.preventDefault();
        e.stopPropagation();
        openEquationInfoModal(item);
      });
      infoBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        openEquationInfoModal(item);
      });

      row.addEventListener("mousedown", (e) => {
        if (e.target && e.target.closest(".suggestion-info-btn")) return;
        e.preventDefault();
        applySuggestionToInput(item);
      });
      suggestionsPopover.appendChild(row);
    });

    suggestionsPopover.classList.remove("hidden");
    chatInput.setAttribute("aria-expanded", "true");
  }

  function applySuggestionToInput(item) {
    chatInput.value = item.label;
    state.selectedSuggestionId = item.id;
    state.selectedSuggestionObj = item;
    hideSuggestions();
    chatInput.focus();
  }

  function hideSuggestions() {
    suggestionsPopover.classList.add("hidden");
    chatInput.setAttribute("aria-expanded", "false");
    state.activeSuggestionIdx = -1;
  }

  chatInput.addEventListener("input", () => {
    state.selectedSuggestionId = null;
    state.selectedSuggestionObj = null;
    clearTimeout(suggestionTimer);
    suggestionTimer = setTimeout(() => fetchSuggestions(chatInput.value), 65);
  });

  chatInput.addEventListener("focus", () => {
    if (chatInput.value.trim().length > 0 || state.suggestions.length === 0) {
      fetchSuggestions(chatInput.value);
    } else {
      renderSuggestionsPopover(chatInput.value);
    }
  });

  chatInput.addEventListener("blur", () => {
    setTimeout(hideSuggestions, 150);
  });

  chatInput.addEventListener("keydown", (evt) => {
    const isOpen = !suggestionsPopover.classList.contains("hidden") && state.suggestions.length > 0;
    if (!isOpen) return;
    if (evt.key === "ArrowDown") {
      evt.preventDefault();
      state.activeSuggestionIdx = (state.activeSuggestionIdx + 1) % state.suggestions.length;
      renderSuggestionsPopover(chatInput.value);
    } else if (evt.key === "ArrowUp") {
      evt.preventDefault();
      state.activeSuggestionIdx =
        (state.activeSuggestionIdx - 1 + state.suggestions.length) % state.suggestions.length;
      renderSuggestionsPopover(chatInput.value);
    } else if (evt.key === "Escape") {
      evt.preventDefault();
      hideSuggestions();
    } else if (evt.key === "Tab" && state.activeSuggestionIdx >= 0) {
      evt.preventDefault();
      applySuggestionToInput(state.suggestions[state.activeSuggestionIdx]);
    } else if (evt.key === "Enter" && state.activeSuggestionIdx >= 0) {
      const activeItem = state.suggestions[state.activeSuggestionIdx];
      if (chatInput.value.trim().toLowerCase() !== activeItem.label.toLowerCase()) {
        evt.preventDefault();
        applySuggestionToInput(activeItem);
      }
    }
  });

  document.querySelectorAll(".quick-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const prompt = chip.getAttribute("data-prompt") || "";
      const sugId = chip.getAttribute("data-suggestion-id") || null;
      hideSuggestions();
      chatInput.value = "";
      if (looksLikeFormulaInput(prompt, sugId)) {
        promptFormulaConfirmation(prompt);
      } else {
        runChatOrBatch(prompt, sugId);
      }
    });
  });

  btnClearChat.addEventListener("click", () => {
    const first = chatFeed.firstElementChild;
    chatFeed.innerHTML = "";
    if (first) chatFeed.appendChild(first);
  });

  // ---------- 8. Chat Submission, Open Interactive Replies, Formula Confirmation & Batch ----------
  function looksLikeFormulaInput(text, suggestionId) {
    if (suggestionId === "custom_formula") return true;
    if (suggestionId && suggestionId !== "custom_formula") return false;
    const s = (text || "").trim();
    if (!s) return false;
    // Conversational questions, greetings, help, dashboard commands & out-of-scope queries ALWAYS go to open chat
    if (
      /^(?:what|why|how|who|when|where|explain|define|tell\s+me|help|hi|hello|hey|good\s+(?:morning|afternoon|evening)|can\s+you|could\s+you|open\s+(?:the\s+)?dashboard|show\s+(?:the\s+)?dashboard)\b/i.test(
        s
      )
    ) {
      return false;
    }
    if (/\b(?:crop\s+yield|wheat\s+yield|tons?\s*\/\s*ha|forecast|sentinel|ndvi|groundwater|bias[\s-]?correct)\b/i.test(s)) {
      return false;
    }
    const exactKnown = state.suggestions.find(
      (it) => it.id !== "custom_formula" && it.label.toLowerCase() === s.toLowerCase()
    );
    if (exactKnown) return false;
    if (/^(?:please\s+)?(?:calculate\s+|compute\s+)?(?:divide|multiply|subtract|add)\s+/i.test(s)) return true;
    if (/^(?:please\s+)?(?:calculate\s+|compute\s+)?(?:the\s+)?ratio\s+(?:of|between)\s+/i.test(s)) return true;
    if (/^(?:please\s+)?(?:calculate\s+|compute\s+|run\s+|evaluate\s+)?(?:custom\s+)?formula\b/i.test(s)) return true;
    // Strip ISO dates AND trailing parenthetical acronyms like "(AETI)" or "(CU / DUlq)" in prose commands
    let cleaned = s.replace(/\b(?:from\s+)?20\d{2}-\d{2}-\d{2}(?:\s+to\s+20\d{2}-\d{2}-\d{2})?\b/gi, "");
    if (/^(?:calculate|compute|show|get|recommend|analyze|list|search)\s+[a-z\s]+\([^)]*\)/i.test(cleaned)) {
      return false;
    }
    return /[+\-*/]|\*\*|\b(?:clip|where|sqrt|log|exp|abs|min|max)\s*\(/i.test(cleaned);
  }

  function formatConversationalMarkdown(text) {
    const raw = String(text || "");
    const lines = raw.split(/\r?\n/);
    const htmlParts = [];
    let inList = false;

    const inlineFormat = (line) => {
      const formatted = escapeHtml(line)
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
        .replace(/\*([^*]+)\*/g, "<em>$1</em>");
      return window.WaPORPixelInspector && window.WaPORPixelInspector.formatEvidenceTagsHtml
        ? window.WaPORPixelInspector.formatEvidenceTagsHtml(formatted)
        : formatted;
    };

    lines.forEach((rawLine) => {
      const line = rawLine.trim();
      if (!line) {
        if (inList) {
          htmlParts.push("</ul>");
          inList = false;
        }
        return;
      }
      if (/^[•\-*]\s+/.test(line)) {
        if (!inList) {
          htmlParts.push("<ul>");
          inList = true;
        }
        htmlParts.push(`<li>${inlineFormat(line.replace(/^[•\-*]\s+/, ""))}</li>`);
      } else {
        if (inList) {
          htmlParts.push("</ul>");
          inList = false;
        }
        htmlParts.push(`<p>${inlineFormat(line)}</p>`);
      }
    });
    if (inList) htmlParts.push("</ul>");
    return htmlParts.join("");
  }

  async function executeSuggestedAction(action) {
    if (!action) return;
    hideSuggestions();
    if (action.action_type === "open_dashboard") {
      if (window.WaPORDashboard) window.WaPORDashboard.open();
      return;
    }
    if (action.action_type === "activate_tool") {
      selectionEngine.activateTool(action.tool || "polygon");
      return;
    }
    if (action.action_type === "load_sample_and_run") {
      if (!state.sampleAreas.length) {
        await refreshAreasDropdown();
      }
      const sample =
        state.sampleAreas.find((s) => s.id === action.sample_id) || state.sampleAreas[0] || null;
      if (sample) {
        await addStudyArea(sample.geometry, sample.name, null);
      }
      if (action.prompt) {
        if (action.suggestion_id === "custom_formula") {
          promptFormulaConfirmation(action.prompt);
        } else {
          runChatOrBatch(action.prompt, action.suggestion_id || null);
        }
      }
      return;
    }
    if (action.prompt) {
      if (action.suggestion_id === "custom_formula") {
        promptFormulaConfirmation(action.prompt);
      } else {
        runChatOrBatch(action.prompt, action.suggestion_id || null);
      }
    }
  }

  chatForm.addEventListener("submit", (evt) => {
    evt.preventDefault();
    const text = chatInput.value.trim();
    if (!text) return;
    hideSuggestions();
    const sugId = state.selectedSuggestionId;
    const sugObj = state.selectedSuggestionObj;
    chatInput.value = "";
    state.selectedSuggestionId = null;
    state.selectedSuggestionObj = null;

    if (sugObj && sugObj.equation_id && sugObj.computable_mode !== "spatial") {
      promptParameterizedEquationCard(sugObj);
    } else if (looksLikeFormulaInput(text, sugId)) {
      const exprText = sugId === "custom_formula" && /e\.g\.\s*AETI\s*\/\s*RET/i.test(text) ? "AETI / RET" : text;
      promptFormulaConfirmation(exprText);
    } else {
      runChatOrBatch(text, sugId);
    }
  });

  function substituteEquationParams(templateStr, valuesMap) {
    let out = String(templateStr || "");
    Object.entries(valuesMap || {}).forEach(([sym, val]) => {
      out = out.split(`{${sym}}`).join(String(val));
    });
    return out;
  }

  async function promptParameterizedEquationCard(item) {
    const info = item.info || item;
    const params = Array.isArray(info.parameters) ? info.parameters : [];
    const formulaTpl = info.formula_engine || (item.default_params && item.default_params.formula) || "";
    const paramValues = {};
    params.forEach((p) => {
      paramValues[p.symbol] = p.default !== undefined && p.default !== null ? p.default : 1.0;
    });

    appendUserMessage(item.label || info.name);
    const wrap = document.createElement("div");
    wrap.className = "msg msg-assistant";
    const bubble = document.createElement("div");
    bubble.className = "msg-bubble";
    wrap.appendChild(bubble);
    chatFeed.appendChild(wrap);

    const selAreas = getSelectedAreas();
    const scopeHint =
      selAreas.length >= 2
        ? `Will run on ${selAreas.length} selected areas (1 job per area) with combined table & exports.`
        : selAreas.length === 1
        ? `Target area: ${selAreas[0].name}`
        : "Select or draw at least one study area on the map before confirming.";

    const paramsGridHtml = params.length
      ? `<div class="eq-param-grid">${params
          .map(
            (p) => `
            <div class="eq-param-field">
              <label for="eqParam_${escapeHtml(p.symbol)}">
                <span class="mono">${escapeHtml(p.symbol)}</span> (${escapeHtml(p.unit || "val")})
              </label>
              <input
                id="eqParam_${escapeHtml(p.symbol)}"
                class="eq-param-input"
                type="number"
                data-param-symbol="${escapeHtml(p.symbol)}"
                value="${escapeHtml(String(paramValues[p.symbol]))}"
                ${p.min !== undefined ? `min="${escapeHtml(String(p.min))}"` : ""}
                ${p.max !== undefined ? `max="${escapeHtml(String(p.max))}"` : ""}
                step="${escapeHtml(String(p.step || 0.01))}"
                title="${escapeHtml(p.note || p.name)}"
              />
              <span>${escapeHtml(p.name)}</span>
            </div>`
          )
          .join("")}</div>`
      : "";

    const initialExpr = substituteEquationParams(formulaTpl, paramValues);
    const varsHtml = (info.required_wapor_vars || item.source_variables || []).join(", ");

    bubble.innerHTML = `
      <div class="result-head">
        <div>
          <div class="result-title">${escapeHtml(info.name || item.label)}</div>
          <div class="result-sub">${escapeHtml(scopeHint)}</div>
        </div>
        <span class="suggestion-badges">
          <button type="button" class="suggestion-info-btn btn-card-eq-info" title="View full explanation &amp; source" aria-label="View equation details and source">i</button>
          <span class="badge badge-derived">DERIVED</span>
        </span>
      </div>
      <div class="confirm-card">
        <div class="result-sub"><strong>Equation:</strong> <span class="mono">${escapeHtml(info.formula_display || item.formula || "")}</span></div>
        ${paramsGridHtml}
        <div class="result-sub"><strong>Executable raw-WaPOR formula:</strong></div>
        <div class="confirm-formula-code eq-live-formula-preview">${escapeHtml(initialExpr)}</div>
        <div class="result-sub"><strong>Raw WaPOR v3 inputs:</strong> ${escapeHtml(varsHtml || "Raw FAO WaPOR v3")} · <strong>Unit:</strong> ${escapeHtml(info.unit || item.unit || "")}</div>
        <div class="eq-inline-source">
          <span><strong>Source:</strong> ${escapeHtml(info.source_citation || "FAO WaPOR v3")}</span>
        </div>
        <div class="confirm-actions">
          <select class="mode-select" aria-label="Evaluation mode">
            <option value="raster" selected>Per-pixel Map + Series (raster)</option>
            <option value="timeseries">Area Mean Only (timeseries)</option>
          </select>
          <button type="button" class="btn btn-primary btn-confirm-run">Confirm &amp; Run</button>
          <button type="button" class="btn btn-outline btn-confirm-edit">Edit Formula</button>
        </div>
      </div>
    `;

    const previewEl = bubble.querySelector(".eq-live-formula-preview");
    const modeSel = bubble.querySelector(".mode-select");
    const btnConfirm = bubble.querySelector(".btn-confirm-run");
    const btnEdit = bubble.querySelector(".btn-confirm-edit");
    const btnCardInfo = bubble.querySelector(".btn-card-eq-info");

    btnCardInfo.addEventListener("click", () => openEquationInfoModal(item));

    const getCurrentExpr = () => {
      bubble.querySelectorAll(".eq-param-input").forEach((inp) => {
        const sym = inp.getAttribute("data-param-symbol");
        if (sym) paramValues[sym] = inp.value.trim() === "" ? "0" : inp.value.trim();
      });
      return substituteEquationParams(formulaTpl, paramValues);
    };

    bubble.querySelectorAll(".eq-param-input").forEach((inp) => {
      inp.addEventListener("input", () => {
        previewEl.textContent = getCurrentExpr();
      });
    });

    btnEdit.addEventListener("click", () => {
      chatInput.value = getCurrentExpr();
      chatInput.focus();
    });

    btnConfirm.addEventListener("click", async () => {
      const exprToRun = getCurrentExpr();
      btnConfirm.disabled = true;
      btnEdit.disabled = true;
      const chosenMode = modeSel.value || "raster";
      const currentSel = getSelectedAreas();
      if (!currentSel.length) {
        btnConfirm.disabled = false;
        btnEdit.disabled = false;
        runChatOrBatch(item.label || info.name, item.id);
        return;
      }
      if (currentSel.length >= 2) {
        await executeBatchRun({
          areas: currentSel,
          job_type: "custom_formula",
          params: {
            formula: exprToRun,
            level: levelSelect.value || "L3",
            frequency: "D",
            start: startDateInput.value || "2024-11-21",
            end: endDateInput.value || "2025-05-31",
            mode: chosenMode,
          },
          title: `${info.code || "Equation"}: ${exprToRun}`,
          user_prompt: `${info.name} (${exprToRun})`,
        });
      } else {
        await executeConfirmedFormula(exprToRun, `${info.name} [${info.formula_display}]`, chosenMode, currentSel[0]);
      }
    });

    scrollFeedBottom();
  }

  async function promptFormulaConfirmation(rawFormulaText) {
    appendUserMessage(rawFormulaText);
    const wrap = document.createElement("div");
    wrap.className = "msg msg-assistant";
    const bubble = document.createElement("div");
    bubble.className = "msg-bubble";
    bubble.innerHTML = `<div class="result-sub">Validating formula against raw FAO WaPOR v3 catalog...</div>`;
    wrap.appendChild(bubble);
    chatFeed.appendChild(wrap);
    scrollFeedBottom();

    try {
      const resp = await fetch("/analyze/formula/parse", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          formula: rawFormulaText,
          level: levelSelect.value || "L3",
          frequency: "D",
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        bubble.innerHTML = "";
        bubble.appendChild(
          buildAdviceElement(
            data.advice || {
              code: data.code || "FORMULA_ERROR",
              reason: data.reason || data.detail || "Formula validation failed.",
              suggestion: data.suggestion || "Check variable names and allowed math functions.",
            }
          )
        );
        scrollFeedBottom();
        return;
      }

      const selAreas = getSelectedAreas();
      const scopeHint =
        selAreas.length >= 2
          ? `Will run on ${selAreas.length} selected areas (1 job per area) with combined table & exports.`
          : selAreas.length === 1
          ? `Target area: ${selAreas[0].name}`
          : "Select or draw at least one study area before running.";

      const inputsList = Object.entries(data.input_units || {})
        .map(([code, unit]) => `${code} (${unit})`)
        .join(", ");

      bubble.innerHTML = `
        <div class="result-head">
          <div>
            <div class="result-title">Confirm Custom Formula</div>
            <div class="result-sub">${escapeHtml(scopeHint)}</div>
          </div>
          <span class="badge badge-derived">DERIVED</span>
        </div>
        <div class="confirm-card">
          <div class="result-sub"><strong>Parsed formula:</strong></div>
          <div class="confirm-formula-code">${escapeHtml(data.formula_normalized)}</div>
          <div class="result-sub"><strong>Raw WaPOR v3 inputs:</strong> ${escapeHtml(inputsList || (data.source_variables || []).join(", "))}</div>
          <div class="result-sub"><strong>Output unit:</strong> ${escapeHtml(data.unit || "user-defined, check units")}</div>
          <div class="confirm-actions">
            <select class="mode-select" aria-label="Evaluation mode">
              <option value="raster" selected>Per-pixel Map + Series (raster)</option>
              <option value="timeseries">Area Mean Only (timeseries)</option>
            </select>
            <button type="button" class="btn btn-primary btn-confirm-run">Confirm &amp; Run</button>
            <button type="button" class="btn btn-outline btn-confirm-edit">Edit</button>
          </div>
        </div>
      `;

      const modeSel = bubble.querySelector(".mode-select");
      const btnConfirm = bubble.querySelector(".btn-confirm-run");
      const btnEdit = bubble.querySelector(".btn-confirm-edit");

      btnEdit.addEventListener("click", () => {
        chatInput.value = data.formula_normalized;
        chatInput.focus();
      });

      btnConfirm.addEventListener("click", async () => {
        btnConfirm.disabled = true;
        btnEdit.disabled = true;
        const chosenMode = modeSel.value || "raster";
        const currentSel = getSelectedAreas();
        if (currentSel.length >= 2) {
          await executeBatchRun({
            areas: currentSel,
            job_type: "custom_formula",
            params: {
              formula: data.formula_normalized,
              level: levelSelect.value || "L3",
              frequency: "D",
              start: startDateInput.value || "2024-11-21",
              end: endDateInput.value || "2025-05-31",
              mode: chosenMode,
            },
            title: `Batch Formula: ${data.formula_normalized}`,
            user_prompt: rawFormulaText,
          });
        } else {
          await executeConfirmedFormula(data.formula_normalized, rawFormulaText, chosenMode, currentSel[0] || null);
        }
      });

      scrollFeedBottom();
    } catch (err) {
      bubble.innerHTML = `<div class="error-box">${escapeHtml(err.message)}</div>`;
      scrollFeedBottom();
    }
  }

  async function executeConfirmedFormula(normalizedFormula, rawTyped, mode, singleArea) {
    const card = createAssistantCard(
      `Custom Formula: ${normalizedFormula}`,
      `Evaluating (${mode}) via MCP compute_custom_formula...`
    );
    try {
      const resp = await fetch("/analyze/formula", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          area_id: singleArea ? singleArea.dbId : null,
          region: singleArea ? singleArea.geometry : null,
          formula: normalizedFormula,
          level: levelSelect.value || "L3",
          frequency: "D",
          start: startDateInput.value || "2024-11-21",
          end: endDateInput.value || "2025-05-31",
          mode,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        if (data.advice) {
          card.setAdvice(data.advice);
          return;
        }
        throw new Error(data.detail || "Could not start custom formula job.");
      }

      card.setHeader(
        `Custom Formula: ${normalizedFormula}`,
        `MCP tool: compute_custom_formula · Mode: ${mode} · Typed: ${rawTyped}`,
        true
      );
      await streamJobEvents(data.job_id, (stepMsg) => card.addStep(stepMsg));

      const [statusResp, resResp] = await Promise.all([
        fetch(`/jobs/${data.job_id}`),
        fetch(`/jobs/${data.job_id}/result?format=json`),
      ]);
      const statusData = await statusResp.json();
      if (statusData.status === "failed") {
        const parsedAdvice = tryParseAdvice(statusData.error);
        if (parsedAdvice) {
          card.setAdvice(parsedAdvice);
          return;
        }
        throw new Error(statusData.error || "Formula job failed.");
      }
      const resultData = await resResp.json();
      const onMap = mode === "raster" ? await drawJobOnMap(data.job_id, `Formula: ${normalizedFormula}`) : false;
      card.renderResult(
        data.job_id,
        "custom_formula",
        statusData,
        resultData,
        data.exports || {},
        onMap,
        singleArea ? singleArea.name : "Study Area"
      );
    } catch (err) {
      card.setError(err.message);
    }
  }

  async function runChatOrBatch(message, suggestionId) {
    appendUserMessage(message);
    const selAreas = getSelectedAreas();
    if (selAreas.length >= 2) {
      await executeBatchRun({
        areas: selAreas,
        message,
        suggestion_id: suggestionId,
        title: `Multi-Area Analysis (${selAreas.length} areas)`,
        user_prompt: message,
      });
      return;
    }

    const activeArea = selAreas[0] || getFocusedArea();
    const card = createAssistantCard("Planning analysis...", "Working");

    try {
      const curStatSel = pxWholeStatSelect && pxWholeStatSelect.value && pxWholeStatSelect.value !== "all" ? pxWholeStatSelect.value : "mean";
      const activeFKey = activeArea ? (activeArea.dbId || activeArea.uid || activeArea.name) : null;
      const resp = await fetch("/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          message,
          suggestion_id: suggestionId,
          area_id: activeArea ? activeArea.dbId : null,
          region: activeArea ? activeArea.geometry : null,
          level: levelSelect.value || "L3",
          start: startDateInput.value || "2024-11-21",
          end: endDateInput.value || "2025-05-31",
          session_id: SESSION_ID,
          active_variable: state.activeVariable,
          active_stat: curStatSel,
          active_mode: "whole_selected_period",
          field_key: activeFKey,
          field_name: activeArea ? activeArea.name : null,
          loaded_variables: state.loadedVariables,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        if (data.advice) {
          card.setAdvice(data.advice);
          return;
        }
        throw new Error(data.detail || "Could not start analysis.");
      }

      // Open interactive chat direct reply, out-of-scope correction, or missing-area guidance
      if (data.reply_mode === "direct_reply" || data.reply_mode === "need_area") {
        card.renderConversationalReply(data);
        return;
      }

      const intent = data.matched_intent || {};
      card.setHeader(
        intent.label || data.job_type,
        `MCP tool: ${intent.mcp_tool || data.job_type} · ${intent.one_line_explanation || ""}`,
        Boolean(intent.is_derived)
      );
      if (data.correction_note) {
        card.setCorrectionNote(data.correction_note);
      }

      await streamJobEvents(data.job_id, (stepMsg) => card.addStep(stepMsg));

      const [statusResp, resResp] = await Promise.all([
        fetch(`/jobs/${data.job_id}`),
        fetch(`/jobs/${data.job_id}/result?format=json`),
      ]);
      const statusData = await statusResp.json();
      if (statusData.status === "failed") {
        const parsedAdvice = tryParseAdvice(statusData.error);
        if (parsedAdvice) {
          card.setAdvice(parsedAdvice);
          return;
        }
        throw new Error(statusData.error || "Job failed.");
      }
      const resultData = await resResp.json();
      const onMap = await drawJobOnMap(data.job_id, intent.label || data.job_type);
      card.renderResult(
        data.job_id,
        data.job_type,
        statusData,
        resultData,
        data.exports || {},
        onMap,
        activeArea ? activeArea.name : "Catalog / Global"
      );
    } catch (err) {
      card.setError(err.message);
    }
  }

  async function executeBatchRun(cfg) {
    const areas = cfg.areas || [];
    const card = createAssistantCard(
      cfg.title || `Multi-Area Batch (${areas.length} areas)`,
      `Launching 1 tracked job per area across ${areas.length} areas...`
    );

    try {
      const payload = {
        areas: areas.map((a) => ({ area_id: a.dbId || null, name: a.name, region: a.geometry })),
        level: levelSelect.value || "L3",
        start: startDateInput.value || "2024-11-21",
        end: endDateInput.value || "2025-05-31",
        user_prompt: cfg.user_prompt || cfg.message || "",
      };
      if (cfg.job_type) payload.job_type = cfg.job_type;
      if (cfg.params) payload.params = cfg.params;
      if (cfg.message) payload.message = cfg.message;
      if (cfg.suggestion_id) payload.suggestion_id = cfg.suggestion_id;

      const resp = await fetch("/analyze/batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const launch = await resp.json();
      if (!resp.ok) {
        if (launch.advice) {
          card.setAdvice(launch.advice);
          return;
        }
        throw new Error(launch.detail || "Could not launch multi-area batch.");
      }

      if (launch.reply_mode === "direct_reply" || launch.reply_mode === "need_area") {
        card.renderConversationalReply(launch);
        return;
      }

      const batchId = launch.batch_id;
      const intent = launch.matched_intent || {};
      const titleLbl =
        cfg.job_type === "custom_formula"
          ? `Batch Formula: ${cfg.params.formula}`
          : intent.label || launch.job_type;
      card.setHeader(
        `${titleLbl} (${launch.area_count} Areas)`,
        `MCP tool: ${launch.mcp_tool_name || launch.job_type} · Batch ${batchId}`,
        Boolean(intent.is_derived || cfg.job_type === "custom_formula" || launch.job_type === "derived")
      );
      if (launch.correction_note) {
        card.setCorrectionNote(launch.correction_note);
      }
      card.addStep(`Spawned ${launch.area_count} jobs (${launch.job_ids.join(", ")}).`);

      // Poll GET /batches/{batch_id} until all child jobs settle
      let batchState = null;
      let lastCompleted = -1;
      for (let attempt = 0; attempt < 360; attempt++) {
        const pollResp = await fetch(`/batches/${batchId}`);
        if (!pollResp.ok) throw new Error("Could not fetch batch status.");
        batchState = await pollResp.json();
        if (batchState.completed_count !== lastCompleted) {
          lastCompleted = batchState.completed_count;
          card.addStep(`Progress: ${batchState.completed_count}/${batchState.area_count} areas completed...`);
        }
        if (["completed", "failed", "partial"].includes(batchState.status)) {
          break;
        }
        await new Promise((r) => setTimeout(r, 250));
      }

      if (!batchState || batchState.status === "failed") {
        throw new Error(
          (batchState && batchState.jobs && batchState.jobs[0] && batchState.jobs[0].error) ||
            "All jobs in batch failed."
        );
      }

      // Draw every completed area's raster overlay onto the map
      let drewAny = false;
      for (const j of batchState.jobs || []) {
        if (j.status === "completed") {
          const ok = await drawJobOnMap(j.job_id, `${j.area_name}: ${titleLbl}`, true);
          if (ok) drewAny = true;
        }
      }
      if (drewAny) zoomToAreas(areas);

      card.renderBatchResult(batchState, areas, drewAny);
    } catch (err) {
      card.setError(err.message);
    }
  }

  function tryParseAdvice(errStr) {
    if (!errStr || typeof errStr !== "string") return null;
    const trimmed = errStr.trim();
    if (!trimmed.startsWith("{")) return null;
    try {
      const obj = JSON.parse(trimmed);
      if (obj && obj.code && obj.reason && obj.suggestion) return obj;
    } catch (_e) {
      return null;
    }
    return null;
  }

  function buildAdviceElement(advice) {
    const box = document.createElement("div");
    box.className = "advice-card";
    const copyText = advice.copyable_snippet
      ? advice.copyable_snippet
      : `${advice.reason}\n${advice.suggestion}`;

    box.innerHTML = `
      <div class="advice-head">
        <strong>Advice</strong>
        <span class="badge badge-derived">${escapeHtml(advice.code || "ADVICE")}</span>
      </div>
      <div><strong>Reason:</strong> ${escapeHtml(advice.reason || "")}</div>
      <div style="margin-top:4px"><strong>Suggestion:</strong> ${escapeHtml(advice.suggestion || "")}</div>
      ${advice.copyable_snippet ? `<pre class="advice-snippet">${escapeHtml(advice.copyable_snippet)}</pre>` : ""}
      <button type="button" class="btn btn-outline copy-advice-btn">Copy</button>
    `;

    const copyBtn = box.querySelector(".copy-advice-btn");
    copyBtn.addEventListener("click", async () => {
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(copyText);
        }
        copyBtn.textContent = "Copied!";
        setTimeout(() => {
          copyBtn.textContent = "Copy";
        }, 1600);
      } catch (_e) {
        copyBtn.textContent = "Copied";
      }
    });
    return box;
  }

  function streamJobEvents(jobId, onStep) {
    return new Promise((resolve) => {
      const es = new EventSource(`/jobs/${jobId}/events`);
      es.onmessage = (evt) => {
        try {
          const msg = JSON.parse(evt.data);
          if (msg.type === "step" && msg.message) onStep(msg.message);
          else if (msg.type === "done") {
            es.close();
            resolve(msg);
          }
        } catch (_err) {
          // ignore keep-alives
        }
      };
      es.onerror = () => {
        es.close();
        resolve({ status: "closed" });
      };
    });
  }

  function appendUserMessage(text) {
    const wrap = document.createElement("div");
    wrap.className = "msg msg-user";
    wrap.innerHTML = `<div class="msg-bubble">${escapeHtml(text)}</div>`;
    chatFeed.appendChild(wrap);
    scrollFeedBottom();
  }

  function appendInfoMessage(text) {
    const wrap = document.createElement("div");
    wrap.className = "msg msg-assistant";
    wrap.innerHTML = `<div class="msg-bubble"><div class="result-sub">${escapeHtml(text)}</div></div>`;
    chatFeed.appendChild(wrap);
    scrollFeedBottom();
  }

  function appendErrorMessage(text) {
    const wrap = document.createElement("div");
    wrap.className = "msg msg-assistant";
    wrap.innerHTML = `<div class="msg-bubble"><div class="error-box">${escapeHtml(text)}</div></div>`;
    chatFeed.appendChild(wrap);
    scrollFeedBottom();
  }

  function buildThemedChartOptions(tc) {
    return {
      responsive: true,
      maintainAspectRatio: false,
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
        x: {
          ticks: { maxTicksLimit: 6, color: tc.text, font: { family: "JetBrains Mono", size: 10 } },
          grid: { color: tc.grid },
        },
        y: {
          ticks: { color: tc.text, font: { family: "JetBrains Mono", size: 10 } },
          grid: { color: tc.grid },
        },
      },
    };
  }

  function createAssistantCard(initialTitle, initialSub) {
    const wrap = document.createElement("div");
    wrap.className = "msg msg-assistant";
    const bubble = document.createElement("div");
    bubble.className = "msg-bubble";

    const head = document.createElement("div");
    head.className = "result-head";
    const titleBox = document.createElement("div");
    const titleEl = document.createElement("div");
    titleEl.className = "result-title";
    titleEl.textContent = initialTitle;
    const subEl = document.createElement("div");
    subEl.className = "result-sub";
    subEl.textContent = initialSub;
    titleBox.append(titleEl, subEl);

    const badgeWrap = document.createElement("div");
    badgeWrap.className = "suggestion-badges";
    const badgeEl = document.createElement("span");
    badgeEl.className = "badge badge-raw";
    badgeEl.textContent = "RUNNING";
    badgeWrap.appendChild(badgeEl);
    head.append(titleBox, badgeWrap);

    const correctionSlot = document.createElement("div");
    const stepLog = document.createElement("div");
    stepLog.className = "step-log";
    const bodyArea = document.createElement("div");

    bubble.append(head, correctionSlot, stepLog, bodyArea);
    wrap.appendChild(bubble);
    chatFeed.appendChild(wrap);
    scrollFeedBottom();

    return {
      setHeader(title, sub, isDerived) {
        titleEl.textContent = title;
        subEl.textContent = sub;
        badgeEl.textContent = isDerived ? "Derived signal" : "WaPOR observation";
        badgeEl.className = `evidence-badge ${isDerived ? "evidence-derived" : "evidence-wapor"}`;
        badgeEl.setAttribute("data-evidence-type", isDerived ? "Derived signal" : "WaPOR observation");
      },
      setCorrectionNote(note) {
        if (!note) return;
        correctionSlot.innerHTML = `<div class="correction-pill">${escapeHtml(note)}</div>`;
      },
      renderConversationalReply(data) {
        stepLog.classList.add("hidden");
        const isOos = Boolean(data.out_of_scope_id);
        const isNeedArea = data.reply_mode === "need_area";
        titleEl.textContent = data.title || "WaPOR Assistant";
        subEl.textContent = isOos
          ? "Capability boundary & raw FAO WaPOR v3 alternative"
          : isNeedArea
          ? "Select, draw, or load a sample study area to continue"
          : "Interactive FAO WaPOR v3 Assistant";
        badgeEl.textContent = isOos ? "GUIDANCE" : isNeedArea ? "AREA NEEDED" : (data.evidence_type || "WaPOR observation");
        badgeEl.className = `badge ${isOos || isNeedArea ? "badge-derived" : "badge-raw"}`;
        if (window.WaPORPixelInspector && data.evidence_type) {
          badgeWrap.innerHTML = window.WaPORPixelInspector.renderEvidenceBadge(data.evidence_type);
        }

        if (data.correction_note) {
          correctionSlot.innerHTML = `<div class="correction-pill">${escapeHtml(data.correction_note)}</div>`;
        }

        bodyArea.innerHTML = `<div class="convo-body">${formatConversationalMarkdown(data.assistant_message)}</div>`;

        const actions = Array.isArray(data.suggested_actions) ? data.suggested_actions : [];
        if (actions.length > 0) {
          const actWrap = document.createElement("div");
          actWrap.className = "convo-actions";
          actions.forEach((act, idx) => {
            const btn = document.createElement("button");
            btn.type = "button";
            const isPrimary =
              act.action_type === "load_sample_and_run" && idx === 0
                ? true
                : act.action_type === "open_dashboard";
            btn.className = "convo-action-btn" + (isPrimary ? " primary-action" : "");
            btn.textContent = act.label || act.prompt || "Run";
            btn.addEventListener("click", () => executeSuggestedAction(act));
            actWrap.appendChild(btn);
          });
          bodyArea.appendChild(actWrap);
        }

        if (data.ui_action === "open_dashboard" && window.WaPORDashboard) {
          window.WaPORDashboard.open();
        } else if (data.ui_action === "open_pixel_to_pixel_mode") {
          openFieldViewForArea(null, { tab: "pixel_data", sourceLabel: "Pixel-to-Pixel Mode" });
        } else if (data.ui_action === "open_field_view") {
          openFieldViewForArea(null, { tab: null, sourceLabel: "Open field view" });
        }
        scrollFeedBottom();
      },
      addStep(msg) {
        const line = document.createElement("div");
        line.textContent = "• " + msg;
        stepLog.appendChild(line);
        scrollFeedBottom();
      },
      setError(errText) {
        badgeEl.textContent = "ERROR";
        badgeEl.className = "badge badge-derived";
        bodyArea.innerHTML = `<div class="error-box">${escapeHtml(errText)}</div>`;
        scrollFeedBottom();
      },
      setAdvice(advice) {
        stepLog.classList.add("hidden");
        badgeEl.textContent = advice.code || "ADVICE";
        badgeEl.className = "badge badge-derived";
        bodyArea.innerHTML = "";
        bodyArea.appendChild(buildAdviceElement(advice));
        scrollFeedBottom();
      },
      renderBatchResult(batchState, areas, drawnOnMap) {
        stepLog.classList.add("hidden");
        const meta = batchState.metadata || {};
        const isDerived = Boolean(meta.is_derived);
        badgeEl.textContent = isDerived ? "Derived signal" : "WaPOR observation";
        badgeEl.className = `evidence-badge ${isDerived ? "evidence-derived" : "evidence-wapor"}`;
        badgeEl.setAttribute("data-evidence-type", isDerived ? "Derived signal" : "WaPOR observation");

        if (drawnOnMap) {
          const mapBadge = document.createElement("span");
          mapBadge.className = "badge badge-map";
          mapBadge.textContent = "ON MAP";
          badgeWrap.prepend(mapBadge);
        }

        const rows = batchState.comparison_rows || [];
        const unitLbl = meta.unit || (rows[0] && rows[0].unit) || "";
        const isWeak = batchState.job_type === "weakpoints";
        const isGrowth = batchState.job_type === "growth_stages";
        const isRec = batchState.job_type === "recommend";

        let metricHdr = unitLbl ? `Mean (${unitLbl.replace("/day", "/d")})` : "Mean";
        let extraHdr = "Range";
        if (isWeak) {
          metricHdr = "CU (%)";
          extraHdr = "DUlq / Zones";
        } else if (isGrowth) {
          metricHdr = "AETI (mm)";
          extraHdr = "T / AETI";
        } else if (isRec) {
          metricHdr = "Version";
          extraHdr = "Level";
        }

        const tableRowsHtml = rows
          .map((r, idx) => {
            const swatchColor = (areas[idx] && areas[idx].color) || AREA_COLORS[idx % AREA_COLORS.length];
            let mVal = r.val_mean != null ? Number(r.val_mean).toFixed(2) : "—";
            let eVal =
              r.val_min != null && r.val_max != null
                ? `${Number(r.val_min).toFixed(2)}–${Number(r.val_max).toFixed(2)}`
                : r.cum_total != null
                ? `${Number(r.cum_total).toFixed(1)} ${r.cum_unit || ""}`
                : "—";
            if (isWeak) {
              mVal = r.cu_pct != null ? `${r.cu_pct}%` : "—";
              eVal = `${r.du_lq_pct != null ? r.du_lq_pct + "%" : "—"} / ${r.weak_zones ?? 0}`;
            } else if (isGrowth) {
              mVal = r.aeti_mm != null ? Number(r.aeti_mm).toFixed(1) : "—";
              eVal = r.t_share_pct != null ? `${r.t_share_pct}%` : "—";
            } else if (isRec) {
              mVal = r.rec_ver ? r.rec_ver.split("(")[0].trim() : "WaPOR v3";
              eVal = r.rec_lvl || "L3";
            }
            const statusBadge =
              r.status === "completed"
                ? ""
                : ` <span class="badge badge-derived" style="margin-left:4px">${escapeHtml(r.status)}</span>`;
            return `
              <tr>
                <td class="area-name-cell" title="${escapeHtml(r.area_name)}"><span class="layer-swatch" style="display:inline-block;margin-right:5px;vertical-align:middle;background:${swatchColor}"></span>${escapeHtml(r.area_name)}${statusBadge}</td>
                <td class="num">${r.area_ha != null ? Number(r.area_ha).toFixed(1) : "—"}</td>
                <td class="num">${escapeHtml(mVal)}</td>
                <td class="num">${escapeHtml(eVal)}</td>
              </tr>
            `;
          })
          .join("");

        let html = `
          <div class="batch-table-wrap">
            <table class="batch-table" aria-label="Combined multi-area comparison results">
              <thead>
                <tr>
                  <th>Study Area</th>
                  <th style="text-align:right">Ha</th>
                  <th style="text-align:right">${escapeHtml(metricHdr)}</th>
                  <th style="text-align:right">${escapeHtml(extraHdr)}</th>
                </tr>
              </thead>
              <tbody>${tableRowsHtml}</tbody>
            </table>
          </div>
        `;

        const combSeries = batchState.combined_series || [];
        const chartCanvasId = `chart_batch_${batchState.batch_id}`;
        if (combSeries.length > 1) {
          html += `<div class="chart-box"><canvas id="${chartCanvasId}"></canvas></div>`;
        }

        const srcVars = (meta.source_variables || []).join(", ") || "FAO WaPOR v3";
        const periodTxt =
          meta.period_start && meta.period_end ? `${meta.period_start} → ${meta.period_end}` : "Batch run";
        const formulaTxt = meta.formula || "";
        html += `<div class="provenance-box"><strong>Areas:</strong> ${batchState.area_count} (1 job/area) · <strong>Source:</strong> ${escapeHtml(srcVars)} · <strong>Period:</strong> ${escapeHtml(periodTxt)} · <strong>is_derived:</strong> ${isDerived ? "true" : "false"}${formulaTxt ? `<br><strong>Formula:</strong> ${escapeHtml(formulaTxt)}` : ""}</div>`;

        const ex = batchState.exports || {};
        const batchDashId = window.WaPORDashboard
          ? window.WaPORDashboard.recordBatchResult({
              batchState,
              areas,
              title: titleEl.textContent.replace(/\s*\(\d+\s+Areas\)$/, ""),
            })
          : null;

        html += `
          <div class="export-bar">
            <span class="export-label">Export All Areas:</span>
            <a class="export-btn" href="${ex.geojson || `/batches/${batchState.batch_id}/export?format=geojson`}" download>GeoJSON</a>
            <a class="export-btn" href="${ex.geotiff || `/batches/${batchState.batch_id}/export?format=geotiff`}" download>GeoTIFF</a>
            <a class="export-btn" href="${ex.xlsx || `/batches/${batchState.batch_id}/export?format=xlsx`}" download>Excel (.xlsx)</a>
            ${batchDashId ? `<button type="button" class="dash-inspect-btn" data-dash-id="${escapeHtml(batchDashId)}">Inspect in Dashboard</button>` : ""}
          </div>
        `;

        bodyArea.innerHTML = html;
        const dashBtnBatch = bodyArea.querySelector(".dash-inspect-btn");
        if (dashBtnBatch && window.WaPORDashboard) {
          dashBtnBatch.addEventListener("click", () => window.WaPORDashboard.open(batchDashId));
        }

        if (combSeries.length > 1 && typeof Chart !== "undefined") {
          const canvas = document.getElementById(chartCanvasId);
          if (canvas) {
            const tc = getChartThemeColors();
            const datasets = (batchState.area_names || []).map((nm, idx) => {
              const col = (areas[idx] && areas[idx].color) || AREA_COLORS[idx % AREA_COLORS.length];
              return {
                label: nm,
                data: combSeries.map((pt) => pt.values[nm]),
                borderColor: col,
                backgroundColor: col,
                borderWidth: 2,
                fill: false,
                tension: 0.25,
                pointRadius: 2.5,
              };
            });
            state.charts[batchState.batch_id] = new Chart(canvas.getContext("2d"), {
              type: "line",
              data: {
                labels: combSeries.map((pt) => pt.start_date),
                datasets,
              },
              options: buildThemedChartOptions(tc),
            });
          }
        }
        scrollFeedBottom();
      },
      renderResult(jobId, jobType, statusData, res, exportsMap, drawnOnMap, areaName) {
        stepLog.classList.add("hidden");
        const meta = statusData.metadata || {};
        const isDerived = Boolean(meta.is_derived ?? res.is_derived);
        badgeEl.textContent = isDerived ? "Derived signal" : "WaPOR observation";
        badgeEl.className = `evidence-badge ${isDerived ? "evidence-derived" : "evidence-wapor"}`;
        badgeEl.setAttribute("data-evidence-type", isDerived ? "Derived signal" : "WaPOR observation");

        // Track loaded raw WaPOR v3 variables for context-aware stats suggestions & Pixel Inspector
        const loadedVar = res.variable || (Array.isArray(res.source_variables) && res.source_variables[0]) || null;
        if (loadedVar && /^L[123]-/i.test(String(loadedVar))) {
          state.activeVariable = String(loadedVar).toUpperCase();
          if (!state.loadedVariables.includes(state.activeVariable)) {
            state.loadedVariables.push(state.activeVariable);
          }
        }
        if (Array.isArray(res.source_variables)) {
          res.source_variables.forEach((sv) => {
            const up = String(sv || "").toUpperCase();
            if (/^L[123]-/i.test(up) && !state.loadedVariables.includes(up)) {
              state.loadedVariables.push(up);
            }
          });
        }

        if (drawnOnMap) {
          const mapBadge = document.createElement("span");
          mapBadge.className = "badge badge-map";
          mapBadge.textContent = "ON MAP";
          badgeWrap.prepend(mapBadge);
        }

        const kpis = extractKpis(jobType, res);
        const singleDashId = window.WaPORDashboard
          ? window.WaPORDashboard.recordSingleResult({
              jobId,
              jobType,
              title: titleEl.textContent || jobType,
              areaName: areaName || "Selected Study Area",
              statusData,
              res,
              exportsMap,
              kpis,
            })
          : null;
        let html = "";
        if (kpis.length > 0) {
          html += `<div class="kpi-grid">${kpis
            .map(
              (k) => `
            <div class="kpi-card">
              <div class="kpi-label">${escapeHtml(k.label)}</div>
              <div class="kpi-value">${escapeHtml(String(k.value))}</div>
              <div class="kpi-unit">${escapeHtml(k.unit || "")}</div>
            </div>`
            )
            .join("")}</div>`;
        }

        if (res.conversational_summary) {
          html += `<div class="convo-body" style="margin:6px 0">${formatConversationalMarkdown(res.conversational_summary)}</div>`;
        } else if (res.plain_definition) {
          html += `<div class="result-sub" style="margin:6px 0">${escapeHtml(res.plain_definition)}</div>`;
        } else if (res.recommendation && (res.recommendation.level_rationale || res.recommendation.rationale)) {
          html += `<div class="result-sub" style="margin:6px 0">${escapeHtml(
            res.recommendation.level_rationale || res.recommendation.rationale
          )}</div>`;
        }

        // Per-pixel-per-period map band switcher
        const bucketSelId = `bucket_sel_${jobId}`;
        if (jobType === "raster_stats" && Array.isArray(res.period_buckets) && res.period_buckets.length > 0) {
          html += `
            <div class="fv-inline-bar" style="margin:6px 0">
              <span class="mono" style="font-size:11px">Map Period Band:</span>
              <select id="${bucketSelId}" class="basemap-select">
                ${res.period_buckets
                  .map((b) => `<option value="${b.band_index}">${escapeHtml(b.label)} (mean ${escapeHtml(String(b.spatial_mean ?? "—"))} ${escapeHtml(res.unit || "")})</option>`)
                  .join("")}
              </select>
            </div>`;
        }

        // Sampling banner for Chart All Pixels
        if (jobType === "chart_all_pixels" && res.sampling_note) {
          html += `<div class="fv-sampling-banner" style="margin:6px 0"><strong>Represents all ${escapeHtml(String(res.total_valid_pixels || 0))} valid pixels</strong> (${escapeHtml(String(res.nodata_only_pixels || 0))} NoData-only excluded) · ${escapeHtml(res.sampling_note)}</div>`;
        }

        const chartSpec = extractChartSpec(jobType, res);
        const chartCanvasId = `chart_${jobId}`;
        if (chartSpec || jobType === "pixel_inspect" || jobType === "chart_all_pixels") {
          html += `<div class="chart-box" style="${jobType === "chart_all_pixels" ? "height:240px" : ""}"><canvas id="${chartCanvasId}"></canvas></div>`;
        }

        // Whole selected period banner (one aggregate per pixel across entire date range, not split)
        if (jobType === "raster_stats" && res.mode === "whole_selected_period" && res.summary) {
          const s = res.summary;
          const rng = `${s.date_range_start || (res.actual_period && res.actual_period.start) || ""} → ${s.date_range_end || (res.actual_period && res.actual_period.end) || ""}`;
          html += `<div class="fv-sampling-banner" style="margin:6px 0"><strong>Whole selected period (not split by month or dekad)</strong> · <strong>${escapeHtml(res.stat_label || res.stat)}</strong> over <strong>${escapeHtml(String(s.valid_pixel_count ?? 0))} valid pixels</strong> (${escapeHtml(String(s.nodata_pixel_count ?? 0))} NoData excluded) and <strong>${escapeHtml(String(s.timesteps_count ?? s.dekad_count ?? 0))} time step(s)</strong> (${escapeHtml(rng)}).</div>`;
        }

        // Compact period stats table inline for raster_stats
        if (jobType === "raster_stats" && Array.isArray(res.period_series) && res.period_series.length > 0) {
          const rowsHtml = res.period_series
            .slice(0, 12)
            .map(
              (r) => `<tr><td class="mono">${escapeHtml(r.start_date || r.bucket_key || "")}</td><td class="mono">${escapeHtml(String(r.valid_pixel_count ?? ""))}</td><td class="mono">${r.min ?? "—"}</td><td class="mono">${r.mean ?? "—"}</td><td class="mono">${r.max ?? "—"}</td><td class="mono">${r.cumulative_total ?? "—"}</td></tr>`
            )
            .join("");
          html += `<div class="px-table-wrap" style="margin:6px 0"><table class="px-table"><thead><tr><th>Period</th><th>Valid Px</th><th>Min</th><th>Mean</th><th>Max</th><th>Cum. (${escapeHtml(res.cumulative_unit || "")})</th></tr></thead><tbody>${rowsHtml}</tbody></table></div>`;
        }

        // Compact pixel detail inline for pixel_inspect
        if (jobType === "pixel_inspect" && window.WaPORPixelInspector && Array.isArray(res.pixels)) {
          pixelMarkerGroup.clearLayers();
          res.pixels.forEach((px, idx) => {
            window.WaPORPixelInspector.renderPixelMarkerOnLayerGroup(
              pixelMarkerGroup,
              px,
              window.WaPORPixelInspector.PIXEL_PALETTE[idx % window.WaPORPixelInspector.PIXEL_PALETTE.length],
              { raised: true }
            );
          });
          html += window.WaPORPixelInspector.renderPixelDetailHtml(res);
        }

        // Section 3 NL pixel query map highlight & clickable matched pixels
        if (jobType === "pixel_nl_query" && window.WaPORPixelInspector) {
          nlHighlightGroup.clearLayers();
          window.WaPORPixelInspector.renderNLQueryPixelsOnLayerGroup(nlHighlightGroup, res);
          const matched = Array.isArray(res.matched_pixels) ? res.matched_pixels : [];
          if (matched.length > 0) {
            const chipsHtml = matched
              .slice(0, 24)
              .map(
                (p) => `<button type="button" class="quick-chip mono" data-chat-nl-pid="${escapeHtml(String(p.pixel_id))}">#${escapeHtml(String(p.pixel_id))} (${escapeHtml(String(p.value))} ${escapeHtml(res.unit || "")})</button>`
              )
              .join("");
            html += `<div class="fv-status-line mono" style="margin:6px 0">Matched: <strong>${escapeHtml(String(res.matched_count ?? matched.length))}</strong> pixel(s) · Layer: ${escapeHtml(res.variable || "")} · Statistic: ${escapeHtml(res.metric_label || "")} · Unit: ${escapeHtml(res.unit || "")}</div><div class="fv-pixel-chips" style="margin-bottom:6px">${chipsHtml}</div>`;
          }
        }

        // Sections 7-10 Derived crop phenology & confirmation card inside chat
        const cropCardSlotId = `crop_slot_${jobId}`;
        if (jobType === "crop_phenology" && window.WaPORPixelInspector) {
          html += `<div id="${cropCardSlotId}" style="margin:6px 0">${window.WaPORPixelInspector.renderCropPhenologyCardHtml(res, { cardUid: `chatCrop_${jobId}` })}</div>`;
        }

        const srcVars = (meta.source_variables || res.source_variables || []).join(", ") || "FAO WaPOR v3 Catalog";
        const periodTxt =
          meta.period_start && meta.period_end ? `${meta.period_start} → ${meta.period_end}` : "Catalog query";
        const formulaTxt = meta.formula || res.formula || "";
        const inputUnitsTxt =
          res.input_units && typeof res.input_units === "object"
            ? Object.entries(res.input_units)
                .map(([k, u]) => `${k}: ${u}`)
                .join(", ")
            : "";
        html += `<div class="provenance-box"><strong>Source:</strong> ${escapeHtml(srcVars)} · <strong>Period:</strong> ${escapeHtml(periodTxt)} · <strong>is_derived:</strong> ${isDerived ? "true" : "false"}${res.unit ? ` · <strong>Unit:</strong> ${escapeHtml(res.unit)}` : ""}${inputUnitsTxt ? `<br><strong>Inputs:</strong> ${escapeHtml(inputUnitsTxt)}` : ""}${formulaTxt ? `<br><strong>Formula:</strong> ${escapeHtml(formulaTxt)}` : ""}</div>`;

        if (Array.isArray(res.warnings) && res.warnings.length > 0) {
          html += `<div class="result-sub" style="margin-top:6px;color:var(--color-accent-ink)"><strong>Note:</strong> ${escapeHtml(res.warnings.join(" "))}</div>`;
        }

        const hasRaster =
          ["timeseries", "area_summary", "derived", "weakpoints", "growth_stages"].includes(jobType) ||
          (jobType === "custom_formula" && res.mode === "raster") ||
          (jobType === "raster_stats" && res.mode !== "per_period");
        html += `
          <div class="export-bar">
            <span class="export-label">Export:</span>
            <a class="export-btn" href="${exportsMap.geojson || `/jobs/${jobId}/result?format=geojson`}" download>GeoJSON</a>
            <a class="export-btn" href="${exportsMap.shapefile || `/jobs/${jobId}/result?format=shapefile`}" download>Shapefile (.zip)</a>
            ${hasRaster ? `<a class="export-btn" href="${exportsMap.geotiff || `/jobs/${jobId}/result?format=geotiff`}" download>GeoTIFF (.tif)</a>` : ""}
            <a class="export-btn" href="${exportsMap.xlsx || `/jobs/${jobId}/result?format=xlsx`}" download>Excel (.xlsx)</a>
            ${singleDashId ? `<button type="button" class="dash-inspect-btn" data-dash-id="${escapeHtml(singleDashId)}">Inspect in Dashboard</button>` : ""}
          </div>
        `;

        bodyArea.innerHTML = html;
        bodyArea.querySelectorAll("button[data-chat-nl-pid]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const pid = Number(btn.getAttribute("data-chat-nl-pid"));
            if (pid >= 1) inspectPixelInDrawer({ pixel_ids: [pid] });
          });
        });
        if (jobType === "crop_phenology" && window.WaPORPixelInspector) {
          const cropSlotEl = document.getElementById(cropCardSlotId);
          const focArea = getFocusedArea();
          const fkey = (focArea && (focArea.dbId || focArea.uid || focArea.name)) || "default_field";
          window.WaPORPixelInspector.bindCropConfirmHandlers(cropSlotEl, {
            fieldKey: fkey,
            fieldName: areaName || (focArea && focArea.name) || "Selected Field",
            areaId: (focArea && focArea.dbId) || null,
          });
        }
        const dashBtnSingle = bodyArea.querySelector(".dash-inspect-btn");
        if (dashBtnSingle && window.WaPORDashboard) {
          dashBtnSingle.addEventListener("click", () => window.WaPORDashboard.open(singleDashId));
        }
        const bSelEl = document.getElementById(bucketSelId);
        if (bSelEl) {
          bSelEl.addEventListener("change", async () => {
            try {
              const r = await fetch(`/jobs/${jobId}/map-layer?band_index=${encodeURIComponent(bSelEl.value)}`);
              if (!r.ok) return;
              const ml = await r.json();
              if (ml.raster_overlay && ml.raster_overlay.image_url) {
                const ro = ml.raster_overlay;
                const overlay = L.imageOverlay(ro.image_url, ro.bounds, { opacity: 0.85, interactive: false });
                upsertMapLayer({
                  id: `raster_${jobId}`,
                  name: ro.layer_name || `Band ${bSelEl.value}`,
                  kind: "raster",
                  leafletLayer: overlay,
                  visible: true,
                  opacity: 0.85,
                  swatch: ro.color_stops ? ro.color_stops[3] : "#0F766E",
                  legend: ro,
                });
              }
            } catch (_e) {}
          });
        }

        const canvas = document.getElementById(chartCanvasId);
        if (canvas && typeof Chart !== "undefined") {
          if (jobType === "pixel_inspect" && window.WaPORPixelInspector) {
            state.charts[jobId] = window.WaPORPixelInspector.buildPixelCompareChart(canvas, res, null);
          } else if (jobType === "chart_all_pixels" && window.WaPORPixelInspector) {
            state.charts[jobId] = window.WaPORPixelInspector.buildAllPixelsChart(canvas, res, null);
          } else if (chartSpec) {
            const tc = getChartThemeColors();
            state.charts[jobId] = new Chart(canvas.getContext("2d"), {
              type: chartSpec.type,
              data: {
                labels: chartSpec.labels,
                datasets: [
                  {
                    label: chartSpec.label,
                    data: chartSpec.values,
                    borderColor: "#14B8A6",
                    backgroundColor: chartSpec.type === "bar" ? "rgba(20, 184, 166, 0.72)" : "rgba(20, 184, 166, 0.16)",
                    borderWidth: 2,
                    fill: chartSpec.type === "line",
                    tension: 0.25,
                    pointRadius: 2.5,
                  },
                ],
              },
              options: buildThemedChartOptions(tc),
            });
          }
        }
        scrollFeedBottom();
      },
    };
  }

  function extractKpis(jobType, res) {
    if (jobType === "timeseries" && Array.isArray(res.data)) {
      const vals = res.data.map((r) => r.value).filter((v) => typeof v === "number");
      if (!vals.length) return [];
      const mean = vals.reduce((a, b) => a + b, 0) / vals.length;
      const max = Math.max(...vals);
      const min = Math.min(...vals);
      const unit = res.unit || "";
      return [
        { label: "Period Mean", value: mean.toFixed(2), unit },
        { label: "Peak Value", value: max.toFixed(2), unit },
        { label: "Lowest Value", value: min.toFixed(2), unit },
        { label: "Timesteps", value: vals.length, unit: "dekads" },
      ];
    }
    if (jobType === "area_summary" && res.summary) {
      const ct = res.period_cumulative_total || {};
      return [
        { label: "Mean Rate", value: Number(res.summary.mean || 0).toFixed(2), unit: res.unit || "" },
        { label: "Cumulative", value: ct.value != null ? Number(ct.value).toFixed(1) : "—", unit: ct.unit || "mm" },
        { label: "Max Pixel", value: Number(res.summary.max || 0).toFixed(2), unit: res.unit || "" },
      ];
    }
    if ((jobType === "derived" || jobType === "custom_formula") && res.summary) {
      return [
        { label: "Mean", value: res.summary.mean != null ? Number(res.summary.mean).toFixed(3) : "—", unit: res.unit || "" },
        { label: "Min", value: res.summary.min != null ? Number(res.summary.min).toFixed(3) : "—", unit: res.unit || "" },
        { label: "Max", value: res.summary.max != null ? Number(res.summary.max).toFixed(3) : "—", unit: res.unit || "" },
      ];
    }
    if (jobType === "weakpoints" && res.indicators) {
      const firstKey = Object.keys(res.indicators)[0];
      const ind = res.indicators[firstKey] || {};
      const unif = ind.uniformity || [];
      const cus = unif.map((u) => u.cu_pct).filter((v) => typeof v === "number");
      const dus = unif.map((u) => u.du_lq_pct).filter((v) => typeof v === "number");
      const avg = (arr) => (arr.length ? (arr.reduce((a, b) => a + b, 0) / arr.length).toFixed(1) : "—");
      return [
        { label: "Christiansen CU", value: avg(cus), unit: "%" },
        { label: "Low-Quarter DUlq", value: avg(dus), unit: "%" },
        { label: "Weak Zones", value: ind.persistent_zone_count ?? 0, unit: "persistent" },
      ];
    }
    if (jobType === "growth_stages" && res.season_totals) {
      const st = res.season_totals;
      return [
        { label: "Season AETI", value: st.aeti_total_mm != null ? Number(st.aeti_total_mm).toFixed(1) : "—", unit: "mm" },
        { label: "Season T", value: st.t_total_mm != null ? Number(st.t_total_mm).toFixed(1) : "—", unit: "mm" },
        { label: "Season T / AETI", value: st.seasonal_t_over_aeti_pct != null ? `${st.seasonal_t_over_aeti_pct}` : "—", unit: "%" },
      ];
    }
    if (jobType === "recommend" && res.recommendation) {
      const r = res.recommendation;
      const lvl = r.recommended_level || "L3";
      const pxCount = r.estimated_pixels_by_level ? r.estimated_pixels_by_level[lvl] : null;
      return [
        { label: "Best Version", value: (r.recommended_version || "WaPOR v3").split("(")[0].trim(), unit: "live catalog" },
        { label: "Resolution", value: lvl, unit: pxCount != null ? `~${pxCount} px` : "" },
        { label: "Datasets", value: (res.direct_variables || []).length, unit: "direct raw" },
      ];
    }
    if (jobType === "list_variables") {
      const cnt = res.count ?? res.total_variables ?? (Array.isArray(res.variables) ? res.variables.length : 0);
      return [{ label: "Verified Codes", value: cnt, unit: "FAO WaPOR v3" }];
    }
    if (jobType === "raster_stats" && res.summary) {
      const s = res.summary;
      if (res.mode === "whole_selected_period") {
        return [
          { label: "Valid Pixels", value: s.valid_pixel_count ?? "—", unit: `${s.nodata_pixel_count ?? 0} NoData excl.` },
          { label: "Time Steps", value: s.timesteps_count ?? s.dekad_count ?? "—", unit: `${s.total_days ?? 0} days (whole range)` },
          { label: "Spatial Mean", value: s.spatial_mean != null ? Number(s.spatial_mean).toFixed(3) : "—", unit: res.unit || "" },
          { label: "Range (Min–Max)", value: s.spatial_min != null && s.spatial_max != null ? `${Number(s.spatial_min).toFixed(2)}–${Number(s.spatial_max).toFixed(2)}` : "—", unit: res.unit || "" },
        ];
      }
      return [
        { label: "Valid Pixels", value: s.valid_pixel_count ?? "—", unit: `${s.nodata_pixel_count ?? 0} NoData excl.` },
        { label: "Spatial Mean", value: s.spatial_mean != null ? Number(s.spatial_mean).toFixed(3) : "—", unit: res.unit || "" },
        { label: "Spatial Max", value: s.spatial_max != null ? Number(s.spatial_max).toFixed(3) : "—", unit: res.unit || "" },
        { label: "Cum. Total", value: s.field_mean_cumulative_total != null ? Number(s.field_mean_cumulative_total).toFixed(1) : "—", unit: res.cumulative_unit || "" },
      ];
    }
    if (jobType === "pixel_inspect" && Array.isArray(res.pixels) && res.pixels.length > 0) {
      const p0 = res.pixels[0];
      const st = p0.stats || {};
      return [
        { label: "Inspected", value: res.pixels.length === 1 ? p0.label : `${res.pixels.length} pixels`, unit: `of ${res.total_valid_pixels || 0} valid` },
        { label: "Mean", value: st.mean != null ? Number(st.mean).toFixed(3) : "—", unit: res.raw_unit || "" },
        { label: "Cum. Total", value: st.cumulative_total != null ? Number(st.cumulative_total).toFixed(1) : "—", unit: res.cumulative_unit || "" },
        { label: "NoData Steps", value: st.nodata_timesteps ?? 0, unit: `of ${st.total_timesteps ?? 0}` },
      ];
    }
    if (jobType === "chart_all_pixels") {
      return [
        { label: "Valid Pixels", value: res.total_valid_pixels ?? 0, unit: "100% in envelope" },
        { label: "Displayed Lines", value: res.displayed_pixel_count ?? 0, unit: res.display_mode || "sample" },
        { label: "NoData-Only", value: res.nodata_only_pixels ?? 0, unit: "excluded" },
      ];
    }
    if (jobType === "list_l3_regions") {
      const cnt = res.total_l3_regions ?? res.matched_count ?? res.count ?? (Array.isArray(res.regions) ? res.regions.length : 0);
      return [{ label: "L3 Regions", value: cnt, unit: "20 m UTM" }];
    }
    return [];
  }

  function extractChartSpec(jobType, res) {
    if (jobType === "timeseries" && Array.isArray(res.data) && res.data.length > 1) {
      return {
        type: "line",
        label: `${res.variable} (${res.unit || ""})`,
        labels: res.data.map((r) => r.start_date),
        values: res.data.map((r) => r.value),
      };
    }
    if ((jobType === "derived" || jobType === "custom_formula") && Array.isArray(res.timeseries) && res.timeseries.length > 1) {
      return {
        type: "line",
        label: `${res.formula || res.indicator_id} (${res.unit || ""})`,
        labels: res.timeseries.map((r) => r.start_date),
        values: res.timeseries.map((r) => (r.derived_value !== undefined ? r.derived_value : r.value)),
      };
    }
    if (jobType === "growth_stages" && Array.isArray(res.phases) && res.phases.length > 0) {
      return {
        type: "bar",
        label: "Phase AETI Total (mm)",
        labels: res.phases.map((p) => p.phase_label),
        values: res.phases.map((p) => p.aeti_total_mm || 0),
      };
    }
    if (jobType === "raster_stats" && Array.isArray(res.period_series) && res.period_series.length > 0) {
      return {
        type: "line",
        label: `${res.variable} ${res.stat} (${res.unit || ""})`,
        labels: res.period_series.map((r) => r.start_date || r.bucket_key || r.period_label),
        values: res.period_series.map((r) => (r.value != null ? r.value : r.mean)),
      };
    }
    if (jobType === "weakpoints" && res.indicators) {
      const firstKey = Object.keys(res.indicators)[0];
      const unif = (res.indicators[firstKey] || {}).uniformity || [];
      if (unif.length > 1) {
        return {
          type: "line",
          label: `${firstKey} Uniformity CU (%)`,
          labels: unif.map((u) => u.start_date),
          values: unif.map((u) => u.cu_pct),
        };
      }
    }
    return null;
  }

  function scrollFeedBottom() {
    chatFeed.scrollTop = chatFeed.scrollHeight;
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // ---------- 8b. Field-Scoped View Launcher, Pixel-to-Pixel Mode & Deterministic Pixel Inspector ----------
  const openFieldViewWindows = new Map(); // fieldKey -> { win, storageKey, winName }
  window.__WAPOR_FIELD_VIEW_WINDOWS__ = openFieldViewWindows;
  const fieldViewChannel = typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("wapor_field_view_sync") : null;
  let promptBannerTimer = null;

  function getSelectedFieldForView(explicitArea) {
    if (explicitArea && explicitArea.geometry) return explicitArea;
    const sel = getSelectedAreas();
    if (sel.length === 0) return null;
    if (state.focusedAreaUid) {
      const focusedSel = sel.find((a) => a.uid === state.focusedAreaUid);
      if (focusedSel) return focusedSel;
    }
    return sel[0];
  }

  function getFieldViewIdentity(area) {
    const rawKey = area.dbId ? `db_${area.dbId}` : area.uid ? `uid_${area.uid}` : `geo_${JSON.stringify(area.geometry).length}`;
    const safeKey = String(rawKey).replace(/[^a-zA-Z0-9_-]/g, "_");
    return {
      fieldKey: safeKey,
      winName: `wapor_fv_${safeKey}`,
      storageKey: `wapor_fv_snap_${safeKey}`,
    };
  }

  function promptSelectFieldFirst(sourceLabel) {
    const msg = `No field is selected. Please select or draw a study area on the map first before opening ${sourceLabel || "Field View"}.`;
    appendInfoMessage(msg);
    if (drawHintBar) {
      drawHintBar.textContent = msg;
      drawHintBar.classList.remove("hidden");
      clearTimeout(promptBannerTimer);
      promptBannerTimer = setTimeout(() => {
        if (!selectionEngine.getActiveTool()) drawHintBar.classList.add("hidden");
      }, 5000);
    }
  }

  function openFieldViewForArea(area, options) {
    const opts = options || {};
    const targetArea = getSelectedFieldForView(area);
    if (!targetArea || !targetArea.geometry) {
      promptSelectFieldFirst(opts.sourceLabel || "Open field view");
      return null;
    }

    const { fieldKey, winName, storageKey } = getFieldViewIdentity(targetArea);
    const snapshot = {
      fieldKey,
      area: {
        uid: targetArea.uid || null,
        dbId: targetArea.dbId || null,
        name: targetArea.name || "Selected Field",
        geometry: targetArea.geometry,
        area_ha: targetArea.area_ha,
        area_km2: targetArea.area_km2,
      },
      start: startDateInput.value || "2024-11-21",
      end: endDateInput.value || "2025-05-31",
      activeVariable: state.activeVariable || `${levelSelect.value || "L3"}-AETI-D`,
      loadedVariables: state.loadedVariables.slice(),
      requestedTab: opts.tab || null,
      updatedAt: Date.now(),
    };
    try {
      localStorage.setItem(storageKey, JSON.stringify(snapshot));
    } catch (_e) {}

    // If this field's view is already open (tracked handle OR live heartbeat from open tab),
    // focus it and switch directly to the requested tab without opening a duplicate.
    const existing = openFieldViewWindows.get(fieldKey);
    const hasOpenHandle = Boolean(existing && existing.win && !existing.win.closed);
    let isHeartbeatAlive = false;
    try {
      const hbRaw = localStorage.getItem(`wapor_fv_open_${fieldKey}`);
      const hbTs = hbRaw ? Number(hbRaw) : 0;
      isHeartbeatAlive = hbTs > 0 && Date.now() - hbTs < 4500;
    } catch (_e) {}

    if (hasOpenHandle || isHeartbeatAlive) {
      const msg = {
        type: "wapor_field_view_focus",
        fieldKey,
        tab: opts.tab || null,
        snapshot,
      };
      if (hasOpenHandle) {
        try {
          existing.win.postMessage(msg, window.location.origin);
        } catch (_e) {}
      }
      if (fieldViewChannel) {
        try {
          fieldViewChannel.postMessage(msg);
        } catch (_e) {}
      }
      if (hasOpenHandle) {
        try {
          existing.win.focus();
        } catch (_e) {}
        return existing.win;
      }
      return true;
    }

    const qParams = new URLSearchParams({ key: storageKey, field_key: fieldKey });
    if (targetArea.dbId) qParams.set("area_id", targetArea.dbId);
    if (opts.tab) qParams.set("tab", opts.tab);
    const url = `/field-view?${qParams.toString()}`;

    // Named same-origin target ensures the browser focuses any already-open tab for this field without duplicates
    const win = window.open(url, winName);
    if (win) {
      openFieldViewWindows.set(fieldKey, { win, storageKey, winName });
      try {
        win.focus();
      } catch (_e) {}
    }
    if (fieldViewChannel) {
      try {
        fieldViewChannel.postMessage({
          type: "wapor_field_view_focus",
          fieldKey,
          tab: opts.tab || null,
          snapshot,
        });
      } catch (_e) {}
    }
    return win;
  }

  if (btnPixelToPixelMode) {
    btnPixelToPixelMode.addEventListener("click", () =>
      openFieldViewForArea(null, { tab: "pixel_data", sourceLabel: "Pixel-to-Pixel Mode" })
    );
  }

  if (btnOpenFieldView) {
    btnOpenFieldView.addEventListener("click", () =>
      openFieldViewForArea(null, { tab: null, sourceLabel: "Open field view" })
    );
  }

  function getActiveInspectorTarget() {
    const area = getSelectedAreas()[0] || getFocusedArea();
    const variable = state.activeVariable || `${levelSelect.value || "L3"}-AETI-D`;
    return {
      area,
      variable,
      start: startDateInput.value || "2024-11-21",
      end: endDateInput.value || "2025-05-31",
    };
  }

  async function inspectPixelInDrawer(reqOpts) {
    const tgt = getActiveInspectorTarget();
    if (!tgt.area || !tgt.area.geometry) {
      appendInfoMessage("Select or draw a study area first to inspect pixels.");
      return;
    }
    if (pixelInspectorPanel) pixelInspectorPanel.classList.remove("hidden");
    if (pxAllControls) pxAllControls.classList.add("hidden");
    if (pxSamplingNote) pxSamplingNote.classList.add("hidden");
    if (pxMetaLine) pxMetaLine.textContent = `Inspecting deterministic pixel for ${tgt.variable}...`;
    try {
      const resp = await fetch("/pixels/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: tgt.area.geometry,
          variable: tgt.variable,
          start: tgt.start,
          end: tgt.end,
          extra_variables: state.loadedVariables.filter((v) => v !== tgt.variable),
          ...reqOpts,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "Pixel inspection failed.");
      state.lastPxInspectData = data;
      state.selectedPxIds = (data.pixels || []).map((px) => Number(px.pixel_id));
      if (pxJumpInput) pxJumpInput.value = state.selectedPxIds.join(", ");
      if (pxMetaLine) {
        pxMetaLine.textContent = `Grid ${data.grid_fingerprint} · ${data.total_valid_pixels}/${data.total_study_area_pixels} valid pixels (${data.nodata_only_pixels} NoData-only)`;
      }
      pixelMarkerGroup.clearLayers();
      if (window.WaPORPixelInspector) {
        (data.pixels || []).forEach((px, idx) => {
          window.WaPORPixelInspector.renderPixelMarkerOnLayerGroup(
            pixelMarkerGroup,
            px,
            window.WaPORPixelInspector.PIXEL_PALETTE[idx % window.WaPORPixelInspector.PIXEL_PALETTE.length],
            { raised: true }
          );
        });
        if (pxChartWrap) pxChartWrap.classList.remove("hidden");
        state.pxChartInstance = window.WaPORPixelInspector.buildPixelCompareChart(pxInspectorCanvas, data, state.pxChartInstance);
        const focusStat = (pxWholeStatSelect && pxWholeStatSelect.value) || "all";
        if (pxDetailBody) pxDetailBody.innerHTML = window.WaPORPixelInspector.renderPixelDetailHtml(data, { focusStat });
        if (state.selectedPxIds.length > 0) refreshDrawerPixelVsFieldCard(state.selectedPxIds[0]);
      }
      if (pxListChips) {
        const selSet = new Set(state.selectedPxIds);
        pxListChips.querySelectorAll("button[data-pixel-id]").forEach((b) => {
          b.classList.toggle("active", selSet.has(Number(b.getAttribute("data-pixel-id"))));
        });
      }
    } catch (err) {
      if (pxMetaLine) pxMetaLine.textContent = `Error: ${err.message}`;
    }
  }

  async function loadPixelListInDrawer() {
    const tgt = getActiveInspectorTarget();
    if (!tgt.area || !tgt.area.geometry) return;
    if (pixelInspectorPanel) pixelInspectorPanel.classList.remove("hidden");
    if (pxMetaLine) pxMetaLine.textContent = `Loading deterministic pixel index (${tgt.variable})...`;
    try {
      const resp = await fetch("/pixels/list", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: tgt.area.geometry,
          variable: tgt.variable,
          start: tgt.start,
          end: tgt.end,
          page: 1,
          page_size: 40,
          only_valid: true,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "Could not list pixels.");
      if (pxMetaLine) {
        pxMetaLine.textContent = `Grid ${data.grid_fingerprint} · Showing ${data.pixels.length} of ${data.total_valid_pixels} valid pixels (${data.nodata_only_pixels} NoData-only)`;
      }
      if (pxListChips) {
        pxListChips.innerHTML = "";
        (data.pixels || []).forEach((px) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "quick-chip mono" + (state.selectedPxIds.includes(px.pixel_id) ? " active" : "");
          btn.setAttribute("data-pixel-id", String(px.pixel_id));
          btn.textContent = `#${px.pixel_id}`;
          btn.title = `Pixel #${px.pixel_id} (mean ${px.mean ?? "NoData"} ${data.raw_unit})`;
          btn.addEventListener("click", () => inspectPixelInDrawer({ pixel_ids: [px.pixel_id] }));
          pxListChips.appendChild(btn);
        });
      }
    } catch (err) {
      if (pxMetaLine) pxMetaLine.textContent = `Error: ${err.message}`;
    }
  }

  async function loadAllPixelsInDrawer(page) {
    const tgt = getActiveInspectorTarget();
    if (!tgt.area || !tgt.area.geometry) return;
    if (pixelInspectorPanel) pixelInspectorPanel.classList.remove("hidden");
    if (pxAllControls) pxAllControls.classList.remove("hidden");
    if (pxSamplingNote) {
      pxSamplingNote.textContent = "Computing all-pixel envelope across every valid pixel...";
      pxSamplingNote.classList.remove("hidden");
    }
    try {
      const mode = (pxAllMode && pxAllMode.value) || "auto";
      const resp = await fetch("/pixels/chart-all", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: tgt.area.geometry,
          variable: tgt.variable,
          start: tgt.start,
          end: tgt.end,
          display_mode: mode,
          page: page || 1,
          page_size: 25,
          max_lines: 25,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "Chart all pixels failed.");
      state.pxAllPage = data.page;
      state.pxAllTotalPages = data.total_pages;
      if (pxAllPageLbl) pxAllPageLbl.textContent = `${data.page}/${data.total_pages}`;
      if (btnPxPrevPage) btnPxPrevPage.disabled = data.page <= 1;
      if (btnPxNextPage) btnPxNextPage.disabled = data.page >= data.total_pages;
      if (pxSamplingNote) {
        pxSamplingNote.innerHTML = `<strong>Represents all ${escapeHtml(String(data.total_valid_pixels))} valid pixels</strong> (${escapeHtml(String(data.nodata_only_pixels))} NoData-only excluded) · ${escapeHtml(data.sampling_note)}`;
      }
      if (pxChartWrap) pxChartWrap.classList.remove("hidden");
      if (window.WaPORPixelInspector) {
        state.pxChartInstance = window.WaPORPixelInspector.buildAllPixelsChart(pxInspectorCanvas, data, state.pxChartInstance);
      }
    } catch (err) {
      if (pxSamplingNote) pxSamplingNote.textContent = `Error: ${err.message}`;
    }
  }

  if (btnPixelInspector) {
    btnPixelInspector.addEventListener("click", () => {
      state.pixelInspectMode = !state.pixelInspectMode;
      btnPixelInspector.classList.toggle("active", state.pixelInspectMode);
      if (state.pixelInspectMode) {
        selectionEngine.deactivate();
        if (pixelInspectorPanel) pixelInspectorPanel.classList.remove("hidden");
        loadPixelListInDrawer();
      } else if (pixelInspectorPanel) {
        pixelInspectorPanel.classList.add("hidden");
      }
    });
  }
  if (btnPixelPanelClose) {
    btnPixelPanelClose.addEventListener("click", () => {
      state.pixelInspectMode = false;
      if (btnPixelInspector) btnPixelInspector.classList.remove("active");
      if (pixelInspectorPanel) pixelInspectorPanel.classList.add("hidden");
    });
  }
  if (btnPxInspectIds) {
    btnPxInspectIds.addEventListener("click", () => {
      const ids = ((pxJumpInput && pxJumpInput.value) || "").match(/\d+/g);
      if (ids && ids.length) inspectPixelInDrawer({ pixel_ids: ids.map((n) => Number(n)).filter((n) => n >= 1) });
    });
  }
  if (btnPxLoadList) btnPxLoadList.addEventListener("click", loadPixelListInDrawer);
  async function refreshDrawerPixelVsFieldCard(pixelId) {
    if (!pxVsFieldCard || !window.WaPORPixelInspector) return;
    const tgt = getActiveInspectorTarget();
    const pid = Number(pixelId || (state.selectedPxIds && state.selectedPxIds[0]));
    if (!tgt.area || !tgt.area.geometry || !pid || pid < 1) {
      pxVsFieldCard.classList.add("hidden");
      pxVsFieldCard.innerHTML = "";
      return;
    }
    const selStat = (pxWholeStatSelect && pxWholeStatSelect.value && pxWholeStatSelect.value !== "all") ? pxWholeStatSelect.value : "mean";
    try {
      const resp = await fetch("/pixels/vs-field", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          region: tgt.area.geometry,
          variable: tgt.variable,
          start: tgt.start,
          end: tgt.end,
          pixel_id: pid,
          metric: selStat,
          mode: "whole_selected_period",
          field_name: tgt.area.name || "Selected Field",
        }),
      });
      if (!resp.ok) return;
      const vsData = await resp.json();
      pxVsFieldCard.innerHTML = window.WaPORPixelInspector.renderPixelVsFieldCardHtml(vsData);
      pxVsFieldCard.classList.remove("hidden");
    } catch (_e) {}
  }

  if (pxWholeStatSelect) {
    pxWholeStatSelect.addEventListener("change", () => {
      if (state.lastPxInspectData && pxDetailBody && window.WaPORPixelInspector) {
        pxDetailBody.innerHTML = window.WaPORPixelInspector.renderPixelDetailHtml(state.lastPxInspectData, {
          focusStat: pxWholeStatSelect.value || "all",
        });
      }
      if (state.selectedPxIds && state.selectedPxIds.length > 0) {
        refreshDrawerPixelVsFieldCard(state.selectedPxIds[0]);
      }
    });
  }
  if (btnPxRunWholeMap) {
    btnPxRunWholeMap.addEventListener("click", () => {
      const tgt = getActiveInspectorTarget();
      if (!tgt.area || !tgt.area.geometry) {
        promptSelectFieldFirst("Whole selected period pixel statistics");
        return;
      }
      const statChoice = (pxWholeStatSelect && pxWholeStatSelect.value) || "mean";
      const promptMap = {
        mean: `mean per pixel for the whole selected period (${tgt.variable})`,
        min: `minimum per pixel for the whole selected period (${tgt.variable})`,
        max: `maximum per pixel for the whole selected period (${tgt.variable})`,
        cumulative_total: `cumulative total per pixel for the whole selected period (${tgt.variable})`,
        sum: `simple sum per pixel for the whole selected period (${tgt.variable})`,
        all: `all statistics per pixel for the whole selected period (${tgt.variable})`,
      };
      runChatOrBatch(promptMap[statChoice] || promptMap.mean, null);
    });
  }
  if (btnChartAllPixels) btnChartAllPixels.addEventListener("click", () => loadAllPixelsInDrawer(1));
  if (pxAllMode) pxAllMode.addEventListener("change", () => loadAllPixelsInDrawer(1));
  if (btnPxPrevPage) btnPxPrevPage.addEventListener("click", () => loadAllPixelsInDrawer(Math.max(1, state.pxAllPage - 1)));
  if (btnPxNextPage) btnPxNextPage.addEventListener("click", () => loadAllPixelsInDrawer(Math.min(state.pxAllTotalPages, state.pxAllPage + 1)));

  map.on("click", (ev) => {
    if (selectionEngine.getActiveTool()) return;
    if (!state.pixelInspectMode && !state.activeVariable) return;
    const tgt = getActiveInspectorTarget();
    if (!tgt.area || !tgt.area.geometry) return;
    // Quick bbox pre-check before hitting /pixels/inspect so clicks outside the study area don't trigger noise
    const coords = JSON.stringify(tgt.area.geometry);
    if (!coords) return;
    const layer = L.geoJSON(tgt.area.geometry);
    const b = layer.getBounds();
    if (b && b.isValid() && b.pad(0.05).contains(ev.latlng)) {
      inspectPixelInDrawer({ lon: ev.latlng.lng, lat: ev.latlng.lat });
    }
  });

  // ---------- 9. Startup Boot (Keep Global World View Centered at [0, 0], Zoom 2) ----------
  (async function init() {
    updateUndoRedoButtons();
    if (window.WaPORDashboard) {
      window.WaPORDashboard.init({
        onQuickAction: executeSuggestedAction,
        onToggleTheme: () => applyTheme(state.theme === "dark" ? "light" : "dark", true),
      });
    }
    await refreshAreasDropdown();
    // Do NOT auto-select or zoom to any area on startup; wait for user selection/draw/import.
  })();
})();
