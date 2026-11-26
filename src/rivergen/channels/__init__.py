"""Input channels.

The pipeline has three independent input channels. Each one is delivered by a *provider*, so the
same pipeline runs on data from any country as long as a provider can produce the channel contract:

  topo     work/<name>/source/topo/     dem.tif (required), dsm.tif (optional),
                                         vectors/river_centerline.geojson (required),
                                         vectors/<other>.geojson (bridge axes etc., optional)
  imagery  work/<name>/source/imagery/  ortho.tif (RGB, uint8)
  video    work/<name>/source/video/    per video: probe.json, brightness.npy, track.geojson, ...

All rasters are resampled onto the project's model grid in the project CRS, and all vectors are
reprojected into the project CRS. Every provider writes provenance.json.

Providers:  swisstopo (topo, imagery) | files (topo, imagery, video)
"""
from __future__ import annotations

from ..config import Project

TOPO, IMAGERY, VIDEO = "topo", "imagery", "video"
CHANNELS = (TOPO, IMAGERY, VIDEO)


def channel_dir(project: Project, channel: str):
    return project.source_dir / channel


def get_provider(channel: str, name: str):
    from . import files, swisstopo_provider, video

    table = {
        (TOPO, "swisstopo"): swisstopo_provider.import_topo,
        (IMAGERY, "swisstopo"): swisstopo_provider.import_imagery,
        (TOPO, "files"): files.import_topo,
        (IMAGERY, "files"): files.import_imagery,
        (VIDEO, "files"): video.import_video,
    }
    try:
        return table[(channel, name)]
    except KeyError:
        raise ValueError(f"no provider {name!r} for channel {channel!r}") from None


def import_channels(project: Project, log=print, only=None) -> None:
    for ch in CHANNELS:
        if only and ch not in only:
            continue
        cfg = project.channel_cfg(ch)
        if not cfg:
            log(f"  channel {ch}: not configured – skipped")
            continue
        log(f"  channel {ch} (provider {cfg.get('provider')})")
        get_provider(ch, cfg.get("provider", "files"))(project, cfg, channel_dir(project, ch), log)
