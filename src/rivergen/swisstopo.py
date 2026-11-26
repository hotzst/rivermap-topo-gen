"""Access to swisstopo open data.

* Raster tiles (swissALTI3D, swissSURFACE3D raster, SWISSIMAGE) come from the federal STAC API
  https://data.geo.admin.ch/api/stac/v0.9 as 1 km x 1 km Cloud-Optimised GeoTIFFs in LV95.
* Vector features (swissTLM3D river network, railways, ASTRA national roads, ...) come from the
  geo.admin.ch REST "identify" service, returned as GeoJSON in LV95.

Everything downloaded is cached unmodified in data/raw/. If the machine has no internet access,
place the tiles there by hand (see docs/DATA_SOURCES.md for the exact file names).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import requests

STAC = "https://data.geo.admin.ch/api/stac/v0.9"
IDENTIFY = "https://api3.geo.admin.ch/rest/services/api/MapServer/identify"
UA = {"User-Agent": "rivergen/0.1 (river reconstruction prototype)"}

_TILE_RE = re.compile(r"_(\d{4})-(\d{4})")


def stac_items(collection: str, bbox_wgs84) -> list[dict]:
    items, url = [], f"{STAC}/collections/{collection}/items"
    params = {"bbox": ",".join(f"{v:.6f}" for v in bbox_wgs84), "limit": 100}
    while url:
        r = requests.get(url, params=params, headers=UA, timeout=60)
        r.raise_for_status()
        d = r.json()
        items += d.get("features", [])
        url = next((l["href"] for l in d.get("links", []) if l.get("rel") == "next"), None)
        params = None
    return items


def latest_tile_assets(collection: str, bbox_wgs84, tiles: list[tuple[int, int]], gsd: float) -> dict:
    """For every requested 1 km tile pick the newest acquisition and its GeoTIFF asset of `gsd`."""
    wanted = {f"{e}-{n}" for e, n in tiles}
    best: dict[str, tuple[str, dict]] = {}
    for it in stac_items(collection, bbox_wgs84):
        m = _TILE_RE.search(it["id"])
        if not m or f"{m.group(1)}-{m.group(2)}" not in wanted:
            continue
        key = f"{m.group(1)}-{m.group(2)}"
        dt = it["properties"].get("datetime") or ""
        for name, a in it["assets"].items():
            if name.endswith(".tif") and abs(float(a.get("eo:gsd", -1)) - gsd) < 1e-6:
                if key not in best or dt > best[key][0]:
                    best[key] = (dt, {"href": a["href"], "item": it["id"], "datetime": dt,
                                      "file": name, "gsd": gsd})
    missing = wanted - best.keys()
    if missing:
        raise RuntimeError(f"{collection}: no {gsd} m tile found for {sorted(missing)}")
    return {k: v for k, (_, v) in best.items()}


def download(url: str, dest: Path) -> Path:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with requests.get(url, headers=UA, stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    tmp.replace(dest)
    return dest


def identify(layer: str, bbox_lv95: tuple[float, float, float, float]) -> list[dict]:
    """All features of a geo.admin layer intersecting bbox, as GeoJSON features (LV95)."""
    b = ",".join(str(v) for v in bbox_lv95)
    out, offset = [], 0
    while True:
        params = dict(geometryType="esriGeometryEnvelope", geometry=b, imageDisplay="1000,1000,96",
                      mapExtent=b, tolerance=0, layers=f"all:{layer}", sr=2056,
                      returnGeometry="true", geometryFormat="geojson", limit=200, offset=offset)
        r = requests.get(IDENTIFY, params=params, headers=UA, timeout=120)
        r.raise_for_status()
        res = r.json().get("results", [])
        out += res
        if len(res) < 200:
            break
        offset += 200
    feats = []
    for f in out:
        feats.append({"type": "Feature", "id": f.get("featureId"),
                      "properties": {**f.get("properties", {}), "_layer": layer},
                      "geometry": f["geometry"]})
    return feats


def save_geojson(features: list[dict], path: Path, crs: str = "EPSG:2056") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fc = {"type": "FeatureCollection",
          "crs": {"type": "name", "properties": {"name": f"urn:ogc:def:crs:{crs.replace(':', '::')}"}},
          "features": features}
    path.write_text(json.dumps(fc))
