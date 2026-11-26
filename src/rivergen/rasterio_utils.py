"""Raster helpers shared by all channel providers: mosaic + reproject onto the project grid."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT

from .config import Grid


def to_grid(paths: list[Path], grid: Grid, dst_crs: str, resampling: Resampling, bands=None,
            dtype="float32") -> np.ndarray:
    """Reproject and mosaic any number of rasters (any CRS) onto `grid`. Later files win on overlap."""
    nodata_out = np.nan if dtype == "float32" else 0
    out = None
    for p in paths:
        with rasterio.open(p) as src:
            b = bands or list(range(1, src.count + 1))
            if out is None:
                out = np.full((len(b), grid.ny, grid.nx), nodata_out, dtype=dtype)
            with WarpedVRT(src, crs=dst_crs, transform=grid.transform(), width=grid.nx, height=grid.ny,
                           resampling=resampling, src_nodata=src.nodata,
                           nodata=nodata_out if dtype == "float32" else 0) as vrt:
                a = vrt.read(b, out_dtype=dtype, masked=True)
            valid = ~np.ma.getmaskarray(a)
            out[valid] = a.data[valid]
    if out is None:
        raise ValueError("no rasters given")
    return out


def write_tif(path: Path, data: np.ndarray, grid: Grid, crs: str, nodata=None, **tags) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if data.ndim == 2:
        data = data[None]
    profile = dict(driver="GTiff", width=grid.nx, height=grid.ny, count=data.shape[0], dtype=data.dtype,
                   crs=crs, transform=grid.transform(), compress="deflate", nodata=nodata)
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(data)
        if tags:
            dst.update_tags(**{k: str(v) for k, v in tags.items()})


def read_tif(path: Path) -> np.ndarray:
    with rasterio.open(path) as src:
        a = src.read()
    return a[0] if a.shape[0] == 1 else a
