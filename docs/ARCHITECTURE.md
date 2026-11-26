# Architecture

**Goal:** turn real geographic data into a physically meaningful, inspectable, static river asset
that a separate kayaking game can load. This repository contains no game code.

```
 topo ─────┐ providers: swisstopo | files (any CRS)
 imagery ──┼─► A import ─► source/{topo,imagery,video}
 video ────┘                     │
                                 ▼
             B build: registration (CRS, grid, stationing, video time→position)
                      → evidence per channel → fusion (candidates) → riverbed  ◄── edits/*.json (manual, wins)
                                 │
                                 ▼
             C1 simulate (2-D SWE on AOI + boundary buffer) → C1b validate (flow vs imagery/video evidence)
                                 │
                                 ▼
             C2 export (cropped to AOI) ──► asset ──► viewer / future game
```

The three input channels, their matching and fusion rules are described in
[INPUT_CHANNELS.md](INPUT_CHANNELS.md).

| Concern | Choice | Why |
|---|---|---|
| Geographic formats | Cloud-Optimised GeoTIFF (rasters), GeoJSON (vectors), LV95/LN02 throughout | native swisstopo delivery formats, no reprojection error |
| Terrain representation | regular grid, 1 m (configurable), axis-aligned in LV95 | directly usable by a finite-volume solver and by games (heightfield) |
| Separation of source and edits | `source/` is never modified; all interpretation lives in `edits/*.json` | edits are reviewable and diffable, and can be re-applied to newer data |
| Hydraulic solver | own 2-D shallow-water finite-volume solver (Python + numba) | small, transparent, verifiable; no external binary; ~4 min for 1 km of river |
| Output | static directory: JSON manifest + raw f32 grids + PNG/JPG + GeoJSON | trivially fetched and `Float32Array`-viewed in a browser, gzip-friendly, engine-agnostic |
| Visualisation | vanilla JS + Canvas 2D, served by a tiny Python dev server | zero build step, zero dependencies, fast enough for 0.5 M cells |

Code map (`src/rivergen/`):

| Module | Stage | Responsibility |
|---|---|---|
| `config.py` | – | project file, `Grid` definition, directory layout |
| `channels/` | A | channel contract + providers: `swisstopo_provider.py`, `files.py` (any CRS), `video.py` |
| `swisstopo.py` | A | low-level STAC / geo.admin API client |
| `importer.py`, `rasterio_utils.py` | A | run providers, reproject/mosaic onto the model grid |
| `evidence.py` | B | per-channel evidence (emergent objects, whitewater, landmarks) |
| `fusion.py` | B | cluster evidence → obstacle candidates with status |
| `riverbed.py` | B | water/gravel masks, flow-aligned under-deck fill, bathymetry, edits, decks |
| `validate.py` | C1b | simulated flow vs imagery / video evidence, roughness calibration |
| `obstacles.py` | B | obstacle geometry, sub-cell rasterisation, bed/roughness/solid burn-in |
| `solver.py` | C1 | generic 2-D SWE solver (knows nothing about rivers or files) |
| `simulate.py` | C1 | boundary conditions, spin-up, time averaging, diagnostics |
| `export.py` | C2 | asset writer (format in ASSET_FORMAT.md) |
| `server.py`, `viewer/` | – | inspection and editing tool |

## A. Import

`rivergen import` queries the STAC API for the AOI, takes the newest tile per km², downloads COGs
into `data/raw/` (cache), then:

* DEM / DSM → project grid with *average* / *max* resampling (1 m),
* orthophoto → 0.25 m RGB,
* vectors (Rhine centreline, railways, roads, national roads) → GeoJSON,
* `provenance.json` with every URL and acquisition year.

## B. Riverbed reconstruction

1. **Stationing.** Each cell gets an along-channel station `s` and a lateral offset `n` relative to
   the swissTLM3D centreline, oriented from the inflow side.
2. **Survey water surface.** A robust 1-D profile (15th percentile per 2 m bin, forced to be
   non-increasing downstream) gives the reach slope. A 2-D surface (normalised Gaussian convolution of
   the DTM over water cells, σ = 3 m) then follows oblique features such as the block ramp.
3. **Water mask.** Orthophoto colour (turbid glacial water is grey-cyan; dry gravel bright and
   neutral; vegetation green) combined with *DTM ≤ water surface + 0.25 m*, region-grown from the
   centreline. Under bridge decks, where neither source sees the water, gaps are closed
   morphologically.
4. **Gravel bars.** Unvegetated cells next to the water and less than 2 m above it.
5. **Under-deck terrain and classes.** The provider's interpolation under bridges leaves ridges.
   Terrain and water/gravel classes are re-interpolated **along the flow direction** (in station /
   offset space, anisotropic) from just upstream and downstream of the deck.
6. **Bathymetry (estimate).** For 10 m station bins, solve Manning's normal-depth equation for an
   *assumed survey discharge* `Q_ref` over the actual wetted cross-section. Depth is distributed
   across the section with `d = d_edge + (d_max − d_edge)·(1 − (1 − r)^p)`, where `r` is the
   normalised distance to the bank. Bins cut by the grid edge are interpolated. Then
   `bed = water surface − depth`.
7. **Manual edits** (from `edits/*.json`): water include/exclude polygons, bed patches
   (set/offset/min/max), extra bed tilt, depth scale, gravel polygons.
8. **Obstacles.** Circle, ellipse or polygon. Each is rasterised with 4×4 sub-sampling: coverage
   ≥ 50 % → solid wall cells (if `solid`), otherwise the bed is raised to a flat or dome profile and
   roughness is increased. Elevation can be `absolute_top`, `height_above_bed` or
   `below_water_surface`.
9. **Bridge decks** = DSM − DTM > 3 m on a transport axis crossing the river. They are exported as
   polygons with deck elevation (clearance for the game).

All editable parameters are in `edits/bad_ragaz.json`. The viewer edits the same file.

## C1. Hydraulic simulation

Depth-averaged shallow-water equations with bed slope, Manning friction, wetting/drying and solid
obstacles:

* **Finite volume** on the same grid as the bed. **MUSCL** (minmod) reconstruction of `h`,
  `η = h + z`, `u`, `v`, falling back to first order next to dry or solid cells. **SSP-RK2** time
  stepping with CFL 0.45.
* **Hydrostatic reconstruction** (Audusse et al. 2004) with a centred second-order bed-slope term.
  This makes the scheme well-balanced (a lake at rest stays exactly at rest, also over steps) and
  keeps depth non-negative, which gives robust wetting and drying on gravel bars.
* **HLL** flux for mass and normal momentum. **Upwind (contact) transport of tangential momentum**
  (HLLC-like) keeps shear layers sharp, which matters for wakes and eddy lines.
* **Semi-implicit Manning friction**, unconditionally stable in very shallow water.
* **Solid cells** are reflective walls.
* **Boundaries:** inflow discharge distributed over the wet inflow cells ∝ h^5/3 (conveyance),
  ramped up over 120 s, and **directed along the river centreline** where it crosses the edge. Outflow is a normal-flow condition (zero depth gradient on a bed extended
  with the reach slope). Other sides are walls.
* **Initial state** = survey water surface. **Spin-up** 900 s, then **300 s of time averaging**. The
  asset stores mean depth and velocity plus `speed_std` (unsteadiness: vortex shedding behind piers,
  eddy lines, jumps).
* Only the wet band (+3 cells) of each row is computed, so cost scales with river area, not AOI area.
  Kernels run on 8 threads (more is slower: memory-bound and launch latency).

### Boundary buffer

The simulation runs on the AOI plus `simulation.boundary_buffer` (150 m) on every side, and export
crops back to the AOI. Inflow and outflow edges, where the imposed boundary conditions distort the
flow direction, therefore never appear in the asset. Measured effect on the AOI: mean deviation of
the flow from the channel direction near the upstream edge dropped from 12.6° to 3.5°, and under
the A13 from 8.3 % to 0.3 % of cells deviating by more than 30°.

### Verification and validation

`tests/test_solver.py` (all pass):

| Test | Checks | Result |
|---|---|---|
| Lake at rest over bumpy bed + dry island + solid block | well-balancing, wet/dry | velocities < 1e-10 m/s |
| Dam break vs Stoker exact solution | shock capturing, rarefaction | mean depth error < 2 cm |
| Uniform channel flow | Manning normal depth, discharge conservation, BCs | < 3 % depth error, < 2 % Q error |

Bad Ragaz run (1 m grid, 150 m³/s): discharge at 10/50/90 % of the reach is 150.6 / 150.9 /
150.2 m³/s (mass balance 0.6 %), 18 k steps, about 4 min wall time.

Independent plausibility check: the solver's supercritical zones (Fr > 1) fall exactly on the block
ramp upstream of the railway bridge and the riffle downstream of the A13. Those are the two places
where SWISSIMAGE shows whitewater, and the image was not used to place them.

## C2. Asset export

See [ASSET_FORMAT.md](ASSET_FORMAT.md). Physics grids are separate from rendering textures and from
geometry. Everything is plain files plus a self-describing manifest, so a game can ignore what it
does not need.

## Visualisation tool

`rivergen serve` → <http://127.0.0.1:8000/>. It serves the viewer, the assets and a small JSON API.
It binds to localhost only, because it can rewrite edits and launch runs.

* pan (drag) / zoom (wheel) / double-click to fit
* base: orthophoto or shaded riverbed; overlay: depth, speed, unsteadiness, Froude, WSE, bed,
  classes, roughness, with legend and opacity
* flow arrows (density adapts to zoom), obstacles, gravel bars, bridge decks, centreline, LV95 grid
* hover readout: LV95 coordinates, bed, depth, WSE, speed, direction, Froude, σ, class
* editor: add pier / boulder / polygon, drag to move, edit shape, elevation, roughness and solidity;
  edit reconstruction parameters and scenario discharge; save; run *quick* (80 s, for layout checks)
  or *full* simulation; the asset reloads when the run finishes

Without the server, the viewer works read-only on any static host
(`viewer/index.html?asset=../assets/<name>/`).

## Known limitations and next steps

1. **Bed is estimated.** It is the main uncertainty. Next: a point/cross-section importer for
   surveyed bathymetry, and calibration against observed water levels (footage, gauge).
2. **Rail and A13 piers are missing** (not observable in the data). Add them in the viewer once
   positions are known.
3. **Resolution.** At 1 m a 2.4 m pier is about 4 cells, which is enough for blockage and a wake
   but not for detailed separation. Set `resolution: 0.5` for 4× the cells and about 8× the run time.
4. **Physics.** Depth-averaged, no turbulence closure (numerical diffusion acts as one), no
   secondary currents, no air entrainment. The block ramp is represented only through the survey
   water-surface step and the resulting bed step.
5. **Single scenario per asset.** Several discharges could be exported as separate assets, or as
   extra layer sets under one manifest (additive, non-breaking).
6. The grid is axis-aligned. For long reaches, a river-aligned curvilinear grid or several tiles
   would save memory.
