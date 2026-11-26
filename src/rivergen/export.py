"""Stage C2 – export the static river asset (format: docs/ASSET_FORMAT.md, version 1).

assets/<name>/
  manifest.json                 everything needed to interpret the other files
  physics/*.f32|*.u8            raw little-endian grids, row-major, row 0 = north
  textures/*.jpg|*.png          rendering helpers (orthophoto, hillshade, packed flow texture)
  geometry/obstacles.json       engine-friendly obstacle/collision description (local metres)
  geometry/*.geojson            the same + river features in LV95 for GIS tools
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone

import numpy as np
from PIL import Image

from .config import Project
from .rasterio_utils import read_tif

FORMAT = "rivergen-river-asset"
FORMAT_VERSION = 1

CLASS_NAMES = {0: "land", 1: "water_survey", 2: "gravel_bar", 3: "obstacle", 4: "solid_obstacle"}


def _hillshade(z, res, az=315.0, alt=45.0):
    gy, gx = np.gradient(z, res)
    slope = np.arctan(np.hypot(gx, gy))
    aspect = np.arctan2(-gx, gy)
    a, b = np.radians(az), np.radians(alt)
    hs = np.sin(b) * np.cos(slope) + np.cos(b) * np.sin(slope) * np.cos(a - aspect)
    return np.clip(hs, 0, 1)


def _local(coords, x0, y0):
    if isinstance(coords[0], (int, float)):
        return [round(coords[0] - x0, 3), round(coords[1] - y0, 3)]
    return [_local(c, x0, y0) for c in coords]


def export(project: Project, log=print) -> dict:
    grid = project.grid
    out = project.asset_dir
    if out.exists():
        shutil.rmtree(out)
    for d in ("physics", "textures", "geometry"):
        (out / d).mkdir(parents=True)
    m, s = project.model_dir, project.sim_dir
    win = project.aoi_window()  # the model domain includes a boundary buffer -> crop to the AOI
    f = {k: v[win] for k, v in np.load(s / "fields.npz").items()}
    sim = json.loads((s / "sim.json").read_text())
    model = json.loads((m / "model.json").read_text())
    prov = {ch: json.loads((project.source_dir / ch / "provenance.json").read_text())
            for ch in ("topo", "imagery") if (project.source_dir / ch / "provenance.json").exists()}
    videos = project.load_videos()["videos"]
    prov["video"] = [{"id": v["id"], "file": v["file"], "registered": bool((v.get("registration") or {}).get("landmarks") or v.get("telemetry")),
                      "observations": len(v.get("observations", []))} for v in videos]
    classes = read_tif(m / "classes.tif").astype(np.uint8)[win]
    wet = f["wet"]
    # cells wet in the simulation but not in the survey: mark as water too for the game
    flags = np.zeros(grid.shape, np.uint8)
    flags |= wet.astype(np.uint8)                       # bit 0: wet in simulation
    flags |= (classes == 4).astype(np.uint8) << 1       # bit 1: solid obstacle (collision)

    layers = {
        "bed":        (f["bed"], "f32", "m", "Riverbed / terrain elevation (LN02). Inside the wetted channel this is ESTIMATED."),
        "depth":      (f["depth"], "f32", "m", "Time-averaged water depth (0 = dry)."),
        "wse":        (np.where(wet, f["wse"], np.nan), "f32", "m", "Water surface elevation (LN02); NaN where dry."),
        "velocity_u": (f["u"], "f32", "m/s", "Time-averaged depth-averaged velocity, east component."),
        "velocity_v": (f["v"], "f32", "m/s", "Time-averaged depth-averaged velocity, north component."),
        "speed":      (f["speed"], "f32", "m/s", "Magnitude of the mean velocity."),
        "speed_std":  (f["speed_std"], "f32", "m/s", "Std. dev. of speed during averaging: unsteadiness (wakes, eddy lines)."),
        "froude":     (f["froude"], "f32", "-", "Froude number (>1 supercritical)."),
        "manning_n":  (read_tif(m / "manning.tif")[win], "f32", "s/m^(1/3)", "Manning roughness used by the solver."),
        "classes":    (classes, "u8", "enum", "Cell class: " + ", ".join(f"{k}={v}" for k, v in CLASS_NAMES.items())),
        "flags":      (flags, "u8", "bits", "bit0 = wet in simulation, bit1 = solid obstacle."),
    }
    layer_meta = {}
    for name, (a, dt, unit, desc) in layers.items():
        arr = np.ascontiguousarray(a, dtype="<f4" if dt == "f32" else np.uint8)
        fn = f"physics/{name}.{dt}"
        arr.tofile(out / fn)
        valid = arr[np.isfinite(arr)] if dt == "f32" else arr
        layer_meta[name] = {"file": fn, "dtype": "float32" if dt == "f32" else "uint8", "unit": unit,
                            "description": desc, "min": round(float(valid.min()), 4), "max": round(float(valid.max()), 4)}

    # Textures ---------------------------------------------------------------------------------
    k = int(round(grid.res / project.ortho_grid.res))
    rgb = np.transpose(read_tif(project.source_dir / "imagery" / "ortho.tif"), (1, 2, 0))
    rgb = rgb[win[0].start * k: win[0].stop * k, win[1].start * k: win[1].stop * k]
    Image.fromarray(rgb).save(out / "textures/ortho.jpg", quality=85)
    hs = _hillshade(f["bed"], grid.res)
    Image.fromarray((hs * 255).astype(np.uint8)).save(out / "textures/bed_hillshade.png")
    vmax = float(max(1.0, np.ceil(np.abs(np.stack([f["u"], f["v"]])).max())))
    smax = float(max(0.5, np.ceil(f["speed_std"].max() * 2) / 2))
    flow = np.zeros(grid.shape + (4,), np.uint8)
    flow[..., 0] = np.clip((f["u"] / vmax * 0.5 + 0.5) * 255, 0, 255).round()
    flow[..., 1] = np.clip((f["v"] / vmax * 0.5 + 0.5) * 255, 0, 255).round()
    flow[..., 2] = np.clip(f["speed_std"] / smax * 255, 0, 255).round()
    flow[..., 3] = np.where(wet, 255, 0)
    Image.fromarray(flow, "RGBA").save(out / "textures/flow.png")
    dmax = float(max(1.0, np.ceil(f["depth"].max())))
    Image.fromarray(np.clip(f["depth"] / dmax * 255, 0, 255).astype(np.uint8)).save(out / "textures/depth.png")

    # Geometry ---------------------------------------------------------------------------------
    x0, y0 = grid.xmin, grid.ymin
    obs_gj = json.loads((m / "obstacles.geojson").read_text())
    obs_local = []
    for feat in obs_gj["features"]:
        p = feat["properties"]
        shp = dict(p["shape"])
        if "center" in shp:
            shp["center"] = _local(shp["center"], x0, y0)
        if "coords" in shp:
            shp["coords"] = _local(shp["coords"], x0, y0)
        obs_local.append({
            "id": p["id"], "kind": p.get("kind"), "solid": bool(p.get("solid", False)),
            "shape": shp,
            "outline": _local(feat["geometry"]["coordinates"][0], x0, y0),
            "base_elevation": p.get("base_elevation"), "top_elevation": p.get("top_elevation"),
            "height": p.get("height"), "roughness_n": p.get("roughness_n"),
            "bounding_circle": {"center": _local(p.get("centroid", [x0, y0]), x0, y0),
                                "radius": p.get("bounding_radius")},
            "source": p.get("source"), "confidence": p.get("confidence"),
        })
    (out / "geometry/obstacles.json").write_text(json.dumps({"coordinates": "local", "obstacles": obs_local}, indent=1))
    shutil.copy(m / "obstacles.geojson", out / "geometry/obstacles.lv95.geojson")
    shutil.copy(m / "features.geojson", out / "geometry/features.lv95.geojson")

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    manifest = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "name": project.name,
        "title": project.cfg.get("title", project.name),
        "created": now,
        "crs": {"horizontal": project.crs, "vertical": project.cfg.get("vertical_datum", "as delivered by the topo channel"),
                "local_frame": "x = E - origin[0] (east), y = N - origin[1] (north), z = height (LN02)",
                "origin": [x0, y0]},
        "grid": {"nx": grid.nx, "ny": grid.ny, "cell_size": grid.res,
                 "bounds_lv95": [grid.xmin, grid.ymin, grid.xmax, grid.ymax],
                 "layout": "row-major, row 0 = NORTH edge, column 0 = WEST edge, little-endian",
                 "cell_center": "x = (col + 0.5) * cell_size, y = (ny - row - 0.5) * cell_size  (local frame)",
                 "nodata_float": "NaN"},
        "layers": layer_meta,
        "textures": {
            "ortho": {"file": "textures/ortho.jpg", "cell_size": project.ortho_grid.res,
                      "bounds_lv95": [grid.xmin, grid.ymin, grid.xmax, grid.ymax],
                      "description": "SWISSIMAGE orthophoto, north up"},
            "bed_hillshade": {"file": "textures/bed_hillshade.png", "description": "8-bit hillshade of bed, grid resolution"},
            "depth": {"file": "textures/depth.png", "encoding": f"depth = value/255 * {dmax}"},
            "flow": {"file": "textures/flow.png",
                     "encoding": {"R": f"u = (R/255*2-1) * {vmax}", "G": f"v = (G/255*2-1) * {vmax}",
                                  "B": f"speed_std = B/255 * {smax}", "A": "255 = wet, 0 = dry"},
                     "velocity_scale": vmax, "speed_std_scale": smax},
        },
        "geometry": {
            "obstacles": "geometry/obstacles.json",
            "obstacles_lv95": "geometry/obstacles.lv95.geojson",
            "features_lv95": "geometry/features.lv95.geojson",
        },
        "simulation": {**{k: v for k, v in sim.items() if k != "history"},
                       "boundary_buffer_m": project.cfg["simulation"].get("boundary_buffer", 0.0),
                       "note": "simulated on the AOI plus a boundary buffer; the asset is cropped to the AOI"},
        "validation": json.loads((s / "validation.json").read_text()) if (s / "validation.json").exists() else None,
        "reconstruction": {
            "survey_water_surface": "swissALTI3D surface over water (lidar), smoothed",
            "bathymetry": model["bathymetry_params"],
            "estimated_max_depth_range_m": [min(v for v in model["bins"]["max_depth"] if v is not None),
                                            max(v for v in model["bins"]["max_depth"] if v is not None)],
            "areas_m2": model["areas_m2"],
            "edits_file": str(project.edits_path.name),
            "input_channels": ["topo", "imagery", "video"],
            "fused_obstacles": model.get("auto_obstacles", []),
            "landmarks": model.get("landmarks", {}),
        },
        "assumptions": [
            "Bed elevation inside the wetted channel is NOT measured: it is the lidar water surface minus a "
            "Manning normal-depth estimate for an assumed survey discharge.",
            f"Simulated discharge {sim['discharge_m3s']} m3/s is a scenario value, not a measurement.",
            "Terrain under bridge decks is interpolated; bridge piers not visible in the source data are absent "
            "unless added in the edits file.",
            "Depth-averaged 2-D model: no vertical flow structure, no turbulence model; wakes and eddies are "
            "resolved only down to the grid size.",
        ],
        "sources": prov,
        "attribution": "Source: Federal Office of Topography swisstopo (swissALTI3D, swissSURFACE3D, SWISSIMAGE, "
                       "swissTLM3D); ASTRA national road axes. Free geodata, attribution required.",
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    size = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    log(f"  asset written to {out} ({size / 1e6:.1f} MB, {len(layers)} physics layers)")
    return manifest
