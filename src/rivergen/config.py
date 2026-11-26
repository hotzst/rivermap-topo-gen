"""Project configuration and the analysis grid definition."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Grid:
    """Axis-aligned regular grid in a projected CRS (LV95).

    Raster convention (GeoTIFF / image): row 0 is the *northern* edge, column 0 the western edge.
    Cell (r, c) has its centre at (xmin + (c + .5) * res, ymax - (r + .5) * res).
    """

    xmin: float
    ymin: float
    xmax: float
    ymax: float
    res: float

    @property
    def nx(self) -> int:
        return int(round((self.xmax - self.xmin) / self.res))

    @property
    def ny(self) -> int:
        return int(round((self.ymax - self.ymin) / self.res))

    @property
    def shape(self) -> tuple[int, int]:
        return self.ny, self.nx

    def index_of(self, x, y):
        """(row, col) floats of a point (cell centres at integers)."""
        return (self.ymax - y) / self.res - 0.5, (x - self.xmin) / self.res - 0.5

    def transform(self):
        from rasterio.transform import from_origin

        return from_origin(self.xmin, self.ymax, self.res, self.res)

    def cell_centers(self):
        import numpy as np

        xs = self.xmin + (np.arange(self.nx) + 0.5) * self.res
        ys = self.ymax - (np.arange(self.ny) + 0.5) * self.res
        return np.meshgrid(xs, ys)

    def with_res(self, res: float) -> "Grid":
        return Grid(self.xmin, self.ymin, self.xmax, self.ymax, res)

    def to_dict(self) -> dict:
        return {
            "xmin": self.xmin, "ymin": self.ymin, "xmax": self.xmax, "ymax": self.ymax,
            "cell_size": self.res, "nx": self.nx, "ny": self.ny,
        }


@dataclass
class Project:
    path: Path
    cfg: dict

    @classmethod
    def load(cls, path: str | Path) -> "Project":
        path = Path(path).resolve()
        with open(path) as f:
            cfg = yaml.safe_load(f)
        return cls(path, cfg)

    @property
    def name(self) -> str:
        return self.cfg["name"]

    @property
    def grid(self) -> Grid:
        a = self.cfg["aoi"]
        return Grid(a["xmin"], a["ymin"], a["xmax"], a["ymax"], float(self.cfg["resolution"]))

    @property
    def crs(self) -> str:
        return self.cfg.get("crs", "EPSG:2056")

    @property
    def model_grid(self) -> Grid:
        """AOI expanded by the simulation boundary buffer. Reconstruction and simulation run on this
        grid; the exported asset is cropped back to the AOI so boundary effects never reach it."""
        g = self.grid
        b = float(self.cfg.get("simulation", {}).get("boundary_buffer", 0.0))
        b = round(b / g.res) * g.res
        return Grid(g.xmin - b, g.ymin - b, g.xmax + b, g.ymax + b, g.res)

    def aoi_window(self) -> tuple[slice, slice]:
        """(rows, cols) slices of the AOI inside the model grid."""
        m, g = self.model_grid, self.grid
        r0 = int(round((m.ymax - g.ymax) / g.res))
        c0 = int(round((g.xmin - m.xmin) / g.res))
        return slice(r0, r0 + g.ny), slice(c0, c0 + g.nx)

    @property
    def ortho_grid(self) -> Grid:
        return self.model_grid.with_res(float(self.cfg.get("ortho_resolution", 0.25)))

    def channel_cfg(self, name: str) -> dict:
        return (self.cfg.get("channels") or {}).get(name) or {}

    # Directory layout -------------------------------------------------------------------
    @property
    def raw_dir(self) -> Path:  # untouched downloads, shared between projects
        return ROOT / "data" / "raw"

    @property
    def source_dir(self) -> Path:  # source data clipped/resampled to the AOI (read-only input)
        return ROOT / "work" / self.name / "source"

    @property
    def evidence_dir(self) -> Path:  # per-channel evidence + fusion results
        return ROOT / "work" / self.name / "evidence"

    @property
    def video_manifest_path(self) -> Path:
        return ROOT / self.channel_cfg("video").get("manifest", f"inputs/{self.name}/videos.json")

    def load_videos(self) -> dict:
        p = self.video_manifest_path
        if not p.exists():
            return {"version": 1, "videos": []}
        return json.loads(p.read_text())

    def save_videos(self, data: dict) -> None:
        p = self.video_manifest_path
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        tmp.replace(p)

    @property
    def model_dir(self) -> Path:  # reconstructed riverbed (source + edits)
        return ROOT / "work" / self.name / "model"

    @property
    def sim_dir(self) -> Path:
        return ROOT / "work" / self.name / "sim"

    @property
    def asset_dir(self) -> Path:
        return ROOT / "assets" / self.name

    @property
    def edits_path(self) -> Path:
        return ROOT / self.cfg["edits"]

    def load_edits(self) -> dict:
        with open(self.edits_path) as f:
            return json.load(f)

    def save_edits(self, edits: dict) -> None:
        tmp = self.edits_path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(edits, f, indent=2)
            f.write("\n")
        tmp.replace(self.edits_path)

    def wgs84_bbox(self, margin_m: float = 0.0) -> tuple[float, float, float, float]:
        from pyproj import Transformer

        t = Transformer.from_crs(self.crs, "EPSG:4326", always_xy=True)
        g = self.model_grid
        xs = [g.xmin - margin_m, g.xmax + margin_m]
        ys = [g.ymin - margin_m, g.ymax + margin_m]
        pts = [t.transform(x, y) for x in xs for y in ys]
        return (min(p[0] for p in pts), min(p[1] for p in pts),
                max(p[0] for p in pts), max(p[1] for p in pts))


def km_tiles(grid: Grid) -> list[tuple[int, int]]:
    """swisstopo 1 km tile ids (lower-left corner in km) touching the grid."""
    out = []
    for e in range(math.floor(grid.xmin / 1000), math.ceil(grid.xmax / 1000)):
        for n in range(math.floor(grid.ymin / 1000), math.ceil(grid.ymax / 1000)):
            out.append((e, n))
    return out
