# River asset format — `rivergen-river-asset` v1

A river asset is a **directory of static files** that any engine can load over HTTP or from disk. It
contains no game logic: only geometry, physics fields, rendering helpers and metadata.

```
<asset>/
  manifest.json                     entry point – read this first
  physics/                          numerical grids (for physics / gameplay sampling)
    bed.f32  depth.f32  wse.f32  velocity_u.f32  velocity_v.f32  speed.f32
    speed_std.f32  froude.f32  manning_n.f32  classes.u8  flags.u8
  textures/                         rendering helpers
    ortho.jpg  bed_hillshade.png  depth.png  flow.png
  geometry/
    obstacles.json                  engine-friendly obstacles / collision shapes (local metres)
    obstacles.lv95.geojson          same obstacles in LV95 for GIS
    features.lv95.geojson           water/gravel polygons, bridge decks, centreline (LV95)
```

## Coordinate frames

* **Geographic:** horizontal EPSG:2056 (CH1903+/LV95), vertical LN02, metres.
* **Local frame** (recommended for engines): `x = E − origin[0]` (east), `y = N − origin[1]` (north),
  `z = height (LN02)`. `origin` = the south-west corner of the grid (`manifest.crs.origin`).
  Elevations stay absolute (≈ 490–520 m). Subtract a reference height in your engine if you need
  small numbers near the origin.
* Engines with Y-up (three.js, Babylon, Unity): map `(x, y, z)` → `(x, z, -y)` or similar. That is
  the engine's choice and deliberately not baked into the asset.

## Grids (`physics/`)

* Shape `ny × nx` (`manifest.grid`), cell size `cell_size` metres (1.0 m in the first asset).
* **Raw little-endian, row-major, row 0 = NORTH edge, column 0 = WEST edge**, no header. Load with
  `new Float32Array(buffer)` or `numpy.fromfile(path, '<f4').reshape(ny, nx)`.
* Cell centre in the local frame: `x = (col + 0.5)·cell`, `y = (ny − row − 0.5)·cell`.
* Float no-data is `NaN` (only `wse` uses it, for dry cells).
* Servers should gzip/brotli these files (they compress 5–10×, dry areas are zeros).

| Layer | Type | Unit | Meaning |
|---|---|---|---|
| `bed` | f32 | m | Bed / terrain elevation. **Estimated inside the channel** (see `assumptions`). |
| `depth` | f32 | m | Time-averaged water depth, 0 where dry. |
| `wse` | f32 | m | Water-surface elevation = bed + depth; NaN where dry. |
| `velocity_u`, `velocity_v` | f32 | m/s | Time-averaged depth-averaged velocity, **east** and **north** components. |
| `speed` | f32 | m/s | \|mean velocity\| |
| `speed_std` | f32 | m/s | Standard deviation of speed while averaging. High in pier wakes, eddy lines and hydraulic jumps; use it for turbulence or "boil" effects. |
| `froude` | f32 | – | Froude number; > 1 is supercritical (ramps, chutes). |
| `manning_n` | f32 | s·m^-1/3 | Roughness used by the solver. |
| `classes` | u8 | enum | 0 land/bank, 1 water at survey time, 2 gravel bar, 3 obstacle (raised bed), 4 solid obstacle |
| `flags` | u8 | bits | bit0 = wet in the simulation, bit1 = solid obstacle (impermeable) |

`manifest.layers.<name>` repeats file, dtype, unit, description and min/max for each layer.

### Sampling

Use **bilinear** interpolation for float layers and **nearest** for `classes` / `flags`. At the
shoreline, ignore NaN corners (the reference loader does). To treat the asset as a "river map",
the minimal per-frame sample is `velocity_u/v`, `depth` and `wse` at the object's position.

## Textures (`textures/`)

| File | Content | Decode |
|---|---|---|
| `ortho.jpg` | SWISSIMAGE RGB, north up, same bounds as the grid, `textures.ortho.cell_size` m/px | – |
| `bed_hillshade.png` | 8-bit hillshade of `bed`, grid resolution | – |
| `depth.png` | 8-bit depth | `depth = v/255 · scale` (scale in manifest) |
| `flow.png` | RGBA, grid resolution | `u = (R/255·2−1)·velocity_scale`, `v = (G/255·2−1)·velocity_scale`, `speed_std = B/255·speed_std_scale`, `A = 255` if wet |

`flow.png` is for GPU shaders (flow-mapped water normals, foam). Physics should use the f32 grids.

## Obstacles (`geometry/obstacles.json`)

```json
{ "coordinates": "local",
  "obstacles": [{
    "id": "footbridge-support-pier", "kind": "pier", "solid": true,
    "shape": {"type": "circle", "center": [302.0, 376.0], "r": 1.2},
    "outline": [[303.2, 376.0], "...closed ring..."],
    "base_elevation": 494.92, "top_elevation": 497.0, "height": 2.08,
    "roughness_n": 0.015,
    "bounding_circle": {"center": [302.0, 376.0], "radius": 1.2},
    "source": "…", "confidence": "medium (position), low (size)" }]}
```

* `shape` is the analytic primitive: `circle {center, r}`, `ellipse {center, rx, ry, angle_deg}`
  (angle counter-clockwise from east), or `polygon {coords}`.
* `outline` is always a closed polygon ring, usable directly for 2-D collision. Extrude it from
  `base_elevation` to `top_elevation` for a 3-D collider.
* `solid: true` means the obstacle is an impermeable wall in the simulation (emergent pier).
  `false` means it only raises the bed and may be overtopped (boulder, sill, riprap island).
* `source` / `confidence` keep the provenance visible for anyone editing the river later.

`features.lv95.geojson` holds `kind` = `water_survey` | `gravel_bar` | `bridge_deck` (with
`deck_elevation_median/min`, useful for clearance and rendering) | `centerline`.

## Manifest (abridged)

```json
{
 "format": "rivergen-river-asset", "format_version": 1,
 "name": "bad-ragaz-rail-a13", "title": "Alpine Rhine, Bad Ragaz – railway bridge to A13 bridge",
 "crs": {"horizontal": "EPSG:2056 (CH1903+/LV95)", "vertical": "LN02 (swisstopo), metres",
         "origin": [2757150.0, 1208400.0]},
 "grid": {"nx": 650, "ny": 850, "cell_size": 1.0, "bounds_lv95": [2757150, 1208400, 2757800, 1209250],
          "layout": "row-major, row 0 = NORTH edge, column 0 = WEST edge, little-endian"},
 "layers":   {"depth": {"file": "physics/depth.f32", "dtype": "float32", "unit": "m", "min": 0, "max": 2.1}, "…": {}},
 "textures": {"flow": {"file": "textures/flow.png", "velocity_scale": 5.0, "speed_std_scale": 1.0}, "…": {}},
 "geometry": {"obstacles": "geometry/obstacles.json", "…": ""},
 "simulation": {"discharge_m3s": 150.0, "simulated_time_s": 1200, "averaging_time_s": 300,
                "discharge_check_m3s": [150.6, 150.9, 150.2], "mass_balance_error": 0.006,
                "max_speed_ms": 4.3, "max_froude": 2.6, "solver": "…"},
 "reconstruction": {"bathymetry": {"reference_discharge": 60.0, "manning_n": 0.032, "…": 0}},
 "assumptions": ["Bed elevation inside the wetted channel is NOT measured …", "…"],
 "sources": {"tiles": {"…": "exact STAC items / URLs"}, "vectors": {}},
 "attribution": "Source: Federal Office of Topography swisstopo …"
}
```

## Versioning

`format_version` is bumped on any breaking change. Loaders must refuse unknown major versions.
Additive changes (new layers, new manifest keys) do not bump the version, so ignore unknown keys.

## Loading example

Reference loader: [`viewer/riverasset.js`](../viewer/riverasset.js) (ES module, no dependencies,
browser and Node).

```js
import { loadRiverAsset } from './riverasset.js';

const river = await loadRiverAsset('/assets/bad-ragaz-rail-a13/');
const s = river.sample(310, 420);            // local metres
// s = { bed, depth, wse, u, v, speed, speed_std, froude, wet, solid, cls }
const drift = [s.u, s.v];                    // e.g. current acting on a floating body
```

A runnable Node example that traces a floating particle through the reach:

```
node examples/load_asset.mjs assets/bad-ragaz-rail-a13
```

Python:

```python
import json, numpy as np
m = json.load(open("assets/bad-ragaz-rail-a13/manifest.json"))
ny, nx = m["grid"]["ny"], m["grid"]["nx"]
u = np.fromfile("assets/bad-ragaz-rail-a13/" + m["layers"]["velocity_u"]["file"], "<f4").reshape(ny, nx)
```
