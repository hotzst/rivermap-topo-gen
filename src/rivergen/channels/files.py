"""Generic `files` provider: local GeoTIFF / GeoJSON in any CRS (any country).

Config example (see config/example_files_provider.yaml):

  channels:
    topo:
      provider: files
      dem: data/local/dem/*.tif            # glob; any CRS, reprojected to the project CRS
      dsm: data/local/dsm/*.tif            # optional
      vectors:
        river_centerline: {path: data/local/river.geojson, crs: EPSG:4326}   # required
        bridges:          {path: data/local/bridges.geojson}                 # optional, default CRS EPSG:4326
    imagery:
      provider: files
      ortho: data/local/ortho/*.tif
"""
from __future__ import annotations

import glob
import json
from pathlib import Path

import numpy as np
from pyproj import Transformer
from rasterio.enums import Resampling
from shapely.geometry import mapping, shape
import shapely

from ..config import ROOT, Project
from ..rasterio_utils import to_grid, write_tif


def _glob(pattern: str) -> list[Path]:
    p = sorted(Path(x) for x in glob.glob(str(ROOT / pattern)))
    if not p:
        raise FileNotFoundError(f"no files match {pattern!r} (relative to {ROOT})")
    return p


def reproject_features(feats: list[dict], src_crs: str, dst_crs: str) -> list[dict]:
    if src_crs == dst_crs:
        return feats
    t = Transformer.from_crs(src_crs, dst_crs, always_xy=True)
    def tf(c):
        x, y = t.transform(c[:, 0], c[:, 1])
        return np.column_stack([x, y])

    return [{**f, "geometry": mapping(shapely.transform(shape(f["geometry"]), tf))} for f in feats]


def save_fc(feats: list[dict], path: Path, crs: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "FeatureCollection",
                                "crs": {"type": "name", "properties": {"name": crs}}, "features": feats}))


def import_topo(project: Project, cfg: dict, out: Path, log=print) -> None:
    grid = project.model_grid
    prov = {"provider": "files", "grid": grid.to_dict(), "crs": project.crs, "files": {}}
    for key, rs in (("dem", Resampling.average), ("dsm", Resampling.max)):
        if key not in cfg:
            continue
        paths = _glob(cfg[key])
        a = to_grid(paths, grid, project.crs, rs)[0]
        write_tif(out / f"{key}.tif", a, grid, project.crs, nodata=np.nan)
        prov["files"][key] = [str(p.relative_to(ROOT)) for p in paths]
        log(f"    {key}: {len(paths)} file(s)")
    for name, spec in (cfg.get("vectors") or {}).items():
        spec = {"path": spec} if isinstance(spec, str) else spec
        fc = json.loads((ROOT / spec["path"]).read_text())
        src_crs = spec.get("crs") or (fc.get("crs") or {}).get("properties", {}).get("name") or "EPSG:4326"
        if "urn:ogc:def:crs:" in src_crs:
            src_crs = src_crs.split("crs:")[-1].replace("::", ":")
        feats = [f for f in fc["features"] if all(f["properties"].get(k) == v for k, v in (spec.get("where") or {}).items())]
        save_fc(reproject_features(feats, src_crs, project.crs), out / "vectors" / f"{name}.geojson", project.crs)
        prov["files"][name] = spec["path"]
        log(f"    vector {name}: {len(feats)} features")
    if not (out / "dem.tif").exists() or not (out / "vectors" / "river_centerline.geojson").exists():
        raise ValueError("topo channel must provide `dem` and `vectors.river_centerline`")
    (out / "provenance.json").write_text(json.dumps(prov, indent=2))


def import_imagery(project: Project, cfg: dict, out: Path, log=print) -> None:
    og = project.ortho_grid
    paths = _glob(cfg["ortho"])
    rgb = to_grid(paths, og, project.crs, Resampling.average, bands=[1, 2, 3], dtype="uint8")
    write_tif(out / "ortho.tif", rgb, og, project.crs)
    (out / "provenance.json").write_text(json.dumps(
        {"provider": "files", "grid": og.to_dict(), "crs": project.crs,
         "files": {"ortho": [str(p.relative_to(ROOT)) for p in paths]}}, indent=2))
    log(f"    ortho: {len(paths)} file(s)")
