"""Stage B – riverbed reconstruction.

Input : work/<name>/source/ (read-only) + edits/<name>.json (manual geometry)
Output: work/<name>/model/

Key facts that drive the method
-------------------------------
* swissALTI3D is a lidar terrain model. Over water lidar returns from the *water surface* (or none,
  then the surface is interpolated). So inside the wetted channel the DEM ~ water surface elevation
  (WSE) at survey time, not the bed. We call this the "survey water surface".
* The bed is therefore estimated: bed = survey WSE - depth, where depth comes from a simple hydraulic
  assumption (Manning normal depth for an assumed survey discharge, distributed across the channel
  with a parabolic shape). Every parameter of that estimate is editable in the edits file.
* Dry gravel bars and banks are real lidar ground and are kept as is.

Cell classes (classes.tif):  0 land/bank, 1 water (survey), 2 gravel bar, 3 obstacle (bed raised),
                             4 solid obstacle (wall)
"""
from __future__ import annotations

import json

import numpy as np
import shapely
from rasterio import features
from scipy import ndimage
from shapely.geometry import LineString, Polygon, box, shape
from shapely.ops import linemerge, unary_union

from . import obstacles as obstacles_mod
from .config import Grid, Project
from .rasterio_utils import read_tif, write_tif

CLASS_LAND, CLASS_WATER, CLASS_GRAVEL, CLASS_OBSTACLE, CLASS_SOLID = 0, 1, 2, 3, 4
SIDE_VEC = {"south": (0, -1), "north": (0, 1), "west": (-1, 0), "east": (1, 0)}


def load_centerline(project: Project, grid: Grid) -> LineString:
    fc = json.loads((project.source_dir / "topo" / "vectors" / "river_centerline.geojson").read_text())
    line = linemerge(unary_union([shape(f["geometry"]) for f in fc["features"]]))
    if line.geom_type != "LineString":
        line = max(line.geoms, key=lambda g: g.length)
    line = LineString([(x, y) for x, y, *_ in line.coords])
    # orient from inflow side to outflow side
    inflow = project.cfg["simulation"].get("inflow", "south")
    vx, vy = SIDE_VEC[inflow]
    p0, p1 = line.coords[0], line.coords[-1]
    if (p0[0] - p1[0]) * vx + (p0[1] - p1[1]) * vy < 0:
        line = LineString(line.coords[::-1])
    # keep the part around the AOI (+ margin)
    pad = 200
    clip = line.intersection(box(grid.xmin - pad, grid.ymin - pad, grid.xmax + pad, grid.ymax + pad))
    if clip.geom_type != "LineString":
        clip = linemerge(clip) if clip.geom_type == "MultiLineString" else clip
        if clip.geom_type != "LineString":
            clip = max(clip.geoms, key=lambda g: g.length)
    return clip


def station_offset(line: LineString, grid: Grid):
    """Along-channel station s [m] and signed lateral offset n [m] (positive = left bank) per cell."""
    X, Y = grid.cell_centers()
    pts = shapely.points(X.ravel(), Y.ravel())
    s = shapely.line_locate_point(line, pts)
    near = shapely.line_interpolate_point(line, s)
    ahead = shapely.line_interpolate_point(line, np.minimum(s + 1.0, line.length))
    behind = shapely.line_interpolate_point(line, np.maximum(s - 1.0, 0))
    tx = shapely.get_x(ahead) - shapely.get_x(behind)
    ty = shapely.get_y(ahead) - shapely.get_y(behind)
    dx = X.ravel() - shapely.get_x(near)
    dy = Y.ravel() - shapely.get_y(near)
    n = np.sign(tx * dy - ty * dx) * np.hypot(dx, dy)
    return s.reshape(grid.shape), n.reshape(grid.shape)


def _rasterize(polys: list, grid: Grid) -> np.ndarray:
    if not polys:
        return np.zeros(grid.shape, bool)
    geoms = [Polygon(p) for p in polys]
    return features.rasterize([(g, 1) for g in geoms], out_shape=grid.shape, transform=grid.transform(),
                              all_touched=False).astype(bool)


def survey_water_surface(dem, S, N, corridor, step=2.0):
    """Robust longitudinal water-surface profile from the DEM: low percentile per station bin,
    forced to be non-increasing downstream, lightly smoothed."""
    smax = float(S[corridor].max())
    smin = float(S[corridor].min())
    edges = np.arange(smin, smax + step, step)
    idx = np.digitize(S, edges) - 1
    prof = np.full(len(edges) - 1, np.nan)
    sel = corridor & (np.abs(N) < 40)
    for b in range(len(prof)):
        v = dem[sel & (idx == b)]
        if v.size > 5:
            prof[b] = np.percentile(v, 15)
    good = ~np.isnan(prof)
    centers = 0.5 * (edges[:-1] + edges[1:])
    prof = np.interp(centers, centers[good], prof[good])
    prof = ndimage.uniform_filter1d(prof, 5, mode="nearest")
    prof = np.minimum.accumulate(prof)  # water does not flow uphill (station increases downstream)
    return centers, prof


def ortho_fractions(project: Project, grid: Grid):
    """Per-cell fractions of orthophoto pixels that look like water / bright gravel / vegetation /
    whitewater.

    Thresholds were calibrated on SWISSIMAGE 2025 samples of this reach (turbid glacial water is
    grey-cyan: G-R and B-R >= 7; dry gravel is bright and neutral; vegetation has G >> B; foam is
    bright with a slight blue cast and is only meaningful inside the wetted channel)."""
    rgb = read_tif(project.source_dir / "imagery" / "ortho.tif").astype(np.int16)
    R, G, B = rgb[0], rgb[1], rgb[2]
    L = (R + G + B) / 3
    water = (G - R >= 7) & (B - R >= 7) & (B - G >= -10) & ((L < 180) | (B - R >= 12)) & (L > 60)
    gravel = (L >= 170) & (np.abs(R - B) < 10) & ~water
    veg = (G - B > 12) & (G >= R)
    white = (L >= 160) & (B - R >= 3) & (B - R <= 35) & (np.maximum(np.maximum(R, G), B) - np.minimum(np.minimum(R, G), B) < 45)
    f = int(round(grid.res / project.ortho_grid.res))
    ny, nx = grid.shape

    def block(m):
        return m[: ny * f, : nx * f].reshape(ny, f, nx, f).mean(axis=(1, 3))

    return block(water), block(gravel), block(veg), block(white)


def _flow_aligned_fill(values, known, target, S, N, method="linear", aniso=4.0):
    """Interpolate `values` from `known` cells into `target` cells in (station/aniso, offset) space,
    i.e. preferentially along the flow direction (used under bridge decks)."""
    from scipy.interpolate import griddata

    kr, kc = np.nonzero(known)
    tr, tc = np.nonzero(target)
    if kr.size < 4 or tr.size == 0:
        return values
    pts = np.column_stack([S[kr, kc] / aniso, N[kr, kc]])
    q = np.column_stack([S[tr, tc] / aniso, N[tr, tc]])
    v = griddata(pts, values[kr, kc], q, method=method)
    if method != "nearest":
        bad = np.isnan(v)
        if bad.any():
            v[bad] = griddata(pts, values[kr, kc], q[bad], method="nearest")
    out = values.copy()
    out[tr, tc] = v
    return out


def _decks(grid, ndsm, dsm, deck_mask, axes):
    decks = []
    lab, n = ndimage.label(deck_mask)
    for i in range(1, n + 1):
        m = lab == i
        if m.sum() * grid.res ** 2 < 30:
            continue
        geoms = [shape(g) for g, v in features.shapes(m.astype(np.uint8), mask=m, transform=grid.transform()) if v]
        poly = unary_union(geoms).simplify(grid.res)
        z = dsm[m]
        hits = [(nm, pr) for nm, pr, g in axes if g.intersects(poly)]
        names = sorted({(pr.get("strassennummer") or pr.get("strassenname") or pr.get("name") or nm)
                        for nm, pr in hits})
        decks.append({"type": "Feature", "id": f"deck-{len(decks) + 1}",
                      "properties": {"kind": "bridge_deck", "carries": ", ".join(n for n in names if n),
                                     "deck_elevation_median": round(float(np.median(z)), 2),
                                     "deck_elevation_min": round(float(np.percentile(z, 5)), 2),
                                     "area": round(float(poly.area), 1),
                                     "source": "topo channel: DSM minus DTM (> 3 m) on a transport axis"},
                      "geometry": shapely.geometry.mapping(poly)})
    return decks


def build(project: Project, log=print) -> dict:
    """Reconstruct the riverbed from the three channels + fusion + manual edits."""
    from . import fusion as fusion_mod
    from .channels.video import video_evidence
    from .evidence import imagery_evidence, landmarks_from_decks, topo_evidence

    grid = project.model_grid
    crs = project.crs
    edits = project.load_edits()
    out = project.model_dir
    out.mkdir(parents=True, exist_ok=True)
    ev_dir = project.evidence_dir
    ev_dir.mkdir(parents=True, exist_ok=True)
    topo = project.source_dir / "topo"

    # ---- topo channel ---------------------------------------------------------------------------
    dem = read_tif(topo / "dem.tif").astype(np.float64)
    has_dsm = (topo / "dsm.tif").exists()
    dsm = read_tif(topo / "dsm.tif").astype(np.float64) if has_dsm else dem.copy()
    if np.isnan(dem).any():
        log(f"  WARNING: {int(np.isnan(dem).sum())} DEM nodata cells filled with nearest values")
        idx = ndimage.distance_transform_edt(np.isnan(dem), return_distances=False, return_indices=True)
        dem = dem[tuple(idx)]
    ndsm = np.nan_to_num(dsm - dem, nan=0.0)

    line = load_centerline(project, grid)
    S, N = station_offset(line, grid)
    wm = edits.get("water_mask", {})
    corridor = np.abs(N) < float(wm.get("corridor_halfwidth", 90.0))

    # transport axes crossing the river: elevated surfaces on them are bridge decks
    axes = []
    for pth in sorted((topo / "vectors").glob("*.geojson")):
        if pth.stem == "river_centerline":
            continue
        for f in json.loads(pth.read_text())["features"]:
            g = shape(f["geometry"])
            if g.intersects(line):
                axes.append((pth.stem, f["properties"], g))
    axis_mask = np.zeros(grid.shape, bool)
    if axes:
        axis_mask = features.rasterize([(g.buffer(12.0), 1) for _, _, g in axes], out_shape=grid.shape,
                                       transform=grid.transform()).astype(bool)
    deck_core = (ndsm > 3.0) & corridor & axis_mask
    under_deck = ndimage.binary_dilation(deck_core, iterations=3) & corridor
    # Terrain under decks is interpolated by the data provider (artefacts). Re-interpolate it along
    # the flow direction from the terrain just upstream and downstream of the deck.
    if under_deck.any():
        ring = ndimage.binary_dilation(under_deck, iterations=3) & ~under_deck
        dem = _flow_aligned_fill(dem, ring, under_deck, S, N)
        log(f"  re-interpolated terrain under bridge decks along the flow: {int(under_deck.sum())} cells")

    # 1. survey water surface (1-D) ----------------------------------------------------------------
    st, prof = survey_water_surface(dem, S, N, corridor & ~under_deck)
    wse_1d = np.interp(S, st, prof)
    log(f"  survey water surface: {prof[0]:.2f} m -> {prof[-1]:.2f} m over {st[-1] - st[0]:.0f} m "
        f"(mean slope {1000 * (prof[0] - prof[-1]) / (st[-1] - st[0]):.2f} ‰)")

    # 2. water mask: imagery colour + topo height ---------------------------------------------------
    tol = float(wm.get("tolerance", 0.25))
    wfrac, gfrac, vfrac, white = ortho_fractions(project, grid)
    d1 = dem - wse_1d
    # NB: DSM and DTM may come from different survey epochs -> only trust DSM-DTM for > 2.5 m objects
    seed = corridor & (wfrac >= 0.5) & (d1 < 1.5) & (ndsm < 2.5)
    water = seed | (corridor & (d1 < tol) & (gfrac < 0.5) & (vfrac < 0.5))
    water = ndimage.binary_opening(water, iterations=1) & ~under_deck
    on_line = features.rasterize([(line, 1)], out_shape=grid.shape, transform=grid.transform()).astype(bool)

    def connected(m):
        lab, _ = ndimage.label(m)
        keep = np.unique(lab[(on_line | under_deck) & m])
        return np.isin(lab, keep[keep > 0])

    water = connected(water)
    sig = 3.0 / grid.res
    den = ndimage.gaussian_filter(water.astype(float), sig)
    num = ndimage.gaussian_filter(np.where(water, dem, 0.0), sig)
    wse2d = np.where(den > 0.05, num / np.maximum(den, 1e-9), np.nan)
    near = np.nan_to_num(dem - wse2d, nan=99.0)
    water |= corridor & (near < tol) & (gfrac < 0.5) & (vfrac < 0.5) & (ndsm < 2.5) & ~under_deck \
        & ndimage.binary_dilation(water, iterations=3)
    water = connected(water)
    holes = ndimage.binary_fill_holes(water) & ~water
    hl, nh = ndimage.label(holes)
    if nh:
        sizes = ndimage.sum(holes, hl, range(1, nh + 1)) * grid.res ** 2
        water |= np.isin(hl, np.where(sizes < 4.0)[0] + 1)

    # 3. gravel bars ------------------------------------------------------------------------------
    gb = edits.get("gravel_banks", {})
    den = ndimage.gaussian_filter(water.astype(float), sig)
    num = ndimage.gaussian_filter(np.where(water, dem, 0.0), sig)
    wse = np.where(water & (den > 1e-6), num / np.maximum(den, 1e-9), np.nan)
    idx = ndimage.distance_transform_edt(np.isnan(wse), return_distances=False, return_indices=True)
    wse_tmp = wse[tuple(idx)]
    gravel = np.zeros(grid.shape, bool)
    if gb.get("auto_detect", True):
        cand = (corridor & ~water & ~under_deck & (dem - wse_tmp < float(gb.get("max_height_above_water", 2.0)))
                & (ndsm < float(gb.get("max_vegetation_height", 1.5))) & (vfrac < 0.5))
        near_water = ndimage.binary_dilation(water, iterations=int(round(3 / grid.res)))
        lab, n = ndimage.label(cand)
        if n:
            touch = np.unique(lab[near_water & cand])
            sizes = ndimage.sum(cand, lab, range(1, n + 1)) * grid.res ** 2
            gravel = np.isin(lab, [l for l in touch if l > 0 and sizes[l - 1] >= float(gb.get("min_area", 25.0))])

    # under decks neither topo nor imagery see the surface: continue the classes along the flow
    if under_deck.any():
        cls0 = np.where(water, 1.0, np.where(gravel, 2.0, 0.0))
        ring = ndimage.binary_dilation(under_deck, iterations=3) & ~under_deck & corridor
        filled = _flow_aligned_fill(cls0, ring, under_deck, S, N, method="nearest")
        water |= under_deck & (filled == 1)
        gravel |= under_deck & (filled == 2)
    water |= _rasterize(wm.get("include_polygons", []), grid)
    water &= ~_rasterize(wm.get("exclude_polygons", []), grid)
    gravel |= _rasterize([p["coords"] if isinstance(p, dict) else p for p in gb.get("polygons", [])], grid)
    gravel &= ~water
    log(f"  water mask: {water.sum() * grid.res ** 2:.0f} m2, gravel bars: {gravel.sum() * grid.res ** 2:.0f} m2")

    den = ndimage.gaussian_filter(water.astype(float), sig)
    num = ndimage.gaussian_filter(np.where(water, dem, 0.0), sig)
    wse = np.where(water & (den > 1e-6), num / np.maximum(den, 1e-9), np.nan)
    idx = ndimage.distance_transform_edt(np.isnan(wse), return_distances=False, return_indices=True)
    wse_survey = wse[tuple(idx)]

    # 4. bridge decks + landmarks (used to register the video channel) ----------------------------
    decks = _decks(grid, ndsm, dsm, ndimage.binary_closing(deck_core & ndimage.binary_dilation(water | gravel, iterations=5), iterations=1), axes) if has_dsm else []
    landmarks = landmarks_from_decks(decks, line)
    log(f"  landmarks: " + ", ".join(f"{k} @ {v['station']:.0f} m" for k, v in landmarks.items()))

    # 5. evidence from all three channels + fusion ------------------------------------------------
    ev_topo = topo_evidence(grid, dem, wse_survey, water, S, line)
    ev_img = imagery_evidence(grid, white, water, S, line)
    ev_vid, tracks, segments = video_evidence(project, landmarks, line, log)
    for name, fs in (("topo", ev_topo), ("imagery", ev_img), ("video", ev_vid)):
        (ev_dir / f"{name}.geojson").write_text(json.dumps({"type": "FeatureCollection", "crs": crs, "features": fs}))
    (ev_dir / "video_tracks.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": tracks}))
    (ev_dir / "video_segments.json").write_text(json.dumps(segments, indent=1))
    (ev_dir / "landmarks.json").write_text(json.dumps(landmarks, indent=1))
    cands = fusion_mod.fuse(ev_topo + ev_img + ev_vid, edits, project.cfg.get("fusion") or {})
    (ev_dir / "candidates.json").write_text(json.dumps(cands, indent=1))
    counts = {s: sum(c["status"] == s for c in cands) for s in ("auto", "suggested", "modelled", "hint", "rejected")}
    log(f"  evidence: topo {len(ev_topo)}, imagery {len(ev_img)}, video {len(ev_vid)} -> candidates {counts}")

    # 6. bathymetry estimate ----------------------------------------------------------------------
    bp = edits.get("bathymetry", {})
    n_man = float(bp.get("manning_n", 0.032))
    q_ref = float(bp.get("reference_discharge", 60.0))
    edge = float(bp.get("edge_depth", 0.15))
    p = float(bp.get("shape_exponent", 2.0))
    win = float(bp.get("slope_window", 150.0))
    k = max(1, int(round(win / (st[1] - st[0]))))
    slope = -np.gradient(ndimage.uniform_filter1d(prof, k, mode="nearest"), st)
    slope = np.maximum(ndimage.uniform_filter1d(slope, k, mode="nearest"), float(bp.get("min_slope", 0.001)))
    dist = ndimage.distance_transform_edt(water) * grid.res
    bin_len = 10.0
    bins = np.arange(st[0], st[-1] + bin_len, bin_len)
    bidx = np.clip(np.digitize(S, bins) - 1, 0, len(bins) - 2)
    dmax_bins = np.full(len(bins) - 1, np.nan)
    width_bins = np.full(len(bins) - 1, np.nan)
    shape_f = np.zeros(grid.shape)
    for b in range(len(bins) - 1):
        m = water & (bidx == b)
        if m.sum() < 10:
            continue
        hw = max(np.percentile(dist[m], 98), grid.res)
        f = 1 - (1 - np.clip(dist[m] / hw, 0, 1)) ** p
        shape_f[m] = f
        width_bins[b] = m.sum() * grid.res ** 2 / bin_len
        sb = float(np.interp(0.5 * (bins[b] + bins[b + 1]), st, slope))
        if bp.get("max_depth_override"):
            dmax_bins[b] = float(bp["max_depth_override"])
            continue
        lo, hi = edge + 1e-3, 20.0
        for _ in range(50):
            mid = 0.5 * (lo + hi)
            q = (grid.res ** 2 / bin_len) * np.sum((edge + (mid - edge) * f) ** (5 / 3)) * np.sqrt(sb) / n_man
            lo, hi = (mid, hi) if q < q_ref else (lo, mid)
        dmax_bins[b] = 0.5 * (lo + hi)
    border = np.zeros(grid.shape, bool)
    border[[0, -1], :] = True
    border[:, [0, -1]] = True
    dmax_bins[np.unique(bidx[border & water])] = np.nan
    dmax_bins = np.clip(dmax_bins, 0.3, 8.0)
    good = ~np.isnan(dmax_bins)
    bc = 0.5 * (bins[:-1] + bins[1:])
    dmax_s = np.interp(bc, bc[good], ndimage.uniform_filter1d(dmax_bins[good], 3, mode="nearest"))
    dmax = np.interp(S, bc, dmax_s) * float(bp.get("depth_scale", 1.0))
    depth = np.where(water, edge + (dmax - edge) * shape_f, 0.0)
    log(f"  estimated max depth: {np.nanmin(dmax_bins):.2f}–{np.nanmax(dmax_bins):.2f} m (Q_ref={q_ref:.0f} m3/s)")
    bed = np.where(water, wse_survey - depth, dem)

    # 7. manual edits -----------------------------------------------------------------------------
    tilt = float(bp.get("bed_tilt_permille", 0.0)) / 1000.0
    if tilt:
        chan = water | gravel
        smid = 0.5 * (S[chan].min() + S[chan].max())
        bed = np.where(chan, bed - tilt * (S - smid), bed)
    for patch in edits.get("bed_patches", []):
        m = _rasterize([patch["polygon"]], grid)
        v = float(patch["value"])
        mode = patch.get("mode", "offset")
        if mode == "offset":
            bed[m] += v
        elif mode == "set":
            bed[m] = v
        elif mode == "min":
            bed[m] = np.maximum(bed[m], v)
        elif mode == "max":
            bed[m] = np.minimum(bed[m], v)

    classes = np.zeros(grid.shape, np.uint8)
    classes[gravel] = CLASS_GRAVEL
    classes[water] = CLASS_WATER
    n_bed = float((edits.get("simulation") or {}).get("manning_n") or project.cfg["simulation"].get("manning_n", 0.032))
    manning = np.full(grid.shape, n_bed)
    manning[~(water | gravel)] = 0.06
    solid = np.zeros(grid.shape, bool)
    # obstacles = manual edits (authoritative) + candidates fused automatically from >= 2 channels
    obs_list = [o for o in edits.get("obstacles", [])]
    auto = [c["obstacle"] for c in cands if c["status"] == "auto"]
    if auto:
        log(f"  {len(auto)} fused obstacle(s) added automatically: {', '.join(o['id'] for o in auto)}")
    derived = obstacles_mod.apply(obs_list + auto, grid, bed, wse_survey, manning, solid, classes, log)

    # 8. write ------------------------------------------------------------------------------------
    for name, a, nd in (("bed", bed.astype(np.float32), None), ("wse_survey", wse_survey.astype(np.float32), None),
                        ("depth_estimate", depth.astype(np.float32), None), ("classes", classes, None),
                        ("manning", manning.astype(np.float32), None), ("solid", solid.astype(np.uint8), None),
                        ("station", S.astype(np.float32), None), ("offset", N.astype(np.float32), None)):
        write_tif(out / f"{name}.tif", a, grid, crs, nodata=nd)

    def poly_fc(mask, kind):
        geoms = [shape(g) for g, v in features.shapes(mask.astype(np.uint8), mask=mask, transform=grid.transform()) if v]
        return [{"type": "Feature", "properties": {"kind": kind, "area": round(g.area, 1)},
                 "geometry": shapely.geometry.mapping(g.simplify(grid.res * 0.5))} for g in geoms if g.area >= 4]

    feats = (poly_fc(water, "water_survey") + poly_fc(gravel, "gravel_bar") + decks
             + [{"type": "Feature", "properties": {"kind": "centerline"}, "geometry": shapely.geometry.mapping(line)}])
    (out / "features.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    (out / "obstacles.geojson").write_text(json.dumps(obstacles_mod.to_geojson(obs_list + auto, derived)))
    summary = {
        "grid": grid.to_dict(),
        "survey_profile": {"station": [round(v, 1) for v in st[::5]], "wse": [round(v, 3) for v in prof[::5]]},
        "bins": {"station": [round(v, 1) for v in bc], "width": [None if np.isnan(v) else round(v, 1) for v in width_bins],
                 "max_depth": [None if np.isnan(v) else round(v, 2) for v in dmax_bins]},
        "bathymetry_params": bp, "manning_n_bed": n_bed,
        "obstacles": derived, "auto_obstacles": [o["id"] for o in auto],
        "landmarks": landmarks, "candidate_counts": counts,
        "areas_m2": {"water": float(water.sum() * grid.res ** 2), "gravel": float(gravel.sum() * grid.res ** 2)},
    }
    (out / "model.json").write_text(json.dumps(summary, indent=1))
    log(f"  model written to {out}")
    return summary
