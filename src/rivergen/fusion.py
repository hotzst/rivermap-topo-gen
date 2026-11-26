"""Fusion: combine evidence from the topo, imagery and video channels into obstacle candidates.

1. Every evidence item is reduced to a point in the project CRS (polygon -> representative point,
   whitewater -> its upstream tip) with a positional uncertainty.
2. Items within `cluster_radius` (+ their uncertainty) are clustered.
3. A cluster becomes an obstacle candidate if it contains object evidence (topo emergent object,
   video pier/boulder) or hydraulic evidence from two channels (imagery whitewater + video hole/wave).
   Single-channel hydraulic evidence is kept as a *hint* (shown in the viewer, never modelled).
4. Confidence = noisy-OR of the items' confidences, counted once per channel (max per channel).
5. Status:  modelled  – an obstacle in the edits file already explains it (corroboration)
            rejected  – listed in edits["rejected_candidates"]
            auto      – object evidence, >= min_channels channels, >= min_confidence: enters the model
            suggested – shown in the viewer for manual acceptance
            hint      – hydraulic evidence only

Manual edits always win: fusion never changes or removes an obstacle from the edits file.
"""
from __future__ import annotations

import numpy as np
from shapely.geometry import Point, shape

from .evidence import point_of
from .obstacles import geometry as obstacle_geometry


def _cluster(items, radius):
    clusters = []
    for it in sorted(items, key=lambda f: -f["properties"]["confidence"]):
        x, y = point_of(it)
        r = radius + it["properties"].get("uncertainty_m", 0)
        best = None
        for c in clusters:
            d = np.hypot(c["x"] - x, c["y"] - y)
            if d <= r + c["unc"] and (best is None or d < best[0]):
                best = (d, c)
        if best:
            c = best[1]
            c["items"].append(it)
            w = np.array([i["properties"]["confidence"] / max(i["properties"].get("uncertainty_m", 1), 1) for i in c["items"]])
            pts = np.array([point_of(i) for i in c["items"]])
            c["x"], c["y"] = (pts * w[:, None]).sum(0) / w.sum()
            c["unc"] = min(i["properties"].get("uncertainty_m", 1) for i in c["items"])
        else:
            clusters.append({"x": x, "y": y, "unc": it["properties"].get("uncertainty_m", 1), "items": [it]})
    return clusters


def _suggest_obstacle(c, kind) -> dict:
    items = c["items"]
    topo = [i for i in items if i["properties"]["channel"] == "topo"]
    vid = [i for i in items if i["properties"]["channel"] == "video"]
    radius = next((float(i["properties"]["radius"]) for i in vid if i["properties"].get("radius")), 1.0)
    if topo:
        t = max(topo, key=lambda i: i["properties"]["area_m2"])
        g = shape(t["geometry"])
        ring = [[round(x, 2), round(y, 2)] for x, y in g.exterior.coords]
        return {"kind": kind, "shape": {"type": "polygon", "coords": ring},
                "elevation": {"mode": "absolute_top", "value": t["properties"]["top_elevation"], "profile": "dome"},
                "roughness_n": 0.05, "solid": kind == "pier"}
    center = [round(c["x"], 2), round(c["y"], 2)]
    if kind == "pier":
        return {"kind": "pier", "shape": {"type": "circle", "center": center, "r": radius},
                "elevation": {"mode": "height_above_bed", "value": 6.0, "profile": "flat"},
                "roughness_n": 0.015, "solid": True}
    return {"kind": "boulder", "shape": {"type": "circle", "center": center, "r": radius},
            "elevation": {"mode": "below_water_surface", "value": 0.2, "profile": "dome"},
            "roughness_n": 0.05, "solid": False,
            "assumption": "submergence 0.2 m assumed (whitewater/hole implies a shallow obstruction)"}


def fuse(evidence: list[dict], edits: dict, cfg: dict) -> list[dict]:
    radius = float(cfg.get("cluster_radius", 10.0))
    auto = cfg.get("auto_accept") or {}
    min_ch, min_conf = int(auto.get("min_channels", 2)), float(auto.get("min_confidence", 0.75))
    rejected = set(edits.get("rejected_candidates", []))
    modelled = [(o["id"], obstacle_geometry(o)) for o in edits.get("obstacles", []) if o.get("enabled", True) is not False]
    items = [e for e in evidence if e["properties"]["kind"] in ("object", "hydraulic_feature")]
    out = []
    for c in _cluster(items, radius):
        props = [i["properties"] for i in c["items"]]
        by_ch = {}
        for p in props:
            by_ch[p["channel"]] = max(by_ch.get(p["channel"], 0.0), p["confidence"])
        conf = 1.0 - float(np.prod([1.0 - v for v in by_ch.values()]))
        has_object = any(p["kind"] == "object" for p in props)
        hyd_channels = {p["channel"] for p in props if p["kind"] == "hydraulic_feature"}
        types = {p["type"] for p in props}
        if "pier" in types:
            kind = "pier"
        elif any(p["type"] == "emergent_object" and p.get("area_m2", 0) > 60 for p in props):
            kind = "island"
        else:
            kind = "boulder"
        cid = f"cand-{int(round(c['x'] / 2) * 2)}-{int(round(c['y'] / 2) * 2)}"
        pt = Point(c["x"], c["y"])
        explained = [oid for oid, g in modelled if g.distance(pt) <= max(5.0, c["unc"])]
        if cid in rejected:
            status = "rejected"
        elif explained:
            status = "modelled"
        elif not has_object and len(hyd_channels) < 2:
            status = "hint"
        elif has_object and len(by_ch) >= min_ch and conf >= min_conf:
            # only *observed* objects enter automatically; an obstacle inferred purely from hydraulic
            # signs (whitewater + hole) stays a suggestion because its geometry is a guess
            status = "auto"
        else:
            status = "suggested"
        cand = {"id": cid, "status": status, "kind": kind, "position": [round(c["x"], 2), round(c["y"], 2)],
                "uncertainty_m": round(c["unc"], 1), "confidence": round(conf, 2),
                "channels": sorted(by_ch), "evidence": [i["id"] for i in c["items"]],
                "explained_by": explained}
        if status != "hint":
            cand["obstacle"] = {"id": cid, **_suggest_obstacle(c, kind),
                                "source": f"fusion of {', '.join(sorted(by_ch))} evidence: {', '.join(cand['evidence'])}",
                                "confidence": f"fused {conf:.2f}"}
        out.append(cand)
    order = {"auto": 0, "suggested": 1, "modelled": 2, "hint": 3, "rejected": 4}
    return sorted(out, key=lambda c: (order[c["status"]], -c["confidence"]))
