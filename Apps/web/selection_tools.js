/* Photoshop-style Map Selection, Vertex Editing, Vertex Snapping, Freehand Lasso,
 * Geodesic Circle, Rectangle, Polygon & Undo/Redo History Engine for WaPOR v3 Assistant.
 *
 * Pure geometry builders are exported on `window.WaPORGeometry` (and CommonJS `module.exports`
 * when run under Node.js for automated geometry unit testing).
 */

(function (root) {
  "use strict";

  const EARTH_RADIUS_M = 6371008.8;

  function toRad(deg) {
    return (deg * Math.PI) / 180;
  }

  function toDeg(rad) {
    return (rad * 180) / Math.PI;
  }

  function roundCoord(val) {
    return Number(Number(val).toFixed(6));
  }

  function haversineDistanceMeters(lat1, lng1, lat2, lng2) {
    const dLat = toRad(lat2 - lat1);
    const dLon = toRad(lng2 - lng1);
    const a =
      Math.sin(dLat / 2) * Math.sin(dLat / 2) +
      Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) * Math.sin(dLon / 2);
    return 2 * EARTH_RADIUS_M * Math.atan2(Math.sqrt(a), Math.sqrt(Math.max(0, 1 - a)));
  }

  /**
   * Ensure a GeoJSON linear ring is closed and has at least 4 coordinate pairs (3 distinct vertices).
   */
  function closeRingCoords(coords) {
    const cleaned = [];
    for (let i = 0; i < coords.length; i++) {
      const pt = [roundCoord(coords[i][0]), roundCoord(coords[i][1])];
      const prev = cleaned[cleaned.length - 1];
      if (!prev || prev[0] !== pt[0] || prev[1] !== pt[1]) {
        cleaned.push(pt);
      }
    }
    if (cleaned.length >= 2) {
      const first = cleaned[0];
      const last = cleaned[cleaned.length - 1];
      if (first[0] === last[0] && first[1] === last[1]) {
        cleaned.pop();
      }
    }
    if (cleaned.length < 3) {
      return null;
    }
    cleaned.push([cleaned[0][0], cleaned[0][1]]);
    return cleaned;
  }

  /**
   * 1. Polygon Tool builder: takes array of `{lat, lng}` or `[lat, lng]` -> GeoJSON Polygon.
   */
  function buildPolygonGeoJSON(latLngs) {
    if (!Array.isArray(latLngs) || latLngs.length < 3) return null;
    const coords = latLngs.map((p) => (Array.isArray(p) ? [p[1], p[0]] : [p.lng, p.lat]));
    const ring = closeRingCoords(coords);
    if (!ring) return null;
    return { type: "Polygon", coordinates: [ring] };
  }

  /**
   * 2. Rectangle Tool builder: takes any two diagonal corners -> CCW GeoJSON Polygon.
   */
  function buildRectangleGeoJSON(cornerA, cornerB) {
    if (!cornerA || !cornerB) return null;
    const lat1 = Array.isArray(cornerA) ? cornerA[0] : cornerA.lat;
    const lng1 = Array.isArray(cornerA) ? cornerA[1] : cornerA.lng;
    const lat2 = Array.isArray(cornerB) ? cornerB[0] : cornerB.lat;
    const lng2 = Array.isArray(cornerB) ? cornerB[1] : cornerB.lng;
    const south = roundCoord(Math.min(lat1, lat2));
    const north = roundCoord(Math.max(lat1, lat2));
    const west = roundCoord(Math.min(lng1, lng2));
    const east = roundCoord(Math.max(lng1, lng2));
    if (east - west < 1e-6 || north - south < 1e-6) return null;
    return {
      type: "Polygon",
      coordinates: [
        [
          [west, south],
          [east, south],
          [east, north],
          [west, north],
          [west, south],
        ],
      ],
    };
  }

  /**
   * 3. Circle Tool builder: center `{lat, lng}` + radius in meters -> smooth geodesic 64-vertex GeoJSON Polygon.
   */
  function buildGeodesicCircleGeoJSON(center, radiusMeters, steps) {
    if (!center || !(radiusMeters > 5)) return null;
    const n = Math.max(16, Math.min(128, steps || 64));
    const cLat = toRad(Array.isArray(center) ? center[0] : center.lat);
    const cLng = toRad(Array.isArray(center) ? center[1] : center.lng);
    const angularDist = radiusMeters / EARTH_RADIUS_M;
    const coords = [];
    for (let i = 0; i < n; i++) {
      const bearing = (2 * Math.PI * i) / n;
      const lat2 = Math.asin(
        Math.sin(cLat) * Math.cos(angularDist) +
          Math.cos(cLat) * Math.sin(angularDist) * Math.cos(bearing)
      );
      const lng2 =
        cLng +
        Math.atan2(
          Math.sin(bearing) * Math.sin(angularDist) * Math.cos(cLat),
          Math.cos(angularDist) - Math.sin(cLat) * Math.sin(lat2)
        );
      coords.push([roundCoord(toDeg(lng2)), roundCoord(toDeg(lat2))]);
    }
    const ring = closeRingCoords(coords);
    if (!ring) return null;
    return { type: "Polygon", coordinates: [ring] };
  }

  function perpendicularDistSq(pt, lineStart, lineEnd) {
    let x = lineStart[0];
    let y = lineStart[1];
    let dx = lineEnd[0] - x;
    let dy = lineEnd[1] - y;
    if (dx !== 0 || dy !== 0) {
      const t = ((pt[0] - x) * dx + (pt[1] - y) * dy) / (dx * dx + dy * dy);
      if (t > 1) {
        x = lineEnd[0];
        y = lineEnd[1];
      } else if (t > 0) {
        x += dx * t;
        y += dy * t;
      }
    }
    dx = pt[0] - x;
    dy = pt[1] - y;
    return dx * dx + dy * dy;
  }

  /**
   * Douglas-Peucker simplification for freehand lasso points (`[[lng, lat], ...]`).
   */
  function simplifyDouglasPeucker(points, toleranceDeg) {
    if (!Array.isArray(points) || points.length <= 3) return points || [];
    const tolSq = toleranceDeg * toleranceDeg;
    let maxDistSq = 0;
    let index = 0;
    const end = points.length - 1;
    for (let i = 1; i < end; i++) {
      const dSq = perpendicularDistSq(points[i], points[0], points[end]);
      if (dSq > maxDistSq) {
        index = i;
        maxDistSq = dSq;
      }
    }
    if (maxDistSq > tolSq) {
      const left = simplifyDouglasPeucker(points.slice(0, index + 1), toleranceDeg);
      const right = simplifyDouglasPeucker(points.slice(index), toleranceDeg);
      return left.slice(0, left.length - 1).concat(right);
    }
    return [points[0], points[end]];
  }

  /**
   * 4. Freehand Lasso Tool builder: simplifies freehand trace into clean closed GeoJSON Polygon.
   */
  function buildLassoGeoJSON(rawLatLngs, toleranceDeg) {
    if (!Array.isArray(rawLatLngs) || rawLatLngs.length < 3) return null;
    const pts = rawLatLngs.map((p) => (Array.isArray(p) ? [p[1], p[0]] : [p.lng, p.lat]));
    let tol = toleranceDeg;
    if (!(tol > 0)) {
      let minX = Infinity,
        maxX = -Infinity,
        minY = Infinity,
        maxY = -Infinity;
      for (const p of pts) {
        if (p[0] < minX) minX = p[0];
        if (p[0] > maxX) maxX = p[0];
        if (p[1] < minY) minY = p[1];
        if (p[1] > maxY) maxY = p[1];
      }
      const diag = Math.hypot(maxX - minX, maxY - minY);
      tol = Math.max(1e-6, diag * 0.008);
    }
    const simplified = pts.length > 6 ? simplifyDouglasPeucker(pts, tol) : pts;
    const ring = closeRingCoords(simplified.length >= 3 ? simplified : pts);
    if (!ring) return null;
    return { type: "Polygon", coordinates: [ring] };
  }

  /**
   * 5. Point-and-Click Vertex Editor pure operations: move, insert, delete vertices on a Polygon.
   */
  function extractOuterVertices(geometry) {
    if (!geometry) return [];
    let ring = null;
    if (geometry.type === "Polygon" && Array.isArray(geometry.coordinates) && geometry.coordinates[0]) {
      ring = geometry.coordinates[0];
    } else if (
      geometry.type === "MultiPolygon" &&
      Array.isArray(geometry.coordinates) &&
      geometry.coordinates[0] &&
      geometry.coordinates[0][0]
    ) {
      ring = geometry.coordinates[0][0];
    }
    if (!ring || ring.length < 4) return [];
    // Drop closing duplicate vertex
    const open = ring.slice(0, ring.length - 1);
    return open.map((c) => ({ lat: Number(c[1]), lng: Number(c[0]) }));
  }

  function applyVertexEdit(geometry, op) {
    const verts = extractOuterVertices(geometry);
    if (verts.length < 3) return geometry;
    const next = verts.map((v) => ({ lat: v.lat, lng: v.lng }));
    if (op.type === "move" && op.index >= 0 && op.index < next.length) {
      next[op.index] = { lat: Number(op.lat), lng: Number(op.lng) };
    } else if (op.type === "insert" && op.afterIndex >= 0 && op.afterIndex < next.length) {
      next.splice(op.afterIndex + 1, 0, { lat: Number(op.lat), lng: Number(op.lng) });
    } else if (op.type === "delete" && op.index >= 0 && op.index < next.length) {
      if (next.length <= 3) return geometry; // Keep at least a valid triangle
      next.splice(op.index, 1);
    }
    return buildPolygonGeoJSON(next) || geometry;
  }

  /**
   * 6. Vertex Snapping helper: snaps cursor to nearest vertex within `thresholdPx` screen pixels.
   */
  function findSnapVertex(cursorPx, candidateLatLngs, projectFn, thresholdPx) {
    const thresh = thresholdPx || 14;
    let best = null;
    let bestDist = thresh;
    for (let i = 0; i < candidateLatLngs.length; i++) {
      const cand = candidateLatLngs[i];
      const pt = projectFn(cand);
      if (!pt) continue;
      const d = Math.hypot(pt.x - cursorPx.x, pt.y - cursorPx.y);
      if (d <= bestDist) {
        bestDist = d;
        best = { snapped: true, lat: cand.lat, lng: cand.lng, distPx: d };
      }
    }
    return best;
  }

  /**
   * 7. Undo / Redo Snapshot Stack for study-area collection edits.
   */
  function createHistoryStack(maxSnapshots) {
    const cap = maxSnapshots || 40;
    const undoStack = [];
    const redoStack = [];
    return {
      push(snapshot) {
        undoStack.push(JSON.parse(JSON.stringify(snapshot)));
        if (undoStack.length > cap) undoStack.shift();
        redoStack.length = 0;
      },
      undo(currentSnapshot) {
        if (undoStack.length === 0) return null;
        redoStack.push(JSON.parse(JSON.stringify(currentSnapshot)));
        return undoStack.pop();
      },
      redo(currentSnapshot) {
        if (redoStack.length === 0) return null;
        undoStack.push(JSON.parse(JSON.stringify(currentSnapshot)));
        return redoStack.pop();
      },
      canUndo() {
        return undoStack.length > 0;
      },
      canRedo() {
        return redoStack.length > 0;
      },
      clear() {
        undoStack.length = 0;
        redoStack.length = 0;
      },
    };
  }

  const WaPORGeometry = {
    haversineDistanceMeters,
    buildPolygonGeoJSON,
    buildRectangleGeoJSON,
    buildGeodesicCircleGeoJSON,
    simplifyDouglasPeucker,
    buildLassoGeoJSON,
    extractOuterVertices,
    applyVertexEdit,
    findSnapVertex,
    createHistoryStack,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = WaPORGeometry;
  }
  if (root) {
    root.WaPORGeometry = WaPORGeometry;
  }

  // ---------------------------------------------------------------------------
  // Interactive Leaflet Selection & Vertex-Edit Engine (Browser only)
  // ---------------------------------------------------------------------------
  if (!root || typeof root.L === "undefined") {
    return;
  }

  const L = root.L;

  /**
   * Create the interactive Photoshop-style selection engine attached to a Leaflet map.
   * Callbacks:
   *   - `getSnapCandidates()`: returns array of `{lat, lng}` vertices from existing areas
   *   - `onShapeCreated(geometry, toolName)`: fired when Polygon/Rect/Circle/Lasso finishes
   *   - `onMagicWandClick(latlng)`: fired when Magic Wand clicks the map
   *   - `onEditCommitted(areaUid, newGeometry)`: fired when a vertex is moved/added/deleted
   *   - `onToolChanged(toolName)`: fired when active tool changes
   *   - `onStatusHint(msg)`: live drawing hint text (snapping, radius, vertex count)
   */
  root.createWaPORSelectionEngine = function createWaPORSelectionEngine(map, callbacks) {
    const cb = callbacks || {};
    let activeTool = null; // null | 'polygon' | 'rectangle' | 'circle' | 'lasso' | 'edit' | 'magic_wand'

    // Temporary overlay group for live previews, snap ring, and vertex handles
    const previewGroup = L.layerGroup().addTo(map);
    const editGroup = L.layerGroup().addTo(map);
    const snapMarker = L.circleMarker([0, 0], {
      radius: 8,
      color: "#F59E0B",
      weight: 2.5,
      fillColor: "#FEF3C7",
      fillOpacity: 0.75,
      interactive: false,
    });

    // Polygon drawing state
    let polyPoints = [];
    let polyRubberLine = null;
    let polyPreviewFill = null;
    let polyVertexDots = [];

    // Drag-draw state (rectangle, circle, lasso)
    let isDragging = false;
    let dragStart = null;
    let dragLayer = null;
    let dragRadiusLine = null;
    let dragTooltip = null;
    let lassoPoints = [];

    // Vertex edit state
    let editingAreaUid = null;
    let editingGeometry = null;

    function projectLatLng(ll) {
      return map.latLngToContainerPoint(L.latLng(ll.lat, ll.lng));
    }

    function resolveSnap(latlng, extraPoints) {
      const existing = typeof cb.getSnapCandidates === "function" ? cb.getSnapCandidates() : [];
      const allCands = extraPoints && extraPoints.length ? existing.concat(extraPoints) : existing;
      if (!allCands.length) {
        if (map.hasLayer(snapMarker)) map.removeLayer(snapMarker);
        return { latlng, snapped: false };
      }
      const cursorPx = map.latLngToContainerPoint(latlng);
      const hit = findSnapVertex(cursorPx, allCands, projectLatLng, 14);
      if (hit && hit.snapped) {
        snapMarker.setLatLng([hit.lat, hit.lng]);
        if (!map.hasLayer(snapMarker)) snapMarker.addTo(map);
        return { latlng: L.latLng(hit.lat, hit.lng), snapped: true };
      }
      if (map.hasLayer(snapMarker)) map.removeLayer(snapMarker);
      return { latlng, snapped: false };
    }

    function clearTransientPreviews() {
      previewGroup.clearLayers();
      if (map.hasLayer(snapMarker)) map.removeLayer(snapMarker);
      polyPoints = [];
      polyRubberLine = null;
      polyPreviewFill = null;
      polyVertexDots = [];
      isDragging = false;
      dragStart = null;
      dragLayer = null;
      dragRadiusLine = null;
      dragTooltip = null;
      lassoPoints = [];
      if (map.dragging && !map.dragging.enabled()) {
        map.dragging.enable();
      }
    }

    function clearEditHandles() {
      editGroup.clearLayers();
      editingAreaUid = null;
      editingGeometry = null;
      if (map.hasLayer(snapMarker)) map.removeLayer(snapMarker);
    }

    function setHint(text) {
      if (typeof cb.onStatusHint === "function") cb.onStatusHint(text || "");
    }

    function deactivate() {
      clearTransientPreviews();
      clearEditHandles();
      activeTool = null;
      map.getContainer().style.cursor = "";
      if (map.doubleClickZoom && !map.doubleClickZoom.enabled()) {
        map.doubleClickZoom.enable();
      }
      if (typeof cb.onToolChanged === "function") cb.onToolChanged(null);
      setHint("");
    }

    function activateTool(toolName, editTarget) {
      if (activeTool === toolName && toolName !== "edit") {
        deactivate();
        return;
      }
      deactivate();
      activeTool = toolName;
      if (toolName === "polygon") {
        map.getContainer().style.cursor = "crosshair";
        if (map.doubleClickZoom) map.doubleClickZoom.disable();
        setHint("Polygon: click vertices (auto-snaps to nearby corners). Double-click or press Enter to close.");
      } else if (toolName === "rectangle") {
        map.getContainer().style.cursor = "crosshair";
        if (map.dragging) map.dragging.disable();
        setHint("Rectangle: click and drag on the map to draw a bounding box.");
      } else if (toolName === "circle") {
        map.getContainer().style.cursor = "crosshair";
        if (map.dragging) map.dragging.disable();
        setHint("Circle: click center point and drag outward to set radius.");
      } else if (toolName === "lasso") {
        map.getContainer().style.cursor = "crosshair";
        if (map.dragging) map.dragging.disable();
        setHint("Freehand Lasso: hold mouse button and trace freely around any field boundary.");
      } else if (toolName === "magic_wand") {
        map.getContainer().style.cursor = "cell";
        setHint("Magic Wand: click inside any field or parcel to auto-detect its boundary.");
      } else if (toolName === "edit") {
        if (!editTarget || !editTarget.geometry) {
          activeTool = null;
          setHint("Select a study area first to edit its vertices.");
          if (typeof cb.onToolChanged === "function") cb.onToolChanged(null);
          return;
        }
        map.getContainer().style.cursor = "default";
        startVertexEditor(editTarget.uid, editTarget.geometry);
        setHint("Edit Mode: drag white handles to move (with snap), click '+' midpoints to add, right-click vertex to delete.");
      }
      if (typeof cb.onToolChanged === "function") cb.onToolChanged(activeTool);
    }

    // ---- Polygon tool logic ----
    function redrawPolygonPreview(cursorLatLng) {
      previewGroup.clearLayers();
      polyVertexDots = [];
      if (polyPoints.length === 0) return;

      const ptsWithCursor = cursorLatLng ? polyPoints.concat([cursorLatLng]) : polyPoints.slice();
      if (ptsWithCursor.length >= 3) {
        polyPreviewFill = L.polygon(ptsWithCursor, {
          color: "#0D9488",
          weight: 2,
          dashArray: "5 4",
          fillColor: "#14B8A6",
          fillOpacity: 0.2,
          interactive: false,
        }).addTo(previewGroup);
      } else if (ptsWithCursor.length >= 2) {
        polyRubberLine = L.polyline(ptsWithCursor, {
          color: "#0D9488",
          weight: 2.2,
          dashArray: "5 4",
          interactive: false,
        }).addTo(previewGroup);
      }
      polyPoints.forEach((pt, idx) => {
        const dot = L.circleMarker(pt, {
          radius: idx === 0 ? 6 : 4.5,
          color: idx === 0 ? "#EA580C" : "#0F766E",
          weight: 2,
          fillColor: "#FFFFFF",
          fillOpacity: 1,
          interactive: false,
        }).addTo(previewGroup);
        polyVertexDots.push(dot);
      });
    }

    function finishPolygon() {
      if (polyPoints.length < 3) {
        clearTransientPreviews();
        return;
      }
      const gj = buildPolygonGeoJSON(polyPoints);
      deactivate();
      if (gj && typeof cb.onShapeCreated === "function") {
        cb.onShapeCreated(gj, "polygon");
      }
    }

    // ---- Vertex Editor logic ----
    function startVertexEditor(areaUid, geometry) {
      clearEditHandles();
      editingAreaUid = areaUid;
      editingGeometry = geometry;
      renderVertexHandles();
    }

    function renderVertexHandles() {
      editGroup.clearLayers();
      const verts = extractOuterVertices(editingGeometry);
      if (verts.length < 3) return;

      // Dashed active outline
      L.polygon(
        verts.map((v) => [v.lat, v.lng]),
        {
          color: "#2DD4BF",
          weight: 2.5,
          dashArray: "6 4",
          fillColor: "#14B8A6",
          fillOpacity: 0.14,
          interactive: false,
        }
      ).addTo(editGroup);

      // Ghost midpoint handles to ADD vertices
      for (let i = 0; i < verts.length; i++) {
        const a = verts[i];
        const b = verts[(i + 1) % verts.length];
        const midLat = (a.lat + b.lat) / 2;
        const midLng = (a.lng + b.lng) / 2;
        const midIcon = L.divIcon({
          className: "vertex-mid-handle",
          html: "<span>+</span>",
          iconSize: [16, 16],
          iconAnchor: [8, 8],
        });
        const midMarker = L.marker([midLat, midLng], { icon: midIcon, draggable: false }).addTo(editGroup);
        const afterIdx = i;
        midMarker.on("click", (evt) => {
          L.DomEvent.stopPropagation(evt);
          const updated = applyVertexEdit(editingGeometry, {
            type: "insert",
            afterIndex: afterIdx,
            lat: midLat,
            lng: midLng,
          });
          editingGeometry = updated;
          renderVertexHandles();
          if (typeof cb.onEditCommitted === "function") {
            cb.onEditCommitted(editingAreaUid, updated);
          }
        });
      }

      // Main draggable vertex handles (move with snap + right-click/Alt-click delete)
      verts.forEach((v, idx) => {
        const vIcon = L.divIcon({
          className: "vertex-handle",
          iconSize: [14, 14],
          iconAnchor: [7, 7],
        });
        const marker = L.marker([v.lat, v.lng], { icon: vIcon, draggable: true }).addTo(editGroup);

        marker.on("drag", (evt) => {
          const ll = evt.target.getLatLng();
          const snapped = resolveSnap(ll, []);
          if (snapped.snapped) {
            marker.setLatLng(snapped.latlng);
          }
        });

        marker.on("dragend", (evt) => {
          if (map.hasLayer(snapMarker)) map.removeLayer(snapMarker);
          const ll = evt.target.getLatLng();
          const updated = applyVertexEdit(editingGeometry, {
            type: "move",
            index: idx,
            lat: ll.lat,
            lng: ll.lng,
          });
          editingGeometry = updated;
          renderVertexHandles();
          if (typeof cb.onEditCommitted === "function") {
            cb.onEditCommitted(editingAreaUid, updated);
          }
        });

        const deleteHandler = (evt) => {
          L.DomEvent.preventDefault(evt);
          L.DomEvent.stopPropagation(evt);
          if (verts.length <= 3) {
            setHint("A polygon must keep at least 3 vertices.");
            return;
          }
          const updated = applyVertexEdit(editingGeometry, { type: "delete", index: idx });
          editingGeometry = updated;
          renderVertexHandles();
          if (typeof cb.onEditCommitted === "function") {
            cb.onEditCommitted(editingAreaUid, updated);
          }
        };

        marker.on("contextmenu", deleteHandler);
        marker.on("click", (evt) => {
          if (evt.originalEvent && (evt.originalEvent.altKey || evt.originalEvent.shiftKey)) {
            deleteHandler(evt);
          }
        });
      });
    }

    // ---- Map Event Wiring ----
    map.on("click", (evt) => {
      if (activeTool === "magic_wand") {
        if (typeof cb.onMagicWandClick === "function") {
          cb.onMagicWandClick(evt.latlng);
        }
        return;
      }
      if (activeTool === "polygon") {
        // Check if clicking near the first vertex to close cleanly
        if (polyPoints.length >= 3) {
          const p0 = map.latLngToContainerPoint(polyPoints[0]);
          const pc = map.latLngToContainerPoint(evt.latlng);
          if (Math.hypot(p0.x - pc.x, p0.y - pc.y) <= 14) {
            finishPolygon();
            return;
          }
        }
        const snapped = resolveSnap(evt.latlng, polyPoints);
        polyPoints.push(snapped.latlng);
        redrawPolygonPreview(snapped.latlng);
        setHint(
          `Polygon: ${polyPoints.length} vertices${snapped.snapped ? " (snapped!)" : ""}. Click start point or double-click to finish.`
        );
      }
    });

    map.on("dblclick", (evt) => {
      if (activeTool === "polygon") {
        L.DomEvent.stopPropagation(evt);
        finishPolygon();
      }
    });

    map.on("mousedown", (evt) => {
      if (evt.originalEvent && evt.originalEvent.button !== 0) return;
      if (activeTool === "rectangle" || activeTool === "circle" || activeTool === "lasso") {
        isDragging = true;
        const snapped = activeTool === "rectangle" ? resolveSnap(evt.latlng, []) : { latlng: evt.latlng };
        dragStart = snapped.latlng;
        if (activeTool === "lasso") {
          lassoPoints = [evt.latlng];
        }
      }
    });

    map.on("mousemove", (evt) => {
      if (activeTool === "polygon") {
        const snapped = resolveSnap(evt.latlng, polyPoints);
        if (polyPoints.length > 0) {
          redrawPolygonPreview(snapped.latlng);
        }
        return;
      }

      if (!isDragging || !dragStart) return;

      if (activeTool === "rectangle") {
        const snapped = resolveSnap(evt.latlng, []);
        const bounds = L.latLngBounds(dragStart, snapped.latlng);
        if (!dragLayer) {
          dragLayer = L.rectangle(bounds, {
            color: "#0D9488",
            weight: 2.2,
            dashArray: "5 4",
            fillColor: "#14B8A6",
            fillOpacity: 0.2,
            interactive: false,
          }).addTo(previewGroup);
        } else {
          dragLayer.setBounds(bounds);
        }
        const wM = haversineDistanceMeters(bounds.getSouth(), bounds.getWest(), bounds.getSouth(), bounds.getEast());
        const hM = haversineDistanceMeters(bounds.getSouth(), bounds.getWest(), bounds.getNorth(), bounds.getWest());
        const ha = (wM * hM) / 10000;
        setHint(`Rectangle: ${ha >= 100 ? (ha / 100).toFixed(2) + " km²" : ha.toFixed(1) + " ha"}`);
      } else if (activeTool === "circle") {
        const radiusM = haversineDistanceMeters(dragStart.lat, dragStart.lng, evt.latlng.lat, evt.latlng.lng);
        const gj = buildGeodesicCircleGeoJSON(dragStart, Math.max(10, radiusM), 48);
        previewGroup.clearLayers();
        if (gj) {
          const ringLatLng = gj.coordinates[0].map((c) => [c[1], c[0]]);
          dragLayer = L.polygon(ringLatLng, {
            color: "#0D9488",
            weight: 2.2,
            dashArray: "5 4",
            fillColor: "#14B8A6",
            fillOpacity: 0.2,
            interactive: false,
          }).addTo(previewGroup);
        }
        dragRadiusLine = L.polyline([dragStart, evt.latlng], {
          color: "#EA580C",
          weight: 2,
          dashArray: "4 4",
          interactive: false,
        }).addTo(previewGroup);
        const areaHa = (Math.PI * radiusM * radiusM) / 10000;
        const radTxt = radiusM >= 1000 ? `${(radiusM / 1000).toFixed(2)} km` : `${Math.round(radiusM)} m`;
        setHint(`Circle: radius ${radTxt} · area ${areaHa >= 100 ? (areaHa / 100).toFixed(2) + " km²" : areaHa.toFixed(1) + " ha"}`);
      } else if (activeTool === "lasso") {
        const last = lassoPoints[lassoPoints.length - 1];
        const pLast = map.latLngToContainerPoint(last);
        const pCur = map.latLngToContainerPoint(evt.latlng);
        if (Math.hypot(pCur.x - pLast.x, pCur.y - pLast.y) >= 4) {
          lassoPoints.push(evt.latlng);
          previewGroup.clearLayers();
          L.polygon(lassoPoints, {
            color: "#0D9488",
            weight: 2.2,
            dashArray: "4 3",
            fillColor: "#14B8A6",
            fillOpacity: 0.22,
            interactive: false,
          }).addTo(previewGroup);
          setHint(`Freehand Lasso: ${lassoPoints.length} trace points — release to close field.`);
        }
      }
    });

    function finalizeDrag(endLatLng) {
      if (!isDragging || !dragStart) return;
      const tool = activeTool;
      const start = dragStart;
      const trace = lassoPoints.slice();
      let gj = null;

      if (tool === "rectangle" && endLatLng) {
        gj = buildRectangleGeoJSON(start, endLatLng);
      } else if (tool === "circle" && endLatLng) {
        const rad = haversineDistanceMeters(start.lat, start.lng, endLatLng.lat, endLatLng.lng);
        gj = buildGeodesicCircleGeoJSON(start, rad, 64);
      } else if (tool === "lasso") {
        gj = buildLassoGeoJSON(trace);
      }
      deactivate();
      if (gj && typeof cb.onShapeCreated === "function") {
        cb.onShapeCreated(gj, tool);
      }
    }

    map.on("mouseup", (evt) => {
      if (isDragging) finalizeDrag(evt.latlng);
    });

    // Keyboard shortcuts for active drawing
    root.document.addEventListener("keydown", (evt) => {
      if (evt.target && ["INPUT", "TEXTAREA", "SELECT"].includes(evt.target.tagName)) return;
      if (evt.key === "Escape" && activeTool) {
        evt.preventDefault();
        deactivate();
      } else if (evt.key === "Enter" && activeTool === "polygon" && polyPoints.length >= 3) {
        evt.preventDefault();
        finishPolygon();
      } else if (evt.key === "Backspace" && activeTool === "polygon" && polyPoints.length > 0) {
        evt.preventDefault();
        polyPoints.pop();
        redrawPolygonPreview(null);
      }
    });

    return {
      activateTool,
      deactivate,
      getActiveTool: () => activeTool,
      refreshEditGeometry(areaUid, geometry) {
        if (activeTool === "edit" && editingAreaUid === areaUid) {
          editingGeometry = geometry;
          renderVertexHandles();
        }
      },
    };
  };
})(typeof window !== "undefined" ? window : globalThis);
