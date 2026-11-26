# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A data-generation tool. It reconstructs a riverbed from geodata, simulates 2-D shallow-water flow
offline, and exports a static, **game-independent** river asset. The first reach is the Alpine Rhine
at Bad Ragaz (railway bridge → A13 bridge). The kayaking game that will consume the asset is a
separate project: no game logic, physics or real-time simulation belongs here.

**Do not fabricate geographic information.** Obstacles, depths and discharges must come from data
(topo / imagery / video evidence) or from the edits file, with `source` and `confidence` stated.
Assumed values are labelled as assumptions (see `assumptions` in the asset manifest). The railway
and A13 bridge piers are deliberately absent: they are invisible in the data and must come from the
video channel or the user.

## Commands

Python ≥ 3.12 managed with `uv`. No linter is configured.

```bash
uv sync
uv run rivergen all                       # import → build → simulate → validate → export (~7 min)
uv run rivergen import [--channel video]  # stages can run alone: import | build | simulate | validate | export
uv run rivergen simulate --quick          # 80 s simulated time, for layout/smoke checks (not converged)
uv run rivergen serve --port 8765         # viewer + editing API at http://127.0.0.1:8765/
uv run pytest                             # all tests (~4 s)
uv run pytest tests/test_solver.py::test_dam_break_matches_stoker_solution   # single test
node examples/load_asset.mjs assets/bad-ragaz-rail-a13                      # consume the asset (Node ≥ 18)
```

All commands take `--config config/<reach>.yaml` (default `config/bad_ragaz.yaml`).

`test_asset_manifest_and_binary_layers_are_consistent` is skipped unless an asset has been exported.
Viewer JS has no build step; check syntax with `node --check viewer/viewer.js`.

Headless browser for viewer checks: Playwright is installed as a standalone uv tool. Run scripts
with `~/.local/share/uv/tools/playwright/bin/python -I script.py` against a running `serve`. Do not
use npm `playwright@1.49`: under the installed Node v26 its browser unzip silently fails.

## Architecture

### Pipeline and directory contract

```
channels (topo, imagery, video) ─► A import ─► work/<name>/source/{topo,imagery,video}/   (read-only afterwards)
                                   B build  ─► work/<name>/evidence/  (per-channel evidence, landmarks, candidates)
                                               work/<name>/model/     (bed, classes, manning, solid, station/offset rasters)
                                   C simulate ─► work/<name>/sim/ ; validate ─► sim/validation.json
                                   export   ─► assets/<name>/        (format: docs/ASSET_FORMAT.md)
```

* Downloads are cached unmodified in `data/raw/`. `data/`, `work/` and `assets/` are git-ignored, as
  is footage (`data/video/`).
* Human inputs are versioned and never overwritten by the pipeline:
  - `edits/<reach>.json`: manual obstacles, bathymetry parameters, mask polygons,
    `rejected_candidates`, `simulation` overrides (discharge, manning_n). **Manual edits always win
    over fusion.**
  - `inputs/<reach>/videos.json`: video registration (landmark pass times or GPX), drift segments,
    observations.

  Both are edited by the viewer through the server API (`PUT /api/edits`, `PUT /api/videos`).

### Input channels and providers (`src/rivergen/channels/`)

Three channels, each produced by a provider chosen in the config (`channels.<name>.provider`):
`swisstopo` (topo, imagery) or `files` (local GeoTIFF/GeoJSON in **any CRS**, for other countries;
see `config/example_files_provider.yaml`), plus `video.py` for footage. The channel contract (which
files each must write) is in `channels/__init__.py`. Providers reproject everything into
`project.crs` on the **model grid**. New data sources should be new providers, not changes
downstream.

### Grids and coordinate conventions (easy to get wrong)

* `Project.grid` = AOI (the asset extent). `Project.model_grid` = AOI + `simulation.boundary_buffer`
  on every side. Import, build and simulate run on `model_grid`, and **export crops back** with
  `project.aoi_window()` so boundary-condition artefacts never reach the asset.
  `ortho_grid` is the model grid at `ortho_resolution`.
* Rasters and asset grids: row-major, **row 0 = north**, little-endian. Asset velocities are
  `velocity_u` = east, `velocity_v` = north.
* Inside `solver.py` the row axis points **south**: `hv` is south-positive and `state()` negates it.
  Arrays carry 2 ghost layers; boundary sides are handled through flipped/transposed views
  (`_view`, `_normal`).
* River stationing (`station`, `offset` from `riverbed.station_offset`) is distance along the topo
  centreline, oriented from the inflow side. Landmarks, video registration, bathymetry bins and the
  under-deck interpolation all use it. Under-deck fill interpolates in (station/4, offset) space,
  i.e. along the flow.

### Build (`riverbed.build`)

DEM over water = **water surface on the survey day**, not the bed. Steps:

1. Water mask: orthophoto colour (thresholds calibrated for this reach) plus DEM height above the
   survey water surface.
2. Gravel bars.
3. Bridge decks (DSM − DTM > 3 m on transport axes crossing the river) → **landmarks**.
4. Evidence per channel (`evidence.py`, `channels/video.py`) → `fusion.fuse` → candidates.
5. Bathymetry = survey surface − Manning normal depth for an *assumed* survey discharge.
6. Edits.
7. Obstacles = edits + `auto` candidates, burned in via `obstacles.apply`.

DSM and DTM come from different survey epochs: trust DSM − DTM only for objects > 2.5–3 m.

### Evidence and fusion rules

Evidence is a GeoJSON feature with `channel`, `kind` (`object` | `hydraulic_feature`), `type`,
`confidence` and `uncertainty_m`. Fusion clusters items and assigns a status:

* `auto`: needs *object* evidence and ≥ `min_channels` channels and ≥ `min_confidence`. A
  hydraulic-only cluster (e.g. whitewater + hole) can never be `auto`, because its geometry would be
  a guess.
* `modelled`: already explained by an edits obstacle.
* `suggested`: user accepts or rejects in the viewer.
* `hint`: single-channel hydraulic evidence.
* `rejected`: listed in `rejected_candidates`.

Changing these rules changes what enters the model: update `tests/test_channels_and_fusion.py` and
`docs/INPUT_CHANNELS.md`.

### Solver (`solver.py`, numba)

Generic and river-agnostic:
* finite volume with MUSCL-minmod + SSP-RK2;
* Audusse hydrostatic reconstruction (well-balanced, wet/dry), HLL with upwinded tangential momentum;
* semi-implicit Manning friction; solid cells are reflective walls;
* inflow discharge split ∝ h^5/3 along the edge, directed along the centreline; outflow is
  normal-flow.

Only the wet band of each row is computed (`_active_range` / `_rows_range`). Changes there risk
stale fluxes at the band edges. Threads are capped at 8 (measured faster).
`tests/test_solver.py` holds the analytical verification (lake at rest, Stoker dam break, Manning
normal depth). Keep it passing after any numerics change.

### Asset and viewer

* `export.py` writes asset format v1: manifest, raw `.f32`/`.u8` grids, textures, obstacle
  geometry in local metres. Breaking changes bump `format_version` and must be reflected in
  `docs/ASSET_FORMAT.md` and `viewer/riverasset.js`, the reference loader shared by the viewer and
  `examples/`.
* `viewer/` is vanilla JS on Canvas 2D. `viewer.js` mirrors the Python video registration
  (landmark interpolation along the centreline, ±30 s extrapolation) in `boatAt()`: keep both in sync.
* `server.py` binds to 127.0.0.1 only. It serves `/viewer`, `/assets` and `/media/<video id>`
  (HTTP Range, only files listed in `videos.json` inside the repo), and runs pipeline stages in a
  background thread.

### Further docs

`docs/ARCHITECTURE.md` (numerics, validation results, limitations), `docs/INPUT_CHANNELS.md`
(fusion and the video workflow), `docs/DATA_SOURCES.md` (datasets, licences, what is
real vs assumed, missing data), `docs/ASSET_FORMAT.md`.
