"""2-D shallow-water solver (finite volume, structured grid).

Equations (conservative form, x = east / column index, y = row index pointing SOUTH internally):

    h_t + (hu)_x + (hv)_y = 0
    (hu)_t + (hu^2 + g h^2/2)_x + (huv)_y = -g h z_x - g n^2 u |U| / h^(1/3)
    (hv)_t + (huv)_x + (hv^2 + g h^2/2)_y = -g h z_y - g n^2 v |U| / h^(1/3)

Numerics
  * second-order MUSCL reconstruction (minmod) of h, eta=h+z, u, v; first order next to dry/solid cells
  * hydrostatic reconstruction (Audusse et al. 2004): well-balanced (lake at rest is exact) and
    positivity preserving -> robust wetting & drying over steps and ramps
  * HLL flux for mass/normal momentum, upwind (contact) transport of tangential momentum, which keeps
    shear layers (wakes, eddy lines) much sharper than plain HLL
  * SSP-RK2 time stepping, CFL-limited dt
  * semi-implicit Manning friction (unconditionally stable)
  * solid cells (emergent piers, domain walls) are reflective walls
  * boundaries per side: wall | inflow (discharge, distributed by conveyance h^5/3) | outflow
    (zero-gradient depth on a bed extrapolated with the reach slope = normal-flow condition)

The solver is a generic library component: it knows nothing about rivers, games or file formats.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numba as nb
import numpy as np

G = 9.81
NG = 2  # ghost layers

# More than ~8 threads does not pay off for these memory-bound kernels (measured) and makes the
# per-kernel launch latency dominate on small grids.
nb.set_num_threads(min(8, nb.config.NUMBA_NUM_THREADS))


@nb.njit(inline="always")
def _minmod(a, b):
    if a * b <= 0.0:
        return 0.0
    return a if abs(a) < abs(b) else b


@nb.njit(inline="always")
def _rows_range(lo, hi, j, d0, d1, nmax):
    """Union of the active column ranges of rows j+d0..j+d1, widened by one cell, clipped."""
    a = nmax
    b = -1
    for jj in range(j + d0, j + d1 + 1):
        if 0 <= jj < lo.shape[0] and hi[jj] >= 0:
            a = min(a, lo[jj])
            b = max(b, hi[jj])
    return max(a - 1, 1), min(b + 1, nmax - 2)


@nb.njit(parallel=True, cache=True)
def _reconstruct(h, hu, hv, z, solid, eps, lo, hi, axis, out):
    """Face values for every cell along `axis` (1 = x/columns, 0 = y/rows).

    out[k, j, i] with k = 0..7: (h-, h+, eta-, eta+, u-, u+, v-, v+) where '-' is the cell's face
    towards decreasing index and '+' the face towards increasing index."""
    ny, nx = h.shape
    for j in nb.prange(1, ny - 1):
        a, b = _rows_range(lo, hi, j, -1, 1, nx)
        for i in range(a, b + 1):
            hc = h[j, i]
            uc = hu[j, i] / hc if hc > eps else 0.0
            vc = hv[j, i] / hc if hc > eps else 0.0
            ec = hc + z[j, i]
            if axis == 1:
                jm, im, jp, ip = j, i - 1, j, i + 1
            else:
                jm, im, jp, ip = j - 1, i, j + 1, i
            first = (hc <= eps or solid[j, i] or solid[jm, im] or solid[jp, ip]
                     or h[jm, im] <= eps or h[jp, ip] <= eps)
            if first:
                sh = 0.0
                se = 0.0
                su = 0.0
                sv = 0.0
            else:
                hm, hp = h[jm, im], h[jp, ip]
                sh = _minmod(hc - hm, hp - hc)
                se = _minmod(ec - (hm + z[jm, im]), (hp + z[jp, ip]) - ec)
                su = _minmod(uc - hu[jm, im] / hm, hu[jp, ip] / hp - uc)
                sv = _minmod(vc - hv[jm, im] / hm, hv[jp, ip] / hp - vc)
            out[0, j, i] = hc - 0.5 * sh
            out[1, j, i] = hc + 0.5 * sh
            out[2, j, i] = ec - 0.5 * se
            out[3, j, i] = ec + 0.5 * se
            out[4, j, i] = uc - 0.5 * su
            out[5, j, i] = uc + 0.5 * su
            out[6, j, i] = vc - 0.5 * sv
            out[7, j, i] = vc + 0.5 * sv


@nb.njit(inline="always")
def _hll(hl, ul, vl, hr, ur, vr):
    """Flux normal to a face. u = normal velocity, v = tangential velocity."""
    if hl <= 0.0 and hr <= 0.0:
        return 0.0, 0.0, 0.0
    cl = math.sqrt(G * hl)
    cr = math.sqrt(G * hr)
    if hl <= 0.0:
        sl = ur - 2.0 * cr
        sr = ur + cr
    elif hr <= 0.0:
        sl = ul - cl
        sr = ul + 2.0 * cl
    else:
        sl = min(ul - cl, ur - cr)
        sr = max(ul + cl, ur + cr)
    f1l = hl * ul
    f2l = hl * ul * ul + 0.5 * G * hl * hl
    f1r = hr * ur
    f2r = hr * ur * ur + 0.5 * G * hr * hr
    if sl >= 0.0:
        f1, f2 = f1l, f2l
    elif sr <= 0.0:
        f1, f2 = f1r, f2r
    else:
        inv = 1.0 / (sr - sl)
        f1 = (sr * f1l - sl * f1r + sl * sr * (hr - hl)) * inv
        f2 = (sr * f2l - sl * f2r + sl * sr * (hr * ur - hl * ul)) * inv
    f3 = f1 * (vl if f1 > 0.0 else vr)
    return f1, f2, f3


@nb.njit(parallel=True, cache=True)
def _face_fluxes(rec, z, solid, lo, hi, axis, FL, FR):
    """Fluxes through the face between cell c and its +neighbour along `axis`.

    FL[:, j, i] is the flux leaving cell c=(j,i) through its + face (includes its hydrostatic
    correction), FR[:, j, i] is the flux entering the + neighbour through that face."""
    ny, nx = z.shape
    for j in nb.prange(1, ny - 2):
        if axis == 1:
            a, b = _rows_range(lo, hi, j, 0, 0, nx)
        else:
            a, b = _rows_range(lo, hi, j, 0, 1, nx)
        for i in range(max(a, 0), b + 1):
            if axis == 1:
                jn, inn = j, i + 1
            else:
                jn, inn = j + 1, i
            sl = solid[j, i]
            sr = solid[jn, inn]
            if sl and sr:
                for k in range(3):
                    FL[k, j, i] = 0.0
                    FR[k, j, i] = 0.0
                continue
            # left state = + face of cell (j,i); right state = - face of neighbour
            hl, el, ul, vl = rec[1, j, i], rec[3, j, i], rec[5, j, i], rec[7, j, i]
            hr, er, ur, vr = rec[0, jn, inn], rec[2, jn, inn], rec[4, jn, inn], rec[6, jn, inn]
            if axis == 0:  # normal velocity is v
                ul, vl = vl, ul
                ur, vr = vr, ur
            if sr:  # reflective wall on the right
                hr, er, ur, vr = hl, el, -ul, vl
            elif sl:
                hl, el, ul, vl = hr, er, -ur, vr
            zl = el - hl
            zr = er - hr
            zs = max(zl, zr)
            hls = max(0.0, el - zs)
            hrs = max(0.0, er - zs)
            f1, f2, f3 = _hll(hls, ul, vl, hrs, ur, vr)
            if axis == 0:
                fn, ft = f2, f3
                FL[0, j, i] = f1
                FR[0, j, i] = f1
                FL[2, j, i] = fn + 0.5 * G * (hl * hl - hls * hls)
                FR[2, j, i] = fn + 0.5 * G * (hr * hr - hrs * hrs)
                FL[1, j, i] = ft
                FR[1, j, i] = ft
            else:
                FL[0, j, i] = f1
                FR[0, j, i] = f1
                FL[1, j, i] = f2 + 0.5 * G * (hl * hl - hls * hls)
                FR[1, j, i] = f2 + 0.5 * G * (hr * hr - hrs * hrs)
                FL[2, j, i] = f3
                FR[2, j, i] = f3


@nb.njit(parallel=True, cache=True)
def _update(h0, hu0, hv0, h, hu, hv, recx, recy, FxL, FxR, FyL, FyR, z, n2, solid, dt, dx, a0, eps,
            lo, hi, hn, hun, hvn):
    """One forward-Euler stage combined with SSP-RK2 averaging:
       U_new = a0*U0 + (1-a0)*(U + dt*L(U)), followed by semi-implicit friction."""
    ny, nx = h.shape
    k = dt / dx
    for j in nb.prange(NG, ny - NG):
        for i in range(NG, nx - NG):
            if solid[j, i]:
                hn[j, i] = 0.0
                hun[j, i] = 0.0
                hvn[j, i] = 0.0
                continue
            if i < lo[j] or i > hi[j]:
                hn[j, i] = a0 * h0[j, i] + (1 - a0) * h[j, i]
                hun[j, i] = 0.0
                hvn[j, i] = 0.0
                continue
            # x faces: + face is F*[.., j, i], - face is F*[.., j, i-1]
            d0 = -k * ((FxL[0, j, i] - FxR[0, j, i - 1]) + (FyL[0, j, i] - FyR[0, j - 1, i]))
            d1 = -k * ((FxL[1, j, i] - FxR[1, j, i - 1]) + (FyL[1, j, i] - FyR[1, j - 1, i]))
            d2 = -k * ((FxL[2, j, i] - FxR[2, j, i - 1]) + (FyL[2, j, i] - FyR[2, j - 1, i]))
            # second-order bed slope source (centred, Audusse)
            hxm, hxp = recx[0, j, i], recx[1, j, i]
            zxm = recx[2, j, i] - hxm
            zxp = recx[3, j, i] - hxp
            d1 -= dt * G * 0.5 * (hxm + hxp) * (zxp - zxm) / dx
            hym, hyp = recy[0, j, i], recy[1, j, i]
            zym = recy[2, j, i] - hym
            zyp = recy[3, j, i] - hyp
            d2 -= dt * G * 0.5 * (hym + hyp) * (zyp - zym) / dx
            h1 = h[j, i] + d0
            m1 = hu[j, i] + d1
            m2 = hv[j, i] + d2
            h1 = a0 * h0[j, i] + (1 - a0) * h1
            m1 = a0 * hu0[j, i] + (1 - a0) * m1
            m2 = a0 * hv0[j, i] + (1 - a0) * m2
            if h1 <= eps:
                hn[j, i] = max(h1, 0.0)
                hun[j, i] = 0.0
                hvn[j, i] = 0.0
                continue
            u = m1 / h1
            v = m2 / h1
            sp = math.sqrt(u * u + v * v)
            fr = 1.0 + dt * (1 - a0) * G * n2[j, i] * sp / (h1 ** (4.0 / 3.0))
            hn[j, i] = h1
            hun[j, i] = m1 / fr
            hvn[j, i] = m2 / fr


@nb.njit(cache=True)
def _row_max_speed(h, hu, hv, eps, j, a, b):
    best = 0.0
    for i in range(a, b):
        hc = h[j, i]
        if hc > eps:
            s = max(abs(hu[j, i] / hc), abs(hv[j, i] / hc)) + math.sqrt(G * hc)
            best = max(best, s)
    return best


@nb.njit(parallel=True, cache=True)
def _max_speed(h, hu, hv, eps, lo, hi):
    ny, nx = h.shape
    rows = np.zeros(ny)
    for j in nb.prange(ny):
        rows[j] = _row_max_speed(h, hu, hv, eps, j, max(lo[j] - 2, 0), min(hi[j] + 3, nx))
    return rows.max()


@nb.njit(cache=True)
def _active_range(h, eps, pad, lo, hi):
    """Per row: column range that contains water (+pad). Rows without water get lo > hi."""
    ny, nx = h.shape
    for j in range(ny):
        a = nx
        b = -1
        for i in range(nx):
            if h[j, i] > eps:
                if i < a:
                    a = i
                b = i
        if b >= 0:
            lo[j] = max(a - pad, 1)
            hi[j] = min(b + pad, nx - 2)
        else:
            lo[j] = nx
            hi[j] = -1
    # rows adjacent to wet rows must also be processed (water can spread vertically)
    lo2 = lo.copy()
    hi2 = hi.copy()
    for j in range(ny):
        for dj in (-1, 1):
            jj = j + dj
            if 0 <= jj < ny and hi2[jj] >= 0:
                lo[j] = min(lo[j], lo2[jj])
                hi[j] = max(hi[j], hi2[jj])


@dataclass
class Boundary:
    side: str            # north | south | west | east
    kind: str            # wall | inflow | outflow
    discharge: float = 0.0
    slope: float = 0.002  # bed slope used for the outflow (normal-flow) ghost bed
    # inflow direction as a geographic unit vector (east, north); None = perpendicular to the edge.
    # Rivers rarely cross the domain edge at right angles; imposing the true direction avoids a
    # spurious cross-flow near the inlet.
    direction: tuple[float, float] | None = None


@dataclass
class SWESolver:
    bed: np.ndarray            # (ny, nx), row 0 = north
    manning: np.ndarray
    solid: np.ndarray
    dx: float
    boundaries: list[Boundary] = field(default_factory=list)
    cfl: float = 0.45
    eps: float = 0.01

    def __post_init__(self):
        ny, nx = self.bed.shape
        P = NG
        self.ny, self.nx = ny, nx
        pad = lambda a, v: np.pad(a, P, mode="constant", constant_values=v)  # noqa: E731
        # extend bed into ghost cells by copying the edge (overwritten for outflow sides)
        self.z = np.pad(self.bed.astype(np.float64), P, mode="edge")
        self.n2 = np.pad(self.manning.astype(np.float64) ** 2, P, mode="edge")
        self.solid = pad(self.solid.astype(np.bool_), True)  # default: walls all around
        shp = self.z.shape
        self.h = np.zeros(shp)
        self.hu = np.zeros(shp)
        self.hv = np.zeros(shp)
        self.recx = np.zeros((8,) + shp)
        self.recy = np.zeros((8,) + shp)
        self.FxL = np.zeros((3,) + shp)
        self.FxR = np.zeros((3,) + shp)
        self.FyL = np.zeros((3,) + shp)
        self.FyR = np.zeros((3,) + shp)
        self.tmp = [np.zeros(shp) for _ in range(6)]
        self.lo = np.zeros(shp[0], np.int64)
        self.hi = np.zeros(shp[0], np.int64)
        self.t = 0.0
        self.q_scale = 1.0
        for b in self.boundaries:
            if b.kind in ("inflow", "outflow"):
                v = self._view(self.solid, b.side)
                v[:NG] = self._view(self.solid, b.side)[NG]  # open where the edge cell is open
                if b.kind == "outflow":
                    zv = self._view(self.z, b.side)
                    zv[1] = zv[2] - b.slope * self.dx
                    zv[0] = zv[2] - 2 * b.slope * self.dx

    # ---------------------------------------------------------------------------------------
    @staticmethod
    def _view(a, side):
        if side == "north":
            return a
        if side == "south":
            return a[::-1]
        if side == "west":
            return a.T
        if side == "east":
            return a.T[::-1]
        raise ValueError(side)

    @staticmethod
    def _normal(side):  # (normal momentum attribute, inward sign)
        return {"north": ("hv", 1.0), "south": ("hv", -1.0), "west": ("hu", 1.0), "east": ("hu", -1.0)}[side]

    def set_initial(self, h: np.ndarray, hu: np.ndarray | None = None, hv_north: np.ndarray | None = None):
        P = NG
        self.h[P:-P, P:-P] = np.where(self.solid[P:-P, P:-P], 0.0, np.maximum(h, 0.0))
        if hu is not None:
            self.hu[P:-P, P:-P] = hu
        if hv_north is not None:
            self.hv[P:-P, P:-P] = -hv_north

    def _fill_ghosts(self, h, hu, hv):
        for b in self.boundaries:
            H = self._view(h, b.side)
            U = self._view(hu, b.side)
            V = self._view(hv, b.side)
            name, sgn = self._normal(b.side)
            Nn, T = (V, U) if name == "hv" else (U, V)
            if b.kind == "outflow":
                for g in (0, 1):
                    H[g] = H[2]
                    T[g] = T[2]
                    Nn[g] = np.where(sgn * Nn[2] < 0, Nn[2], 0.0)  # no inflow through the outlet
            elif b.kind == "inflow":
                solid = self._view(self.solid, b.side)[2]
                hin = np.where(solid, 0.0, H[2])
                w = np.where(hin > self.eps, hin ** (5.0 / 3.0), 0.0)
                tot = w.sum()
                q = np.zeros_like(hin)
                if tot > 0:
                    q = b.discharge * self.q_scale * w / (tot * self.dx)
                tan_ratio = 0.0
                if b.direction is not None:
                    de, dn = b.direction
                    # components in solver axes: x = east, row axis = south
                    dx_, drow = de, -dn
                    dnorm, dtan = (drow, dx_) if name == "hv" else (dx_, drow)
                    if sgn * dnorm > 1e-6:
                        tan_ratio = float(np.clip(dtan / abs(dnorm), -1.7, 1.7))  # at most 60 deg off-normal
                for g in (0, 1):
                    H[g] = hin
                    T[g] = q * tan_ratio
                    Nn[g] = sgn * q

    def _stage(self, h, hu, hv, h0, hu0, hv0, a0, dt, out):
        self._fill_ghosts(h, hu, hv)
        _reconstruct(h, hu, hv, self.z, self.solid, self.eps, self.lo, self.hi, 1, self.recx)
        _reconstruct(h, hu, hv, self.z, self.solid, self.eps, self.lo, self.hi, 0, self.recy)
        _face_fluxes(self.recx, self.z, self.solid, self.lo, self.hi, 1, self.FxL, self.FxR)
        _face_fluxes(self.recy, self.z, self.solid, self.lo, self.hi, 0, self.FyL, self.FyR)
        _update(h0, hu0, hv0, h, hu, hv, self.recx, self.recy, self.FxL, self.FxR, self.FyL, self.FyR,
                self.z, self.n2, self.solid, dt, self.dx, a0, self.eps, self.lo, self.hi, *out)

    def step(self, dt_max: float = 1.0) -> float:
        _active_range(self.h, self.eps, 3, self.lo, self.hi)
        smax = _max_speed(self.h, self.hu, self.hv, self.eps, self.lo, self.hi)
        dt = min(dt_max, self.cfl * self.dx / max(smax, 1e-6))
        h1, hu1, hv1, h2, hu2, hv2 = self.tmp
        self._stage(self.h, self.hu, self.hv, self.h, self.hu, self.hv, 0.0, dt, (h1, hu1, hv1))
        self._stage(h1, hu1, hv1, self.h, self.hu, self.hv, 0.5, dt, (h2, hu2, hv2))
        # swap state
        self.h, self.tmp[3] = h2, self.h
        self.hu, self.tmp[4] = hu2, self.hu
        self.hv, self.tmp[5] = hv2, self.hv
        self.t += dt
        return dt

    # Views without ghost cells, geographic convention (row 0 = north, v = northward) ------------
    def state(self):
        P = NG
        h = self.h[P:-P, P:-P]
        wet = h > self.eps
        u = np.where(wet, self.hu[P:-P, P:-P] / np.maximum(h, self.eps), 0.0)
        v = np.where(wet, -self.hv[P:-P, P:-P] / np.maximum(h, self.eps), 0.0)
        return h.copy(), u, v

    def discharge_rows(self, rows):
        """Northward discharge [m3/s] through the given (unpadded) grid rows."""
        P = NG
        return [float(-self.hv[r + P, P:-P].sum() * self.dx) for r in rows]
