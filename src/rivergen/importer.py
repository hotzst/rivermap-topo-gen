"""Stage A – import all input channels (topo, imagery, video) through their providers.

Outputs: work/<name>/source/{topo,imagery,video}/ – read-only for every later stage.
See rivergen.channels for the per-channel contract.
"""
from __future__ import annotations

from .channels import import_channels
from .config import Project
from .rasterio_utils import read_tif, write_tif  # noqa: F401  (re-exported for convenience)


def import_sources(project: Project, log=print, only=None) -> None:
    import_channels(project, log, only=only)
    log(f"  source data in {project.source_dir}")
