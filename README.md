# rivermap-topo-gen

Reconstruct a riverbed from Swiss geodata, simulate 2-D shallow-water flow over it, and export a
**static, game-independent river asset**. First target: the Alpine Rhine at Bad Ragaz between the
railway bridge and the A13 bridge.

This repository is only the data-generation side. The kayaking game is a separate future project
and consumes the asset described in [docs/ASSET_FORMAT.md](docs/ASSET_FORMAT.md).

## Quick start

Requires Python ≥ 3.12 and [uv](https://docs.astral.sh/uv/). Internet access to
`data.geo.admin.ch` / `api3.geo.admin.ch` is needed for the first import.

```bash
uv sync
uv run rivergen all        # import → build → simulate → validate → export (≈ 7 min, ~60 MB download)
uv run rivergen serve      # http://127.0.0.1:8000/  – inspect and edit
uv run pytest              # solver verification + asset consistency
node examples/load_asset.mjs assets/bad-ragaz-rail-a13   # consume the asset from another program
```

Stages can be run on their own: `import [--channel topo|imagery|video]`, `build`,
`simulate [--quick]`, `validate`, `export`. Every command accepts `--config config/<reach>.yaml`.
A new reach is a new config file plus a new edits file.

## Three input channels

**Topo** (heightmap and shore heights), **imagery** (orthophoto: first hints on obstacles) and
**video** (first-person footage) are imported through exchangeable providers. They are registered
into one frame and fused into the basis of the flow model. See
[docs/INPUT_CHANNELS.md](docs/INPUT_CHANNELS.md) for the video workflow, and
`config/example_files_provider.yaml` for data from other countries.

## Layout

```
config/bad_ragaz.yaml     reach definition: AOI, CRS, input channels + providers, fusion, simulation
inputs/bad_ragaz/         video channel inputs (videos.json: registration, observations) – versioned
edits/bad_ragaz.json      manual geometry & parameters (obstacles, bathymetry, masks) – versioned
src/rivergen/             pipeline (import, riverbed, obstacles, solver, simulate, export, server)
viewer/                   browser inspection/editing tool + reference asset loader (riverasset.js)
examples/                 using an asset from another application
tests/                    solver verification (analytical solutions), obstacle & asset tests
docs/                     ARCHITECTURE, INPUT_CHANNELS, DATA_SOURCES, ASSET_FORMAT
data/raw/  data/video/  work/  assets/   downloads, footage, generated files (git-ignored)
```

## What is real and what is assumed

| Real (swisstopo data) | Assumed / estimated (editable) |
|---|---|
| terrain, banks, gravel bars (swissALTI3D 0.5 m) | river-bed elevation inside the wetted channel |
| water surface at survey time, incl. block ramp and riffle steps | discharge at survey time (60 m³/s) and scenario discharge (150 m³/s) |
| channel outline, centreline, bridge axes and deck footprints | roughness (Manning n) |
| riprap island + footbridge support, shoal (digitised from SWISSIMAGE) | footbridge support size, shoal height |

**Not included:** piers of the railway and A13 bridges. They are hidden under the decks in every
available dataset. Add them with the viewer (**+ Pier**) once their positions are known (bridge
plans or footage). See [docs/DATA_SOURCES.md](docs/DATA_SOURCES.md).

## Licence and attribution

Code: see `LICENSE`. Data: © swisstopo (swissALTI3D, swissSURFACE3D, SWISSIMAGE, swissTLM3D) and
ASTRA; free geodata, source attribution required. The attribution is written into every asset
manifest.
