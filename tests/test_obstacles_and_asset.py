import json
import math
from pathlib import Path

import numpy as np
import pytest

from rivergen.config import ROOT, Grid
from rivergen import obstacles


def _grid():
    return Grid(0.0, 0.0, 40.0, 30.0, 0.5)


def test_circle_coverage_area_matches_geometry():
    g = _grid()
    o = {"id": "p", "shape": {"type": "circle", "center": [20, 15], "r": 3.0}}
    r0, c0, frac = obstacles.coverage(obstacles.geometry(o), g)
    assert abs(frac.sum() * g.res ** 2 - math.pi * 9) / (math.pi * 9) < 0.02


def test_ellipse_rotation_and_apply_modes():
    g = _grid()
    bed = np.zeros(g.shape)
    wse = np.full(g.shape, 2.0)
    n = np.full(g.shape, 0.03)
    solid = np.zeros(g.shape, bool)
    cls = np.ones(g.shape, np.uint8)
    obs = [
        {"id": "pier", "shape": {"type": "circle", "center": [10, 10], "r": 1.0},
         "elevation": {"mode": "height_above_bed", "value": 5}, "solid": True, "roughness_n": 0.015},
        {"id": "rock", "shape": {"type": "ellipse", "center": [30, 15], "rx": 3, "ry": 1, "angle_deg": 90},
         "elevation": {"mode": "below_water_surface", "value": 0.5, "profile": "dome"}, "roughness_n": 0.08},
    ]
    info = {d["id"]: d for d in obstacles.apply(obs, g, bed, wse, n, solid, cls, log=lambda *_: None)}
    assert solid.sum() * g.res ** 2 == pytest.approx(math.pi, rel=0.15)
    assert info["rock"]["top_elevation"] == pytest.approx(1.5)
    rock = bed[:, 40:]  # x >= 20 m: only the boulder
    assert rock.max() <= 1.5 + 1e-9 and rock.max() > 1.2      # dome peaks at the top elevation
    # rotated by 90 deg: long axis is north-south
    rows, cols = np.nonzero(rock > 0.01)
    assert np.ptp(rows) > np.ptp(cols)
    assert n.max() == pytest.approx(0.08)


ASSET = ROOT / "assets" / "bad-ragaz-rail-a13"


@pytest.mark.skipif(not (ASSET / "manifest.json").exists(), reason="asset not generated (run `rivergen all`)")
def test_asset_manifest_and_binary_layers_are_consistent():
    m = json.loads((ASSET / "manifest.json").read_text())
    assert m["format"] == "rivergen-river-asset" and m["format_version"] == 1
    nx, ny = m["grid"]["nx"], m["grid"]["ny"]
    for name, L in m["layers"].items():
        size = (ASSET / L["file"]).stat().st_size
        assert size == nx * ny * (4 if L["dtype"] == "float32" else 1), name
    depth = np.fromfile(ASSET / m["layers"]["depth"]["file"], "<f4").reshape(ny, nx)
    bed = np.fromfile(ASSET / m["layers"]["bed"]["file"], "<f4").reshape(ny, nx)
    wse = np.fromfile(ASSET / m["layers"]["wse"]["file"], "<f4").reshape(ny, nx)
    flags = np.fromfile(ASSET / m["layers"]["flags"]["file"], np.uint8).reshape(ny, nx)
    wet = (flags & 1).astype(bool)
    assert np.allclose(wse[wet], bed[wet] + depth[wet], atol=1e-3)
    assert np.all(depth[~wet] == 0)
    assert m["simulation"]["mass_balance_error"] < 0.05
    obs = json.loads((ASSET / m["geometry"]["obstacles"]).read_text())["obstacles"]
    assert all(len(o["outline"]) >= 4 for o in obs)
