# Input channels, matching and fusion

The river model is built from three independent input channels. Each one contributes what it is
good at, and none of them is trusted alone for things it cannot see.

| Channel | Typical source | Contributes | Cannot see |
|---|---|---|---|
| **Topo** | national lidar DTM/DSM + topographic vectors (swisstopo, BEV, BKG, IGN, …) | land and shore heights, water surface on the survey day (slope, steps, ramps), river centreline, bridges = **landmarks**, emergent objects | the bed under water, anything under bridge decks |
| **Imagery** | orthophoto | wetted channel vs gravel vs vegetation, **whitewater / foam** = first hint of submerged obstacles | depth, what causes the whitewater, anything under decks |
| **Video** | first-person footage from the boat (+ optional GPS) | piers and boulders hidden under decks, holes, waves, eddies, **travel times** (= surface speed) | exact map positions (unless GPS), anything behind the camera |

## Pipeline

```
 topo ──► provider ──► source/topo ──┐
 imagery ► provider ──► source/imagery ┼─► registration ─► evidence per channel ─► fusion ─► riverbed ─► simulate ─► validate ─► export
 video ──► provider ──► source/video ──┘   (common CRS, grid,      (common schema)        (candidates)  (+ manual    (2-D SWE)   (flow vs
                                            river stationing,                                          edits)                  evidence)
                                            video time→position)
```

* **Providers** (`config/*.yaml → channels.<name>.provider`) hide where the data comes from.
  `swisstopo` downloads Swiss data, and `files` reads local GeoTIFF/GeoJSON in **any CRS** and
  reprojects it to the project CRS. A new country needs either local files or a new provider module
  implementing the channel contract in `src/rivergen/channels/__init__.py`. See
  `config/example_files_provider.yaml`.
* **Registration** puts everything into one frame: the project CRS, the model grid, and the river
  stationing (distance along the centreline, increasing downstream). The video is registered in
  time: `t → station → position`.
* **Evidence** is the only thing fusion and validation read. Every item has `channel`, `kind`
  (`object`, `hydraulic_feature`), `type`, `confidence` and `uncertainty_m`
  (`work/<name>/evidence/*.geojson`).
* **Fusion** clusters evidence within `fusion.cluster_radius` and creates obstacle candidates:

  | Status | Rule | Effect |
  |---|---|---|
  | `auto` | object evidence, ≥ 2 channels, confidence ≥ 0.75 | enters the model automatically |
  | `suggested` | object evidence from one channel, or hydraulic evidence from two channels | shown in the viewer → accept / reject |
  | `modelled` | already explained by an obstacle in the edits file | corroboration only |
  | `hint` | hydraulic evidence from a single channel (e.g. one whitewater patch) | shown on request, never modelled |
  | `rejected` | id listed in `edits.rejected_candidates` | ignored |

  An obstacle inferred only from hydraulic signs (whitewater + hole) never enters automatically,
  because its size and height would be a guess. Manual edits always win.
* **Validation** compares the simulated flow with the evidence: imagery whitewater, video features
  and video travel times. Drift segments give a roughness calibration:
  `n_new = n · (v_model / v_observed)^(1/0.6)`.

## Video workflow (in the viewer)

1. Copy the footage into the project, e.g. `data/video/rhein-2025-06-14.mp4`. Media files are
   git-ignored. If the camera records GPS (GoPro, DJI, phone), also export a **GPX** file
   (e.g. with `gopro2gpx` or GoPro Telemetry Extractor) and set `telemetry.gpx` in
   `inputs/bad_ragaz/videos.json`.
2. `uv run rivergen serve`, then **+ Video** and enter the path. Press **Fuse**: the video is probed,
   and moments where the sky goes dark (passing under a deck) are listed as *auto-detected passes*.
3. **Registration.** For each bridge landmark, seek to the moment you pass under it and press
   **passing now**. Two landmarks are enough, three are better. The boat marker then follows the
   video on the map. With GPX, this step is optional.
4. **Drift.** Mark stretches where you are not paddling (**Start drift / End drift**). These give
   surface-speed measurements.
5. **Observations.** Pause where you see a pier, boulder, hole, wave or eddy, choose the type, and
   either **At boat** (position = registered boat position, ±15 m) or **On map** (click the place,
   ±5 m). Pier positions from the footage are exactly what the topo and imagery channels cannot
   provide.
6. Enter the **discharge on the day** if you know it. Validation only uses speeds quantitatively
   when it is within 15 % of the simulated scenario.
7. **Fuse**, then review the candidates. Accept or reject them, then **Run (full)**. Check the
   *Validation* panel.

`inputs/bad_ragaz/videos.json` is plain JSON and versioned, so registrations and observations are
reviewable like any other input.

## What the current Bad Ragaz model uses

* Topo (swisstopo): 1 emergent object (the riprap island), 3 landmarks
  (`bridge-railway` at station 744 m, `bridge-s844` (footbridge), `bridge-n13` (A13) at 1096 m).
* Imagery (swisstopo): 57 whitewater patches. Combined with topo they confirm the island; 39
  remain single-channel hints (ramp at the railway bridge, riffle below the A13, bank riprap).
* Video: **none yet**. The railway and A13 piers stay out of the model until the footage (or plans)
  shows them.
