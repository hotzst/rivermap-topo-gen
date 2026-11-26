"""swisstopo provider for the topo and imagery channels (Switzerland, LV95/LN02)."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from rasterio.enums import Resampling

from .. import swisstopo
from ..config import ROOT, Project, km_tiles
from ..rasterio_utils import to_grid, write_tif
from .files import reproject_features, save_fc


def _tiles(project: Project, spec: dict, key: str, log) -> list[dict]:
    grid = project.model_grid
    assets = swisstopo.latest_tile_assets(spec["collection"], project.wgs84_bbox(margin_m=50),
                                          km_tiles(grid), float(spec["gsd"]))
    files = []
    for _, a in sorted(assets.items()):
        dest = project.raw_dir / spec["collection"] / a["file"]
        log(f"    {key}: {a['file']} ({a['datetime'][:4]})" + ("" if dest.exists() else " – downloading"))
        swisstopo.download(a["href"], dest)
        files.append({**a, "path": str(dest.relative_to(ROOT))})
    return files


def import_topo(project: Project, cfg: dict, out: Path, log=print) -> None:
    grid = project.model_grid
    prov = {"provider": "swisstopo", "grid": grid.to_dict(), "crs": project.crs, "tiles": {}, "vectors": {}}
    for key, rs in (("dem", Resampling.average), ("dsm", Resampling.max)):
        if key not in cfg:
            continue
        files = _tiles(project, cfg[key], key, log)
        prov["tiles"][key] = {"collection": cfg[key]["collection"], "files": files}
        a = to_grid([ROOT / f["path"] for f in files], grid, project.crs, rs)[0]
        write_tif(out / f"{key}.tif", a, grid, project.crs, nodata=np.nan, source=cfg[key]["collection"])
    vb = (grid.xmin - 300, grid.ymin - 300, grid.xmax + 300, grid.ymax + 300)
    for name, spec in (cfg.get("vectors") or {}).items():
        feats = swisstopo.identify(spec["layer"], vb)
        for k, v in (spec.get("where") or {}).items():
            feats = [f for f in feats if f["properties"].get(k) == v]
        raw = project.raw_dir / "vectors" / project.name / f"{name}.geojson"
        swisstopo.save_geojson(feats, raw)
        save_fc(reproject_features(feats, "EPSG:2056", project.crs), out / "vectors" / f"{name}.geojson", project.crs)
        log(f"    vector {name}: {len(feats)} features ({spec['layer']})")
        prov["vectors"][name] = {"layer": spec["layer"], "where": spec.get("where"), "count": len(feats)}
    (out / "provenance.json").write_text(json.dumps(prov, indent=2))


def import_imagery(project: Project, cfg: dict, out: Path, log=print) -> None:
    og = project.ortho_grid
    files = _tiles(project, cfg["ortho"], "ortho", log)
    rgb = to_grid([ROOT / f["path"] for f in files], og, project.crs, Resampling.average, bands=[1, 2, 3], dtype="uint8")
    write_tif(out / "ortho.tif", rgb, og, project.crs, source=cfg["ortho"]["collection"])
    (out / "provenance.json").write_text(json.dumps(
        {"provider": "swisstopo", "grid": og.to_dict(), "crs": project.crs,
         "tiles": {"ortho": {"collection": cfg["ortho"]["collection"], "files": files}}}, indent=2))
