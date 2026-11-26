"""Stage C1b – validate the simulated flow against independent evidence.

Checks
  * imagery whitewater patches: does the model show a hydraulic disturbance there
    (Froude >= 0.7, unsteadiness >= 0.25 m/s, or a strong speed gradient)?
  * video hydraulic observations (wave, hole, eddy, ...): same check within their positional
    uncertainty; eddies are checked for reversed / near-zero flow.
  * video speeds between landmarks: boat speed vs simulated surface speed along the fast-water line.
    For drift segments (not paddling) this calibrates roughness: v ~ n^-0.6 at fixed discharge, so
    n_suggested = n * (v_model / v_observed)^(1/0.6).

The images and videos were taken at other discharges than the simulated scenario, so the
comparisons are qualitative unless the video's `discharge_m3s` matches the simulation.
Output: work/<name>/sim/validation.json
"""
from __future__ import annotations

import json

import numpy as np
from rasterio import features
from shapely.geometry import shape

from .config import Project
from .rasterio_utils import read_tif

SURFACE_FACTOR = 1.15  # surface / depth-averaged velocity for a logarithmic profile (typical 1.1–1.2)


def _disturbed(f, grid):
    gy, gx = np.gradient(f["speed"], grid.res)
    grad = np.hypot(gx, gy)
    return f["wet"] & ((f["froude"] >= 0.7) | (f["speed_std"] >= 0.25) | (grad >= 0.25))


def validate(project: Project, log=print) -> dict:
    grid = project.model_grid
    f = dict(np.load(project.sim_dir / "fields.npz"))
    sim = json.loads((project.sim_dir / "sim.json").read_text())
    ev = project.evidence_dir
    S = read_tif(project.model_dir / "station.tif")
    dist = _disturbed(f, grid)
    res = {"scenario_discharge_m3s": sim["discharge_m3s"], "whitewater": [], "video_features": [], "speed_segments": []}

    def load(name):
        p = ev / f"{name}.geojson"
        return json.loads(p.read_text())["features"] if p.exists() else []

    for w in load("imagery"):
        m = features.rasterize([(shape(w["geometry"]), 1)], out_shape=grid.shape, transform=grid.transform()).astype(bool)
        if not m.any():
            continue
        frac = float(dist[m].mean())
        res["whitewater"].append({"id": w["id"], "area_m2": w["properties"]["area_m2"],
                                  "model_disturbed_fraction": round(frac, 2), "match": frac >= 0.3})
    for o in load("video"):
        p = o["properties"]
        if p["kind"] != "hydraulic_feature":
            continue
        x, y = o["geometry"]["coordinates"]
        r = max(p.get("uncertainty_m", 5.0), 3.0)
        X, Y = grid.cell_centers()
        m = (np.hypot(X - x, Y - y) <= r) & f["wet"]
        if not m.any():
            res["video_features"].append({"id": o["id"], "type": p["type"], "match": False, "reason": "dry in model"})
            continue
        if p["type"] in ("eddy", "eddy_line"):
            ok = bool((f["speed"][m] < 0.3).any() or (f["speed_std"][m] > 0.25).any())
        else:
            ok = bool(dist[m].mean() >= 0.2)
        res["video_features"].append({"id": o["id"], "type": p["type"], "match": ok})

    segs = json.loads((ev / "video_segments.json").read_text()) if (ev / "video_segments.json").exists() else []
    n_now = float(json.loads((project.model_dir / "model.json").read_text()).get("manning_n_bed", 0.032))
    for sg in segs:
        if not sg.get("plausible", True):
            continue
        m = f["wet"] & (S >= sg["station0"]) & (S <= sg["station1"])
        if m.sum() < 10:
            continue
        # fast-water line: per 5 m station bin the 90th percentile speed (where a boat tends to be)
        bins = np.arange(sg["station0"], sg["station1"] + 5, 5)
        vb = [np.percentile(f["speed"][m & (S >= a) & (S < b)], 90) for a, b in zip(bins, bins[1:])
              if (m & (S >= a) & (S < b)).sum() > 3]
        if not vb:
            continue
        # travel-time-consistent mean speed (harmonic mean over equal-length bins)
        v_model = SURFACE_FACTOR * len(vb) / sum(1 / max(v, 0.05) for v in vb)
        item = {**sg, "model_surface_speed_ms": round(v_model, 2),
                "ratio_model_to_observed": round(v_model / sg["speed_ms"], 2)}
        q_vid = sg.get("discharge_m3s")
        comparable = q_vid is not None and abs(q_vid - sim["discharge_m3s"]) / sim["discharge_m3s"] < 0.15
        item["discharge_comparable"] = comparable
        if sg["drift_fraction"] >= 0.8:
            item["suggested_manning_n"] = round(n_now * (v_model / sg["speed_ms"]) ** (1 / 0.6), 4)
        res["speed_segments"].append(item)

    calib = [s for s in res["speed_segments"] if "suggested_manning_n" in s and s["discharge_comparable"]]
    res["calibration"] = ({"suggested_manning_n": round(float(np.median([s["suggested_manning_n"] for s in calib])), 4),
                           "from_segments": len(calib), "current_manning_n": n_now}
                          if calib else {"note": "needs drift segments from a video at a comparable discharge"})
    ww = res["whitewater"]
    res["summary"] = {
        "whitewater_patches_matched": f"{sum(w['match'] for w in ww)}/{len(ww)}",
        "whitewater_area_matched_m2": round(sum(w["area_m2"] for w in ww if w["match"]), 1),
        "whitewater_area_total_m2": round(sum(w["area_m2"] for w in ww), 1),
        "video_features_matched": f"{sum(v['match'] for v in res['video_features'])}/{len(res['video_features'])}",
        "speed_segments": len(res["speed_segments"]),
    }
    (project.sim_dir / "validation.json").write_text(json.dumps(res, indent=1))
    log(f"  validation: {res['summary']}")
    return res
