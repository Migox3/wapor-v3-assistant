"""Geometry validation and automatic Magic Wand parcel boundary detection for the WaPOR Assistant.

Capabilities:
  1. `validate_study_geometry`: checks GeoJSON/bbox polygons for self-intersections
     (`shapely.validation.explain_validity`), WGS84 bounds, minimum pixel viability,
     and WaPOR spatial-resolution area caps (L3 = 2,500 km², L2 = 50,000 km², L1 = 500,000 km²),
     returning actionable `{valid, code, reason, suggestion}` feedback plus optional auto-repaired geometry.
  2. `detect_magic_wand_boundary`: automatic parcel/field boundary detection from a clicked
     `(lon, lat)` point using:
       - OpenStreetMap Overpass API landuse/farmland/parcel polygons (preferred when available), OR
       - Satellite pixel-similarity region growing (`magic_select_connected_area`) with an
         adjustable `tolerance_pct` slider.
     Returns a preview GeoJSON polygon for the user to accept, adjust, or reject.
  3. `read_uploaded_vector_bytes`: parses `.geojson`, `.json`, `.kml`, `.zip` (Shapefile),
     and `.gpkg` uploads cleanly with strict size & CRS validation.
"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
import tempfile
from typing import Any
import zipfile
import zlib

import geopandas as gpd
import pandas as pd
import pyogrio
import requests
from shapely.geometry import GeometryCollection, MultiPolygon, Point, Polygon, box, mapping, shape
from shapely.ops import polygonize, unary_union
from shapely.validation import explain_validity

from wapor_client import AREA_CAPS_KM2, WaPORClient, WaPORValidationError, _geodesic_area_km2
from wapor_core import magic_select_connected_area

logger = logging.getLogger("wapor_mcp.geometry_tools")

OVERPASS_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)

_OSM_PARCEL_LANDUSES = (
    "farmland",
    "orchard",
    "vineyard",
    "meadow",
    "allotments",
    "greenhouse_horticulture",
    "plant_nursery",
    "farmyard",
    "grass",
)

MIN_AREA_HA_L3 = 0.04  # ~1 WaPOR L3 20 m pixel (400 m²)


def _extract_raw_geometry(region: Any) -> Polygon | MultiPolygon:
    """Parse an inline GeoJSON dict or 4-float bbox into a Shapely polygon WITHOUT silently repairing it."""
    if isinstance(region, (list, tuple)):
        if len(region) != 4:
            raise WaPORValidationError("Bounding box must contain 4 numbers: [xmin, ymin, xmax, ymax].")
        xmin, ymin, xmax, ymax = [float(x) for x in region]
        if xmin >= xmax or ymin >= ymax:
            raise WaPORValidationError("Bounding box must satisfy xmin < xmax and ymin < ymax.")
        return box(xmin, ymin, xmax, ymax)

    if isinstance(region, dict):
        gtype = region.get("type")
        if gtype == "FeatureCollection":
            feats = region.get("features") or []
            geoms = [shape(f["geometry"]) for f in feats if isinstance(f, dict) and f.get("geometry")]
            if not geoms:
                raise WaPORValidationError("GeoJSON FeatureCollection contains no geometries.")
            if len(geoms) == 1:
                geom = geoms[0]
            else:
                # Preserve invalidity if any individual polygon is self-intersecting before union
                for g in geoms:
                    if not g.is_valid:
                        return g  # type: ignore[return-value]
                geom = unary_union(geoms)
        elif gtype == "Feature":
            if not region.get("geometry"):
                raise WaPORValidationError("GeoJSON Feature has a null geometry.")
            geom = shape(region["geometry"])
        else:
            geom = shape(region)

        if isinstance(geom, GeometryCollection):
            polys = [g for g in geom.geoms if isinstance(g, (Polygon, MultiPolygon)) and not g.is_empty]
            if not polys:
                raise WaPORValidationError("Geometry collection contains no Polygon or MultiPolygon.")
            geom = polys[0] if len(polys) == 1 else unary_union(polys)

        if not isinstance(geom, (Polygon, MultiPolygon)):
            raise WaPORValidationError(
                f"Study area must be a Polygon or MultiPolygon, got '{geom.geom_type}'."
            )
        return geom

    raise WaPORValidationError("Expected an inline GeoJSON Polygon/MultiPolygon/Feature or [xmin, ymin, xmax, ymax] bbox.")


def validate_study_geometry(
    region: Any,
    *,
    level: str = "L3",
    auto_repair: bool = False,
) -> dict[str, Any]:
    """Validate a study-area geometry for topology, WGS84 bounds, and WaPOR resolution caps.

    Returns a structured dict:
      `{valid, code, reason, suggestion, area_km2, area_ha, centroid_lon, centroid_lat,
        bbox_wgs84, geometry, repaired_geometry, warnings}`
    """
    norm_level = (level or "L3").strip().upper()
    if norm_level not in AREA_CAPS_KM2:
        norm_level = "L3"

    try:
        geom = _extract_raw_geometry(region)
    except (WaPORValidationError, ValueError, TypeError, KeyError) as exc:
        return {
            "valid": False,
            "code": "INVALID_GEOMETRY_FORMAT",
            "reason": str(exc),
            "suggestion": "Draw a closed polygon/rectangle/circle on the map, or upload a valid GeoJSON, KML, or zipped Shapefile.",
            "area_km2": 0.0,
            "area_ha": 0.0,
            "geometry": None,
            "repaired_geometry": None,
            "warnings": [],
        }

    if geom.is_empty:
        return {
            "valid": False,
            "code": "EMPTY_GEOMETRY",
            "reason": "The selected geometry is empty.",
            "suggestion": "Draw a polygon with at least 3 distinct points on the map.",
            "area_km2": 0.0,
            "area_ha": 0.0,
            "geometry": None,
            "repaired_geometry": None,
            "warnings": [],
        }

    xmin, ymin, xmax, ymax = geom.bounds
    if xmin < -180.0 or xmax > 180.0 or ymin < -90.0 or ymax > 90.0:
        return {
            "valid": False,
            "code": "OUT_OF_WGS84_BOUNDS",
            "reason": f"Coordinates {[round(v, 4) for v in geom.bounds]} fall outside valid WGS84 longitude [-180, 180] / latitude [-90, 90].",
            "suggestion": "Ensure your file includes a valid .prj / CRS definition so it can be reprojected to EPSG:4326.",
            "area_km2": 0.0,
            "area_ha": 0.0,
            "geometry": None,
            "repaired_geometry": None,
            "warnings": [],
        }

    # Check self-intersections / invalid ring topology
    if not geom.is_valid:
        validity_msg = explain_validity(geom)
        repaired = geom.buffer(0)
        repaired_geojson: dict[str, Any] | None = None
        if isinstance(repaired, GeometryCollection):
            polys = [g for g in repaired.geoms if isinstance(g, (Polygon, MultiPolygon)) and not g.is_empty]
            repaired = unary_union(polys) if polys else Polygon()
        if isinstance(repaired, (Polygon, MultiPolygon)) and not repaired.is_empty and repaired.is_valid:
            repaired_geojson = mapping(repaired)

        if auto_repair and repaired_geojson is not None:
            geom = repaired  # type: ignore[assignment]
        else:
            return {
                "valid": False,
                "code": "SELF_INTERSECTION",
                "reason": f"Polygon boundary has a geometry error ({validity_msg}).",
                "suggestion": (
                    "Move the crossing vertex in Edit mode, redraw the boundary without crossing edges, "
                    "or click 'Auto-Fix Geometry' to repair the self-intersection cleanly."
                ),
                "area_km2": round(_geodesic_area_km2(repaired), 4) if repaired_geojson else 0.0,
                "area_ha": round(_geodesic_area_km2(repaired) * 100.0, 2) if repaired_geojson else 0.0,
                "geometry": mapping(geom),
                "repaired_geometry": repaired_geojson,
                "warnings": [validity_msg],
            }

    area_km2 = _geodesic_area_km2(geom)
    area_ha = area_km2 * 100.0
    centroid = geom.centroid
    cap_km2 = AREA_CAPS_KM2[norm_level]

    if area_ha < MIN_AREA_HA_L3:
        return {
            "valid": False,
            "code": "AREA_TOO_SMALL",
            "reason": f"Study area ({area_ha:.4f} ha) is smaller than a single 20 m WaPOR L3 pixel (0.04 ha).",
            "suggestion": "Draw a larger polygon covering at least one 20 m x 20 m pixel (>= 0.04 ha).",
            "area_km2": round(area_km2, 6),
            "area_ha": round(area_ha, 4),
            "centroid_lon": round(float(centroid.x), 6),
            "centroid_lat": round(float(centroid.y), 6),
            "bbox_wgs84": [round(float(v), 6) for v in geom.bounds],
            "geometry": mapping(geom),
            "repaired_geometry": None,
            "warnings": [],
        }

    if area_km2 > cap_km2:
        if norm_level == "L3" and area_km2 <= AREA_CAPS_KM2["L2"]:
            sugg = (
                f"Switch Resolution to L2 (100 m, cap {AREA_CAPS_KM2['L2']:,.0f} km²) or L1 (300 m, cap "
                f"{AREA_CAPS_KM2['L1']:,.0f} km²), or split the selection into smaller fields under {cap_km2:,.0f} km²."
            )
            recommended_level = "L2"
        elif norm_level in ("L3", "L2") and area_km2 <= AREA_CAPS_KM2["L1"]:
            sugg = (
                f"Switch Resolution to L1 (300 m, cap {AREA_CAPS_KM2['L1']:,.0f} km²), "
                f"or split your area into sub-regions under {cap_km2:,.0f} km²."
            )
            recommended_level = "L1"
        else:
            sugg = (
                f"Split this region into smaller sub-basins below {AREA_CAPS_KM2['L1']:,.0f} km² "
                "(the maximum per-call WaPOR L1 area limit)."
            )
            recommended_level = None

        return {
            "valid": False,
            "code": "AREA_TOO_LARGE",
            "reason": (
                f"Study area ({area_km2:,.2f} km² / {area_ha:,.0f} ha) exceeds the {norm_level} per-call "
                f"cap of {cap_km2:,.0f} km²."
            ),
            "suggestion": sugg,
            "recommended_level": recommended_level,
            "area_km2": round(area_km2, 4),
            "area_ha": round(area_ha, 2),
            "centroid_lon": round(float(centroid.x), 6),
            "centroid_lat": round(float(centroid.y), 6),
            "bbox_wgs84": [round(float(v), 6) for v in geom.bounds],
            "geometry": mapping(geom),
            "repaired_geometry": None,
            "warnings": [],
        }

    return {
        "valid": True,
        "code": "OK",
        "reason": f"Valid study area ({area_ha:,.2f} ha / {area_km2:,.4f} km²) for WaPOR {norm_level}.",
        "suggestion": "",
        "area_km2": round(area_km2, 4),
        "area_ha": round(area_ha, 2),
        "centroid_lon": round(float(centroid.x), 6),
        "centroid_lat": round(float(centroid.y), 6),
        "bbox_wgs84": [round(float(v), 6) for v in geom.bounds],
        "geometry": mapping(geom),
        "repaired_geometry": None,
        "warnings": [],
    }


def read_uploaded_vector_bytes(
    filename: str,
    raw_bytes: bytes,
    *,
    max_bytes: int = 15 * 1024 * 1024,
) -> dict[str, Any]:
    """Read & validate `.geojson`, `.json`, `.kml`, `.zip` (Shapefile), or `.gpkg` bytes into WGS84 GeoJSON."""
    allowed_exts = (".geojson", ".json", ".kml", ".zip", ".gpkg")
    suffix = Path(filename or "uploaded_area").suffix.lower()
    if suffix not in allowed_exts:
        raise WaPORValidationError(
            f"Unsupported file type '{suffix}'. Upload one of: {', '.join(allowed_exts)}."
        )
    if len(raw_bytes) == 0:
        raise WaPORValidationError(f"Uploaded file '{filename}' is empty (0 bytes).")
    if len(raw_bytes) > max_bytes:
        raise WaPORValidationError(
            f"Uploaded file '{filename}' ({len(raw_bytes) / (1024 * 1024):.1f} MB) exceeds the {max_bytes // (1024 * 1024)} MB limit."
        )

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        if suffix == ".zip":
            if not zipfile.is_zipfile(io.BytesIO(raw_bytes)):
                raise WaPORValidationError(f"'{filename}' is not a valid ZIP archive.")
            max_uncompressed = max_bytes * 5
            total_uncompressed = 0
            try:
                with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
                    members = [m for m in zf.infolist() if not m.is_dir()]
                    if len(members) > 64:
                        raise WaPORValidationError(
                            f"ZIP archive '{filename}' contains too many files ({len(members)} > 64)."
                        )
                    for member in members:
                        safe_name = Path(member.filename).name
                        if safe_name in ("", ".", ".."):
                            continue
                        target = tmp_path / safe_name
                        with zf.open(member, "r") as src_fh, target.open("wb") as dst_fh:
                            while True:
                                chunk = src_fh.read(65536)
                                if not chunk:
                                    break
                                total_uncompressed += len(chunk)
                                if total_uncompressed > max_uncompressed:
                                    raise WaPORValidationError(
                                        f"Uncompressed contents of '{filename}' exceed the {max_uncompressed // (1024 * 1024)} MB safety limit."
                                    )
                                dst_fh.write(chunk)
            except WaPORValidationError:
                raise
            except (zipfile.BadZipFile, zlib.error, OSError) as exc:
                raise WaPORValidationError(f"Corrupted or unreadable ZIP archive '{filename}': {exc}") from exc
            shps = list(tmp_path.glob("*.shp"))
            if not shps:
                raise WaPORValidationError(f"No '.shp' file found inside '{filename}'.")
            read_target = shps[0]
        else:
            read_target = tmp_path / f"upload{suffix}"
            read_target.write_bytes(raw_bytes)

        try:
            if suffix == ".kml":
                layers = pyogrio.list_layers(read_target)
                frames = []
                for lyr_name, _lyr_type in layers:
                    try:
                        df_part = pyogrio.read_dataframe(read_target, layer=str(lyr_name))
                        if not df_part.empty:
                            frames.append(df_part)
                    except (OSError, RuntimeError, ValueError) as lyr_exc:
                        logger.debug("Skipping KML layer '%s': %s", lyr_name, lyr_exc)
                if not frames:
                    gdf = pyogrio.read_dataframe(read_target)
                else:
                    gdf = gpd.GeoDataFrame(
                        pd.concat(frames, ignore_index=True),
                        crs=frames[0].crs or "EPSG:4326",
                    )
            else:
                gdf = pyogrio.read_dataframe(read_target)
        except (OSError, RuntimeError, ValueError) as exc:
            raise WaPORValidationError(f"Could not parse vector file '{filename}': {exc}") from exc

    if gdf.empty:
        raise WaPORValidationError(f"Vector file '{filename}' contains 0 features.")
    source_crs = str(gdf.crs) if gdf.crs is not None else "EPSG:4326"
    if gdf.crs is not None and gdf.crs.to_epsg() != 4326:
        gdf = gdf.to_crs(epsg=4326)
    gdf = gdf.force_2d()

    raw_geoms = [g for g in gdf.geometry if g is not None and not g.is_empty]
    polys_all: list[Polygon | MultiPolygon] = []
    for g in raw_geoms:
        cleaned = g.buffer(0) if not g.is_valid else g
        if isinstance(cleaned, GeometryCollection):
            polys_all.extend(p for p in cleaned.geoms if isinstance(p, (Polygon, MultiPolygon)) and not p.is_empty)
        elif isinstance(cleaned, (Polygon, MultiPolygon)) and not cleaned.is_empty:
            polys_all.append(cleaned)

    if not polys_all:
        raise WaPORValidationError(f"Uploaded file '{filename}' must contain Polygon or MultiPolygon geometry.")

    geom = unary_union(polys_all)
    xmin, ymin, xmax, ymax = geom.bounds
    if xmin < -180.0 or xmax > 180.0 or ymin < -90.0 or ymax > 90.0:
        raise WaPORValidationError(f"Coordinates {[xmin, ymin, xmax, ymax]} fall outside valid WGS84 bounds.")

    area_km2 = _geodesic_area_km2(geom)
    centroid = geom.centroid
    return {
        "filename": filename,
        "source_crs": source_crs,
        "feature_count": len(gdf),
        "area_km2": round(area_km2, 4),
        "area_ha": round(area_km2 * 100.0, 2),
        "centroid_lon": round(float(centroid.x), 6),
        "centroid_lat": round(float(centroid.y), 6),
        "bbox_wgs84": [round(float(b), 6) for b in geom.bounds],
        "geometry": mapping(geom),
    }


# ---------------------------------------------------------------------------
# Magic Wand Automatic Field / Parcel Boundary Detection
# ---------------------------------------------------------------------------


def _query_osm_parcel_polygon(lon: float, lat: float, timeout_s: float = 5.0) -> dict[str, Any] | None:
    """Query OpenStreetMap Overpass for a real farmland/landuse/parcel polygon containing `(lon, lat)`."""
    pt = Point(lon, lat)
    lu_regex = "|".join(_OSM_PARCEL_LANDUSES)
    query = (
        f"[out:json][timeout:{int(timeout_s)}];\n"
        f'(\n'
        f'  way["landuse"~"^{lu_regex}$"](around:25,{lat:.6f},{lon:.6f});\n'
        f'  relation["landuse"~"^{lu_regex}$"](around:25,{lat:.6f},{lon:.6f});\n'
        f'  way["crop"](around:25,{lat:.6f},{lon:.6f});\n'
        f'  way["natural"~"^(grassland|meadow|scrub|wood)$"](around:25,{lat:.6f},{lon:.6f});\n'
        f');\n'
        f"out body geom;\n"
    )
    headers = {"User-Agent": "WaPOR-v3-Assistant/1.2 (FAO WaPOR educational & research tool)"}

    for endpoint in OVERPASS_ENDPOINTS:
        try:
            resp = requests.post(endpoint, data={"data": query}, headers=headers, timeout=timeout_s)
            if resp.status_code != 200:
                continue
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            logger.debug("OSM Overpass query to %s failed: %s", endpoint, exc)
            continue

        candidates: list[tuple[float, Polygon, dict[str, Any]]] = []
        for elem in payload.get("elements") or []:
            etype = elem.get("type")
            tags = elem.get("tags") or {}
            poly: Polygon | None = None
            if etype == "way" and isinstance(elem.get("geometry"), list):
                coords = [(float(n["lon"]), float(n["lat"])) for n in elem["geometry"] if "lon" in n and "lat" in n]
                if len(coords) >= 4:
                    if coords[0] != coords[-1]:
                        coords.append(coords[0])
                    cand_p = Polygon(coords)
                    if not cand_p.is_valid:
                        cand_p = cand_p.buffer(0)
                    if isinstance(cand_p, Polygon) and not cand_p.is_empty:
                        poly = cand_p
            elif etype == "relation" and isinstance(elem.get("members"), list):
                lines = []
                for m in elem["members"]:
                    if m.get("role") in ("outer", "") and isinstance(m.get("geometry"), list):
                        coords = [(float(n["lon"]), float(n["lat"])) for n in m["geometry"] if "lon" in n and "lat" in n]
                        if len(coords) >= 2:
                            lines.append(coords)
                if lines:
                    from shapely.geometry import LineString

                    built = list(polygonize([LineString(ln) for ln in lines]))
                    if built:
                        merged = unary_union(built)
                        if isinstance(merged, Polygon) and not merged.is_empty:
                            poly = merged

            if poly is not None and (poly.contains(pt) or poly.distance(pt) < 0.00025):
                area_km2 = _geodesic_area_km2(poly)
                # Prefer field/parcel-scale polygons (0.04 ha to 25,000 ha), smallest enclosing first
                if 0.0004 <= area_km2 <= 250.0:
                    candidates.append((area_km2, poly, tags))

        if candidates:
            candidates.sort(key=lambda item: item[0])
            area_km2, best_poly, best_tags = candidates[0]
            centroid = best_poly.centroid
            name_hint = (
                best_tags.get("name")
                or best_tags.get("crop")
                or best_tags.get("landuse")
                or best_tags.get("natural")
                or "OSM Field Parcel"
            )
            return {
                "source_used": "OpenStreetMap Field/Parcel Boundary",
                "source_code": "osm",
                "suggested_name": str(name_hint).replace("_", " ").title(),
                "area_km2": round(area_km2, 4),
                "area_ha": round(area_km2 * 100.0, 2),
                "centroid_lon": round(float(centroid.x), 6),
                "centroid_lat": round(float(centroid.y), 6),
                "bbox_wgs84": [round(float(v), 6) for v in best_poly.bounds],
                "geometry": mapping(best_poly),
                "osm_tags": best_tags,
                "vertex_count": len(best_poly.exterior.coords) - 1,
                "preview_only": True,
            }
        # Reached Overpass successfully with 0 matching polygons — no need to retry mirror
        return None
    return None


def detect_magic_wand_boundary(
    client: WaPORClient,
    *,
    lon: float,
    lat: float,
    tolerance_pct: float = 15.0,
    source: str = "auto",
    variable: str | None = None,
    start: str = "2024-11-21",
    end: str = "2025-05-31",
    search_radius_m: float = 1500.0,
) -> dict[str, Any]:
    """Detect an automatic field/parcel boundary around `(lon, lat)` for Magic Wand preview.

    `source`:
      - `"auto"` (default): tries OpenStreetMap parcel/farmland polygons first, then falls back
        to WaPOR satellite pixel-similarity region growing (`tolerance_pct`).
      - `"osm"`: OpenStreetMap landuse/farmland boundaries only.
      - `"pixel"`: WaPOR satellite pixel-similarity region growing only (adjustable `tolerance_pct`).
    """
    if not (-180.0 <= float(lon) <= 180.0 and -90.0 <= float(lat) <= 90.0):
        raise WaPORValidationError(f"Clicked coordinates ({lon}, {lat}) are outside valid WGS84 bounds.")

    tol = max(2.0, min(60.0, float(tolerance_pct)))
    norm_src = (source or "auto").strip().lower()
    if norm_src not in ("auto", "osm", "pixel"):
        norm_src = "auto"

    if norm_src in ("auto", "osm"):
        osm_hit = _query_osm_parcel_polygon(lon=float(lon), lat=float(lat))
        if osm_hit is not None:
            osm_hit["tolerance_pct"] = tol
            return osm_hit
        if norm_src == "osm":
            raise WaPORValidationError(
                "No OpenStreetMap farmland or parcel polygon was found at that location. "
                "Switch Magic Wand source to 'Auto' or 'Satellite Pixel Similarity', or trace the field with the Lasso or Polygon tool."
            )

    # Pixel-similarity region growing on real WaPOR v3 satellite raster data
    px_res = magic_select_connected_area(
        client,
        lon=float(lon),
        lat=float(lat),
        variable=variable,
        start=start,
        end=end,
        relative_tolerance_pct=tol,
        search_radius_m=search_radius_m,
    )
    geom_dict = px_res.get("geometry") or px_res.get("polygon_geojson") or px_res.get("geojson_geometry")
    if not isinstance(geom_dict, dict):
        raise WaPORValidationError(
            px_res.get("warning")
            or px_res.get("note")
            or "Satellite pixel-similarity magic selection could not extract a valid polygon at that point."
        )
    g = shape(geom_dict)
    centroid = g.centroid
    return {
        "source_used": f"WaPOR Satellite Pixel Similarity ({px_res.get('variable_used', 'WaPOR v3')}, ±{tol:g}%)",
        "source_code": "pixel",
        "suggested_name": f"Auto Field ({px_res.get('area_ha', '')} ha)",
        "area_km2": px_res["area_km2"],
        "area_ha": px_res["area_ha"],
        "centroid_lon": round(float(centroid.x), 6),
        "centroid_lat": round(float(centroid.y), 6),
        "bbox_wgs84": [round(float(v), 6) for v in g.bounds],
        "geometry": geom_dict,
        "tolerance_pct": tol,
        "pixel_count": px_res.get("pixel_count"),
        "seed_value": px_res.get("seed_value"),
        "variable_used": px_res.get("variable_used"),
        "preview_only": True,
    }
