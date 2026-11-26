"""Per-channel evidence extraction in the common frame (project CRS + model grid + river stationing).

Evidence = a GeoJSON feature with properties
    channel     topo | imagery | video
    kind        object | hydraulic_feature | landmark | other
    type        finer label (emergent_object, whitewater, pier, boulder, hole, bridge, ...)
    confidence  0..1, how sure this channel is about this item
    uncertainty_m  positional uncertainty
Every downstream decision (fusion, validation) only works on evidence, never on raw channel data,
so channels / providers can be replaced independently.
"""
from __future__ import annotations

import re

import numpy as np
import shapely
from rasterio import features
from scipy import ndimage
from shapely.geometry import LineString, mapping, shape
from shapely.ops import unary_union

from .config import Grid


def _polys(mask: np.ndarray, grid: Grid):
    for g, v in features.shapes(mask.astype(np.uint8), mask=mask, transform=grid.transform()):
        if v:
            yield shape(g)


def topo_evidence(grid: Grid, dem, wse, water, S, line: LineString) -> list[dict]:
    """Emergent objects inside the wetted channel: enclosed non-water islands standing out of the
    survey water surface (piers, riprap islands, large boulders)."""
    holes = ndimage.binary_fill_holes(water) & ~water
    lab, n = ndimage.label(holes)
    out = []
    for i in range(1, n + 1):
        m = lab == i
        area = m.sum() * grid.res ** 2
        if area < 2 or area > 600:
            continue
        h = float(np.max(dem[m] - wse[m]))
        if h < 0.3:
            continue
        poly = unary_union(list(_polys(m, grid))).buffer(0)
        c = poly.representative_point()
        conf = min(0.95, 0.6 + 0.1 * h)
        out.append({"type": "Feature", "id": f"topo:emergent:{i}",
                    "properties": {"channel": "topo", "kind": "object", "type": "emergent_object",
                                   "confidence": round(conf, 2), "uncertainty_m": grid.res,
                                   "area_m2": round(area, 1), "height_above_water": round(h, 2),
                                   "top_elevation": round(float(np.max(dem[m])), 2),
                                   "station": round(float(line.project(c)), 1)},
                    "geometry": mapping(poly.simplify(grid.res / 2))})
    return out


def imagery_evidence(grid: Grid, whitewater_frac, water, S, line: LineString, min_area=6.0) -> list[dict]:
    """Whitewater / foam patches on the water: the imagery's hint that something below the surface
    (boulder, sill, ramp, pier) disturbs the flow. Its upstream tip is where the cause usually is."""
    ww = (whitewater_frac >= 0.3) & ndimage.binary_dilation(water, iterations=1)
    ww = ndimage.binary_closing(ww, iterations=1)
    lab, n = ndimage.label(ww)
    out = []
    for i in range(1, n + 1):
        m = lab == i
        area = m.sum() * grid.res ** 2
        if area < min_area:
            continue
        poly = unary_union(list(_polys(m, grid))).buffer(0)
        rr, cc = np.nonzero(m)
        k = int(np.argmin(S[rr, cc]))  # most upstream cell
        tip = (grid.xmin + (cc[k] + 0.5) * grid.res, grid.ymax - (rr[k] + 0.5) * grid.res)
        intensity = float(whitewater_frac[m].mean())
        conf = min(0.7, 0.3 + 0.01 * area ** 0.5 * 4 * intensity)
        out.append({"type": "Feature", "id": f"imagery:whitewater:{i}",
                    "properties": {"channel": "imagery", "kind": "hydraulic_feature", "type": "whitewater",
                                   "confidence": round(conf, 2), "uncertainty_m": 3.0,
                                   "area_m2": round(area, 1), "intensity": round(intensity, 2),
                                   "upstream_tip": [round(tip[0], 2), round(tip[1], 2)],
                                   "station_range": [round(float(S[m].min()), 1), round(float(S[m].max()), 1)]},
                    "geometry": mapping(poly.simplify(grid.res / 2))})
    return out


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def landmarks_from_decks(decks: list[dict], line: LineString) -> dict:
    """Bridge decks crossing the river -> named landmarks with their river station (used to register
    the video channel: 'we passed under bridge X at time t')."""
    out = {}
    for d in decks:
        poly = shape(d["geometry"])
        inter = poly.intersection(line)
        if inter.is_empty:
            continue
        c = inter.centroid
        carries = d["properties"].get("carries", "") or "bridge"
        parts = [p.strip() for p in carries.split(",") if p.strip()]
        main = next((p for p in parts if re.fullmatch(r"[AN]\d+", p)), None) \
            or ("railway" if "railways" in parts else None) \
            or next((p for p in parts if p not in ("roads", "national_roads")), None)
        station = float(line.project(c))
        lid = f"bridge-{_slug(main)}" if main else f"bridge-s{int(round(station))}"
        k = 2
        while lid in out:
            lid = f"bridge-{_slug(main)}-{k}"
            k += 1
        out[lid] = {"id": lid, "label": f"Bridge ({carries})" if main else "Bridge (unnamed road/path)",
                    "station": round(station, 1),
                    "point": [round(c.x, 2), round(c.y, 2)], "deck": d["id"],
                    "deck_elevation_min": d["properties"].get("deck_elevation_min")}
    return dict(sorted(out.items(), key=lambda kv: kv[1]["station"]))


def point_of(feat: dict) -> tuple[float, float]:
    p = feat["properties"]
    if p.get("type") == "whitewater" and p.get("upstream_tip"):
        return tuple(p["upstream_tip"])
    g = shape(feat["geometry"])
    c = g if g.geom_type == "Point" else g.representative_point()
    return c.x, c.y


__all__ = ["topo_evidence", "imagery_evidence", "landmarks_from_decks", "point_of", "shapely"]
