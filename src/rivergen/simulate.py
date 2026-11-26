"""Stage C1 – offline hydraulic simulation on the reconstructed riverbed.

Runs the 2-D shallow-water solver to a (statistically) steady state for the configured discharge,
then time-averages the flow. Unsteady features (vortex shedding behind piers, eddy lines) are
captured as the standard deviation of the speed, which is a useful 'turbulence' indicator for a game.

Output: work/<name>/sim/ fields.npz, *.tif, sim.json
"""
from __future__ import annotations

import json
import time

import numpy as np

from .config import Project
from .rasterio_utils import read_tif, write_tif
from .solver import Boundary, SWESolver


def _inflow_direction(project: Project, grid, side: str):
    """Unit vector (east, north) of the river centreline where it crosses the inflow edge."""
    from .riverbed import load_centerline

    line = load_centerline(project, grid)
    edge = {"south": ((grid.xmin, grid.ymin), (grid.xmax, grid.ymin)), "north": ((grid.xmin, grid.ymax), (grid.xmax, grid.ymax)),
            "west": ((grid.xmin, grid.ymin), (grid.xmin, grid.ymax)), "east": ((grid.xmax, grid.ymin), (grid.xmax, grid.ymax))}[side]
    from shapely.geometry import LineString

    x = line.intersection(LineString(edge))
    if x.is_empty:
        return None
    s0 = line.project(x if x.geom_type == "Point" else x.centroid)
    a, b = line.interpolate(max(s0 - 5, 0)), line.interpolate(min(s0 + 40, line.length))
    v = np.array([b.x - a.x, b.y - a.y])
    return tuple(v / np.linalg.norm(v))


def simulate(project: Project, quick: bool = False, log=print) -> dict:
    grid = project.model_grid
    cfg = project.cfg["simulation"]
    m = project.model_dir
    bed = read_tif(m / "bed.tif").astype(np.float64)
    manning = read_tif(m / "manning.tif").astype(np.float64)
    solid = read_tif(m / "solid.tif").astype(bool)
    classes = read_tif(m / "classes.tif")
    wse0 = read_tif(m / "wse_survey.tif").astype(np.float64)
    model = json.loads((m / "model.json").read_text())

    prof = model["survey_profile"]
    st, ws = np.array(prof["station"]), np.array(prof["wse"])
    reach_slope = float(max((ws[0] - ws[-1]) / (st[-1] - st[0]), 1e-4))

    # the edits file may override the scenario discharge (set from the viewer)
    Q = float((project.load_edits().get("simulation") or {}).get("discharge") or cfg["discharge"])
    inflow_dir = _inflow_direction(project, grid, cfg.get("inflow", "south"))
    bnds = [Boundary(cfg.get("inflow", "south"), "inflow", Q, direction=inflow_dir),
            Boundary(cfg.get("outflow", "north"), "outflow", slope=reach_slope)]
    eps = float(cfg.get("dry_depth", 0.01))
    solver = SWESolver(bed, manning, solid, grid.res, bnds, cfl=float(cfg.get("cfl", 0.45)), eps=eps)
    wet0 = (classes == 1) | (classes == 3)
    solver.set_initial(np.where(wet0, np.maximum(wse0 - bed, 0.0), 0.0))

    spin = 60.0 if quick else float(cfg.get("spinup_time", 600.0))
    avg = 20.0 if quick else float(cfg.get("average_time", 240.0))
    ramp = min(120.0, 0.5 * spin)
    rows = [int(grid.ny * f) for f in (0.1, 0.5, 0.9)]
    log(f"  grid {grid.ny}x{grid.nx} @ {grid.res} m, Q={Q} m3/s, outflow slope {reach_slope * 1000:.2f} ‰, "
        f"spin-up {spin:.0f} s + averaging {avg:.0f} s")

    acc = {k: np.zeros(grid.shape) for k in ("h", "hu", "hv", "s", "s2", "wet")}
    acc_t = 0.0
    history = []
    t_wall = time.time()
    next_log = 0.0
    steps = 0
    while solver.t < spin + avg:
        solver.q_scale = min(1.0, solver.t / ramp) if ramp > 0 else 1.0
        dt = solver.step(dt_max=1.0)
        steps += 1
        if solver.t > spin:
            h, u, v = solver.state()
            wet = h > eps
            sp = np.hypot(u, v)
            acc["h"] += dt * h
            acc["hu"] += dt * h * u
            acc["hv"] += dt * h * v
            acc["s"] += dt * sp
            acc["s2"] += dt * sp * sp
            acc["wet"] += dt * wet
            acc_t += dt
        if solver.t >= next_log:
            qs = solver.discharge_rows(rows)
            h = solver.h
            history.append({"t": round(solver.t, 1), "q_rows": [round(q, 2) for q in qs],
                            "volume": round(float(h.sum() * grid.res ** 2), 1)})
            log(f"  t={solver.t:7.1f}s dt={dt:.3f}s  Q(10/50/90%)={qs[0]:7.1f} {qs[1]:7.1f} {qs[2]:7.1f} m3/s  "
                f"wall {time.time() - t_wall:5.0f}s")
            next_log += 30.0
        if not np.isfinite(dt) or dt < 1e-5:
            raise RuntimeError(f"solver became unstable at t={solver.t}")

    wetf = acc["wet"] / acc_t
    depth = acc["h"] / acc_t
    wet = (wetf > 0.5) & (depth > eps)
    u = np.where(wet, acc["hu"] / np.maximum(acc["h"], 1e-9), 0.0)
    v = np.where(wet, acc["hv"] / np.maximum(acc["h"], 1e-9), 0.0)
    speed = np.hypot(u, v)
    mean_s = acc["s"] / acc_t
    sstd = np.where(wet, np.sqrt(np.maximum(acc["s2"] / acc_t - mean_s ** 2, 0.0)), 0.0)
    depth = np.where(wet, depth, 0.0)
    wse = np.where(wet, bed + depth, np.nan)
    froude = np.where(wet, speed / np.sqrt(9.81 * np.maximum(depth, eps)), 0.0)

    out = project.sim_dir
    out.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(out / "fields.npz", depth=depth, u=u, v=v, speed=speed, speed_std=sstd,
                        wse=wse, froude=froude, wet=wet, bed=bed)
    for k, a in (("depth", depth), ("u", u), ("v", v), ("speed", speed), ("speed_std", sstd), ("wse", wse)):
        write_tif(out / f"{k}.tif", a.astype(np.float32), grid, project.crs, nodata=np.nan if k == "wse" else None)

    q_final = solver.discharge_rows(rows)
    meta = {
        "discharge_m3s": Q,
        "inflow_direction_en": [round(v, 3) for v in inflow_dir] if inflow_dir else None,
        "model_grid": grid.to_dict(),
        "outflow_slope": reach_slope,
        "default_manning_n": float(cfg.get("manning_n", 0.032)),
        "simulated_time_s": round(solver.t, 1),
        "spinup_time_s": spin,
        "averaging_time_s": round(acc_t, 1),
        "steps": steps,
        "wall_time_s": round(time.time() - t_wall, 1),
        "discharge_check_rows": rows,
        "discharge_check_m3s": [round(q, 2) for q in q_final],
        "mass_balance_error": round(max(abs(q - Q) / Q for q in q_final), 4),
        "max_speed_ms": round(float(speed.max()), 2),
        "max_depth_m": round(float(depth.max()), 2),
        "max_froude": round(float(froude.max()), 2),
        "wet_area_m2": round(float(wet.sum() * grid.res ** 2), 0),
        "quick": quick,
        "solver": "2-D SWE, finite volume, MUSCL-minmod + SSP-RK2, hydrostatic reconstruction, "
                  "HLL (+upwind tangential momentum), semi-implicit Manning friction",
        "history": history,
    }
    (out / "sim.json").write_text(json.dumps(meta, indent=1))
    log(f"  steady-state check: Q at 10/50/90% = {meta['discharge_check_m3s']} (target {Q}); "
        f"max speed {meta['max_speed_ms']} m/s, max depth {meta['max_depth_m']} m, max Fr {meta['max_froude']}")
    return meta
