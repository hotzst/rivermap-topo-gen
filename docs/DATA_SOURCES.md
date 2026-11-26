# Data sources, availability and licensing

All coordinates are **LV95 (EPSG:2056)**, heights **LN02** (swisstopo's national standard).
The pipeline never alters downloaded files; they are cached under `data/raw/` and clipped copies are
written to `work/<name>/source/`.

## What is used

| Dataset | Provider / access | Resolution | Used for | Licence |
|---|---|---|---|---|
| **swissALTI3D** (DTM) | swisstopo STAC `ch.swisstopo.swissalti3d`, 1 km COG tiles | 0.5 m (also 2 m) | terrain, banks, gravel bars, **survey water surface** | swisstopo free geodata (OGD), attribution required |
| **swissSURFACE3D raster** (DSM) | STAC `ch.swisstopo.swisssurface3d-raster` | 0.5 m | bridge decks (DSM − DTM), vegetation filter | same |
| **SWISSIMAGE 10 cm** | STAC `ch.swisstopo.swissimage-dop10` | 0.1 m (also 2 m) | water/gravel classification, digitising obstacles, viewer base map, game texture | same |
| **swissTLM3D** river network | geo.admin `identify` on `ch.swisstopo.swisstlm3d-gewaessernetz` (filter `gwl_nr = CH0000010000`, the Rhine) | vector | channel centreline, flow direction, stationing | same |
| **swissTLM3D** railways, roads | `ch.swisstopo.swisstlm3d-eisenbahnnetz`, `…-strassen` | vector | bridge axes | same |
| **ASTRA national road axes** | `ch.astra.nationalstrassenachsen` | vector | A13 bridge axis | federal OGD, attribution required |

Attribution string (also written into every asset manifest):
*"Source: Federal Office of Topography swisstopo (swissALTI3D, swissSURFACE3D, SWISSIMAGE,
swissTLM3D); ASTRA national road axes."*

Since March 2021 swisstopo's geodata are free to use, including commercially, provided the source is
cited ("Terms of use for free geodata and geoservices of swisstopo"). Re-check the current terms before
shipping assets in a commercial product.

### Tiles actually used for `bad-ragaz-rail-a13`

The importer picks the **newest** acquisition per 1 km tile and records exact URLs in
`work/<name>/source/provenance.json` (and the asset manifest):

| Layer | Tiles | Vintage |
|---|---|---|
| swissALTI3D 0.5 m | 2757-1208, 2757-1209 | 2026 release |
| swissSURFACE3D 0.5 m | 2757-1208, 2757-1209 | 2024 |
| SWISSIMAGE 0.1 m | 2757-1208, 2757-1209 | 2025 |

**Mixed epochs matter:** the DSM and DTM come from different flights, so over water their difference
reflects *different water levels* (about 1 m here). The pipeline only trusts DSM − DTM for objects
taller than 2.5–3 m (bridge decks, trees). The STAC "year" of swissALTI3D is the product release; the
actual lidar flight date is in swisstopo's metadata and may be older.

### Locating the reach (derived, not hand-picked)

Both bridges were located by intersecting transport axes with the swissTLM3D Rhine centreline:

| Structure | Source | Crossing (LV95) |
|---|---|---|
| Railway bridge (Sargans–Landquart, 2 tracks) | swissTLM3D railway axes | E 2 757 488, N 1 208 676 |
| A13 bridge (both carriageways) | ASTRA national road axes (N13) | E 2 757 426, N 1 209 024 |
| Footbridge between them | visible in SWISSIMAGE / DSM | ≈ N 1 208 775 |

The AOI `2757150–2757800 / 1208400–1209250` adds about 250 m upstream and 225 m downstream so that
the inflow and outflow boundaries are away from the features of interest.

## What the data tells us (and what it does not)

* **The DTM is not the river bed.** Over water, lidar returns from the water surface (or nothing, and
  the gap is interpolated). Inside the wetted channel swissALTI3D is therefore the *water surface at
  survey time*. The pipeline uses it as such. It shows a clear 1 m step at a block ramp just upstream
  of the railway bridge and about 1.5 m of drop over the riffle below the A13. Both are confirmed by
  whitewater in SWISSIMAGE.
* **No river bathymetry is available from swisstopo.** swissBATHY3D covers lakes only. The bed is
  estimated (see ARCHITECTURE.md §B) and is the largest uncertainty in the model.
* **Under bridge decks** the DTM is interpolated by swisstopo and contains artefacts. The pipeline
  re-interpolates it from the surrounding terrain.
* **Bridge piers of the railway and A13 bridges are not observable**: they are hidden under the decks
  in the orthophoto and absent from the DTM. *They are therefore not in the model.* Only obstacles
  visible in the data were added (see `edits/bad_ragaz.json`, each with `source` and `confidence`):
  * the riprap island carrying the footbridge's intermediate support (SWISSIMAGE + DTM, top ≈ 495.2 m),
  * the footbridge support itself (position from the deck and island intersection; size assumed),
  * a submerged shoal or boulder north of it (position from SWISSIMAGE; submergence assumed).
* **Discharge.** BAFU's federal gauging network has no station on the Rhine at Bad Ragaz. Within
  about 10 km the geo.admin layer `ch.bafu.hydrologie-hydromessstationen` returns only *Landquart –
  Felsenbach* (2150, a tributary) and *Seez – Mels* (2426). Rhine gauges exist upstream (Domat/Ems)
  and downstream (Diepoldsau); check numbers and data on hydrodaten.admin.ch. Bad Ragaz flow ≈
  Rhine upstream + Landquart (+ minor tributaries). The simulated 150 m³/s and the assumed 60 m³/s at
  survey time are **scenario values**.

## Missing data and how to import it

| Missing | Where to get it | How to bring it in |
|---|---|---|
| River bathymetry (cross-sections, echo-sounding) | Cantonal river engineering (SG / GR), the Rhine regulation bodies, BAFU cross-section surveys, own ADCP/GNSS survey | Short term: `bed_patches` polygons (`set` / `offset` / `min` / `max`) in the edits file. Next step: a `bathymetry.method: "points"` importer that interpolates surveyed points along the centreline stationing. |
| Rail / A13 pier positions and sizes | **video channel** (observations of type `pier`, see INPUT_CHANNELS.md), SBB / ASTRA structure drawings, site measurement | Viewer → Video channel → observation, or **+ Pier** / `edits/bad_ragaz.json` |
| Boulders not visible from the air | footage, site visit at low water | Viewer → **+ Boulder** / **+ Polygon** |
| Discharge time series | hydrodaten.admin.ch (BAFU), cantonal gauges | `simulation.discharge` in the edits file (or viewer field) |
| Water-level marks for calibration | footage with visible references, gauge readings | compare with the `wse` layer, adjust `bathymetry.manning_n` / `depth_scale` |

## Offline use

If the machine cannot reach `data.geo.admin.ch` / `api3.geo.admin.ch`, place these files manually
(downloadable from the swisstopo product pages for the same tile ids) and re-run `rivergen import`.
Cached files are reused and never re-downloaded:

```
data/raw/ch.swisstopo.swissalti3d/swissalti3d_<year>_2757-1208_0.5_2056_5728.tif   (and 2757-1209)
data/raw/ch.swisstopo.swisssurface3d-raster/swisssurface3d-raster_<year>_2757-120{8,9}_0.5_2056_5728.tif
data/raw/ch.swisstopo.swissimage-dop10/swissimage-dop10_<year>_2757-120{8,9}_0.1_2056.tif
data/raw/vectors/<name>/{river_centerline,railways,national_roads,roads}.geojson   (LV95 GeoJSON)
```

The vector files can be exported from the national swissTLM3D GeoPackage (STAC collection
`ch.swisstopo.swisstlm3d`) with any GIS. Filter the river network on `GWL_NR = 'CH0000010000'`.
(Offline mode needs the STAC listing to choose file names. Simplest is to run `import` once with a
connection, then work offline.)

Alternatively, switch the channels to the `files` provider (`config/example_files_provider.yaml`).
It reads local GeoTIFF / GeoJSON in any CRS and needs no network at all.
