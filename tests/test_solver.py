"""Verification of the shallow-water solver against analytical solutions."""
import math

import numpy as np
import pytest

from rivergen.solver import Boundary, SWESolver


def test_lake_at_rest_is_preserved_over_bumpy_bed_with_obstacle_and_dry_islands():
    ny, nx = 40, 60
    y, x = np.mgrid[0:ny, 0:nx]
    bed = 0.3 * np.sin(x / 5.0) * np.cos(y / 7.0) + 0.02 * x
    bed[15:20, 20:30] = 2.0  # emergent island (dry)
    solid = np.zeros_like(bed, bool)
    solid[25:28, 40:43] = True
    s = SWESolver(bed, np.full_like(bed, 0.03), solid, dx=1.0)
    s.set_initial(np.maximum(1.0 - bed, 0.0))
    for _ in range(300):
        s.step()
    h, u, v = s.state()
    assert np.abs(u).max() < 1e-10 and np.abs(v).max() < 1e-10
    eta = (h + bed)[h > 0.01]
    assert np.abs(eta - 1.0).max() < 1e-10


def _stoker(x, t, hl, hr, x0):
    """Exact 1-D dam break on a wet bed (Stoker): returns h(x)."""
    g = 9.81
    cl, cr = math.sqrt(g * hl), math.sqrt(g * hr)
    # solve for middle state speed cm
    from scipy.optimize import brentq

    def f(cm):
        hm = cm * cm / g
        um = 2 * (cl - cm)
        s = um * hm / (hm - hr)  # shock speed from mass jump
        return hm * (um - s) + hr * s  # momentum consistency via Rankine–Hugoniot residual

    def rh(cm):
        hm = cm * cm / g
        um = 2 * (cl - cm)
        # shock speed from mass and momentum conservation
        s = um * hm / (hm - hr)
        return (hm * um * um + 0.5 * g * hm * hm) - (0.5 * g * hr * hr) - s * hm * um

    cm = brentq(rh, cr + 1e-9, cl - 1e-9)
    hm = cm * cm / g
    um = 2 * (cl - cm)
    s = um * hm / (hm - hr)
    xi = (x - x0) / t
    h = np.where(xi < -cl, hl, 0.0)
    fan = (xi >= -cl) & (xi < um - cm)
    h = np.where(fan, (2 * cl - xi) ** 2 / (9 * g), h)
    h = np.where((xi >= um - cm) & (xi < s), hm, h)
    h = np.where(xi >= s, hr, h)
    return h


def test_dam_break_matches_stoker_solution():
    nx, ny, dx = 400, 4, 0.5
    bed = np.zeros((ny, nx))
    s = SWESolver(bed, np.zeros_like(bed), np.zeros_like(bed, bool), dx=dx)
    x = (np.arange(nx) + 0.5) * dx
    x0 = nx * dx / 2
    h0 = np.where(x < x0, 2.0, 0.5)
    s.set_initial(np.tile(h0, (ny, 1)))
    while s.t < 8.0:
        s.step(dt_max=8.0 - s.t)
    h, u, v = s.state()
    exact = _stoker(x, s.t, 2.0, 0.5, x0)
    err = np.abs(h[ny // 2] - exact).mean()
    assert err < 0.02, err
    assert np.abs(v).max() < 1e-12  # no spurious transverse flow


def test_uniform_channel_flow_reaches_manning_normal_depth():
    # 10 m wide rectangular channel, slope 2 permille, n = 0.03, Q = 20 m3/s; inflow south, outflow north.
    dx, width, length, S, n, Q = 1.0, 10, 300, 0.002, 0.03, 20.0
    nx, ny = width + 4, length
    rows = np.arange(ny)[:, None]  # row 0 = north (downstream)
    bed = np.tile(S * rows * dx, (1, nx)).astype(float)  # rises upstream (southwards)
    solid = np.zeros((ny, nx), bool)
    solid[:, :2] = True
    solid[:, -2:] = True
    s = SWESolver(bed, np.full_like(bed, n), solid, dx=dx,
                  boundaries=[Boundary("south", "inflow", Q), Boundary("north", "outflow", slope=S)])
    s.set_initial(np.where(solid, 0.0, 1.0))
    while s.t < 900:
        s.step()
    h, u, v = s.state()
    hm = h[ny // 2, 2:-2].mean()
    # Manning normal depth for a rectangular section (with side-wall friction neglected: wide-channel
    # friction formulation used by the depth-averaged equations)
    hn = (Q * n / (width * math.sqrt(S))) ** 0.6
    assert abs(hm - hn) / hn < 0.03, (hm, hn)
    q_mid = s.discharge_rows([ny // 4, ny // 2, 3 * ny // 4])
    assert all(abs(q - Q) / Q < 0.02 for q in q_mid), q_mid
