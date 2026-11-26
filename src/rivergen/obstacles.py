"""Explicit obstacle geometry (bridge piers, boulders, riprap islands, ...).

An obstacle is a JSON object (see docs/ASSET_FORMAT.md):

    {"id": "...", "kind": "pier|boulder|riprap_island|...",
     "shape": {"type": "circle", "center": [E, N], "r": 1.2}
            | {"type": "ellipse", "center": [E, N], "rx": 3, "ry": 5, "angle_deg": 20}
            | {"type": "polygon", "coords": [[E, N], ...]},
     "elevation": {"mode": "absolute_top" | "height_above_bed" | "below_water_surface",
                   "value": 1.0, "profile": "flat" | "dome"},
     "roughness_n": 0.05,
     "solid": true}

`solid` obstacles become impermeable wall cells in the solver (emergent piers). Non-solid obstacles
raise the bed inside their footprint and may be overtopped (boulders, sills, islands).
"""
from __future__ import annotations

import math

import numpy as np
import shapely
from shapely import affinity
from shapely.geometry import Point, Polygon, mapping

from .config import Grid


def geometry(obs: dict) -> Polygon:
    s = obs["shape"]
    t = s["type"]
    if t == "circle":
        return Point(*s["center"]).buffer(float(s["r"]), quad_segs=16)
    if t == "ellipse":
        g = Point(0, 0).buffer(1.0, quad_segs=16)
        g = affinity.scale(g, float(s["rx"]), float(s["ry"]), origin=(0, 0))
        g = affinity.rotate(g, float(s.get("angle_deg", 0.0)), origin=(0, 0))
        return affinity.translate(g, *s["center"])
    if t == "polygon":
        return Polygon(s["coords"])
    raise ValueError(f"unknown obstacle shape {t!r}")


def describe(obs: dict) -> dict:
    """Derived, engine-friendly description (bounding radius, centroid, outline ring)."""
    g = geometry(obs)
    c = g.centroid
    return {
        "centroid": [round(c.x, 3), round(c.y, 3)],
        "bounding_radius": round(max(Point(c).distance(Point(p)) for p in g.exterior.coords), 3),
        "area": round(g.area, 3),
        "outline": [[round(x, 3), round(y, 3)] for x, y in g.exterior.coords],
    }


def coverage(geom, grid: Grid, ss: int = 4):
    """Fractional cell coverage of `geom` on `grid` via ss x ss supersampling. Returns (r0, c0, frac)."""
    xmin, ymin, xmax, ymax = geom.bounds
    c0 = max(int(math.floor((xmin - grid.xmin) / grid.res)) - 1, 0)
    c1 = min(int(math.ceil((xmax - grid.xmin) / grid.res)) + 1, grid.nx)
    r0 = max(int(math.floor((grid.ymax - ymax) / grid.res)) - 1, 0)
    r1 = min(int(math.ceil((grid.ymax - ymin) / grid.res)) + 1, grid.ny)
    if c1 <= c0 or r1 <= r0:
        return r0, c0, np.zeros((0, 0))
    off = (np.arange(ss) + 0.5) / ss
    cols = c0 + (np.arange(c1 - c0)[:, None] + off[None, :]).ravel()
    rows = r0 + (np.arange(r1 - r0)[:, None] + off[None, :]).ravel()
    X, Y = np.meshgrid(grid.xmin + cols * grid.res, grid.ymax - rows * grid.res)
    inside = shapely.contains_xy(geom, X, Y).astype(np.float32)
    frac = inside.reshape(r1 - r0, ss, c1 - c0, ss).mean(axis=(1, 3))
    return r0, c0, frac


def dome_profile(geom, X, Y):
    """0 at the outline, 1 at the 'centre' (scaled distance to boundary), smooth cosine dome."""
    b = geom.exterior
    d = shapely.distance(b, shapely.points(X.ravel(), Y.ravel())).reshape(X.shape)
    dmax = max(d.max(), 1e-6)
    r = np.clip(d / dmax, 0, 1)
    return np.sin(r * math.pi / 2)


def apply(obstacles: list[dict], grid: Grid, bed: np.ndarray, wse_ref: np.ndarray, manning: np.ndarray,
          solid: np.ndarray, classes: np.ndarray, log=print) -> list[dict]:
    """Burn obstacles into bed / roughness / solid mask in-place. Returns derived per-obstacle info."""
    X, Y = grid.cell_centers()
    derived = []
    for obs in obstacles:
        if obs.get("enabled", True) is False:
            continue
        g = geometry(obs)
        r0, c0, frac = coverage(g, grid)
        if frac.size == 0 or frac.max() == 0:
            log(f"  obstacle {obs['id']}: outside grid, skipped")
            continue
        sl = (slice(r0, r0 + frac.shape[0]), slice(c0, c0 + frac.shape[1]))
        inside = frac > 0
        base = float(np.min(bed[sl][inside]))
        el = obs.get("elevation", {"mode": "height_above_bed", "value": 1.0})
        mode, val = el.get("mode"), float(el.get("value", 0.0))
        if mode == "absolute_top":
            top = val
        elif mode == "height_above_bed":
            top = base + val
        elif mode == "below_water_surface":
            top = float(np.median(wse_ref[sl][inside])) - val
        else:
            raise ValueError(f"{obs['id']}: unknown elevation mode {mode!r}")
        if el.get("profile", "flat") == "dome":
            prof = dome_profile(g, X[sl], Y[sl])
        else:
            prof = np.ones_like(frac)
        target = base + (top - base) * prof
        cur = bed[sl]
        raised = np.where(inside, np.maximum(cur, cur + (target - cur) * np.clip(frac, 0, 1)), cur)
        bed[sl] = raised
        n = float(obs.get("roughness_n", 0.05))
        manning[sl] = np.where(frac >= 0.25, np.maximum(manning[sl], n), manning[sl])
        if obs.get("solid", False):
            m = frac >= 0.5
            solid[sl] |= m
            classes[sl] = np.where(m, 4, classes[sl])
            ncells = int(m.sum())
        else:
            classes[sl] = np.where(frac >= 0.5, np.where(classes[sl] == 4, 4, 3), classes[sl])
            ncells = int((frac >= 0.5).sum())
        info = {"id": obs["id"], "base_elevation": round(base, 3), "top_elevation": round(top, 3),
                "height": round(top - base, 3), "cells": ncells, **describe(obs)}
        if obs.get("solid") and ncells == 0:
            log(f"  WARNING obstacle {obs['id']} is smaller than half a cell – not resolved as solid; "
                f"use a finer grid resolution")
        derived.append(info)
        log(f"  obstacle {obs['id']:28s} {obs.get('kind', ''):14s} top={top:.2f} m  h={top - base:.2f} m  "
            f"cells={ncells}{'  SOLID' if obs.get('solid') else ''}")
    return derived


def to_geojson(obstacles: list[dict], derived: list[dict], to_local=None) -> dict:
    dmap = {d["id"]: d for d in derived}
    feats = []
    for o in obstacles:
        if o.get("enabled", True) is False:
            continue
        g = geometry(o)
        props = {k: v for k, v in o.items() if k not in ("shape",)}
        props["shape"] = o["shape"]
        props.update(dmap.get(o["id"], {}))
        props.pop("outline", None)
        feats.append({"type": "Feature", "id": o["id"], "properties": props, "geometry": mapping(g)})
    return {"type": "FeatureCollection", "features": feats}
