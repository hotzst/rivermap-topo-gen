"""Mechanics tests for the input channels and fusion, using synthetic inputs only."""
import json
import shutil
import subprocess

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import LineString, Point, mapping, box

from rivergen import fusion
from rivergen.channels import video
from rivergen.config import ROOT, Project

TMP = ROOT / "work" / "_test"


@pytest.fixture(autouse=True, scope="module")
def tmpdir_in_project():
    TMP.mkdir(parents=True, exist_ok=True)
    yield
    shutil.rmtree(TMP, ignore_errors=True)


def test_bridge_pass_detection_on_brightness_profile():
    b = np.full(240, 200.0)  # 60 s at 4 fps
    b[40:46] = 60   # 1.5 s dark at t=10.6 s
    b[160:170] = 50  # 2.5 s dark at t=41.1 s
    b[100:200:7] -= 15  # flicker that must be ignored
    sug = video.suggest_landmark_passes(b, fps=4.0)
    assert [round(s["t"]) for s in sug] == [11, 41]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_video_probe_and_sky_brightness_on_generated_clip():
    path = TMP / "synthetic.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=gray:s=160x90:d=12:r=10,format=gray,geq=lum='if(between(T,4,5)+between(T,8,9),20,220)'",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    pr = video.probe(path)
    assert abs(pr["duration_s"] - 12) < 0.3 and pr["width"] == 160
    sug = video.suggest_landmark_passes(video.sky_brightness(path))
    assert [round(s["t"]) for s in sug] == [5, 9] or [round(s["t"] * 2) / 2 for s in sug] == [4.5, 8.5]


def test_landmark_registration_places_boat_along_centerline():
    line = LineString([(0, 0), (0, 1000)])
    landmarks = {"a": {"station": 200.0}, "b": {"station": 500.0}}
    v = {"id": "v", "registration": {"landmarks": [{"landmark": "a", "t": 10}, {"landmark": "b", "t": 110}]}}
    tr, msgs = video.register(v, landmarks, line, "EPSG:2056")
    assert not msgs
    assert tr.at(60) == pytest.approx((0, 350))     # halfway in time = halfway in station
    assert tr.at(0) == pytest.approx((0, 170))      # extrapolated with the first segment speed (3 m/s)
    bad = {"id": "v", "registration": {"landmarks": [{"landmark": "b", "t": 10}, {"landmark": "a", "t": 110}]}}
    assert video.register(bad, landmarks, line, "EPSG:2056")[0] is None  # upstream travel is rejected


def _ev(ch, kind, typ, x, y, conf, unc, **p):
    return {"type": "Feature", "id": f"{ch}:{typ}:{x}", "geometry": mapping(Point(x, y)),
            "properties": {"channel": ch, "kind": kind, "type": typ, "confidence": conf, "uncertainty_m": unc, **p}}


def test_fusion_statuses():
    topo_island = {"type": "Feature", "id": "topo:emergent:1", "geometry": mapping(box(95, 95, 105, 105)),
                   "properties": {"channel": "topo", "kind": "object", "type": "emergent_object", "confidence": 0.7,
                                  "uncertainty_m": 1, "area_m2": 100, "top_elevation": 12.0}}
    ev = [
        topo_island,
        _ev("video", "object", "pier", 103, 104, 0.6, 15, radius=1.5),         # corroborates the island -> auto
        _ev("video", "object", "boulder", 400, 400, 0.6, 15),                  # video only -> suggested
        _ev("imagery", "hydraulic_feature", "whitewater", 700, 700, 0.6, 3),   # imagery only -> hint
        _ev("imagery", "hydraulic_feature", "whitewater", 900, 900, 0.6, 3),   # + video hole -> suggested boulder
        _ev("video", "hydraulic_feature", "hole", 905, 903, 0.6, 15),
        _ev("video", "object", "boulder", 1200, 1200, 0.9, 5),                 # explained by manual edit
        _ev("video", "object", "pier", 1500, 1500, 0.9, 5),                    # rejected by the user
    ]
    edits = {"obstacles": [{"id": "rock", "shape": {"type": "circle", "center": [1201, 1199], "r": 2}}],
             "rejected_candidates": ["cand-1500-1500"]}
    c = {x["position"][0] // 100: x for x in fusion.fuse(ev, edits, {"cluster_radius": 10,
                                                                      "auto_accept": {"min_channels": 2, "min_confidence": 0.75}})}
    assert c[1]["status"] == "auto" and set(c[1]["channels"]) == {"topo", "video"}
    assert c[1]["kind"] == "pier" and c[1]["obstacle"]["shape"]["type"] == "polygon"  # geometry from topo
    assert c[4]["status"] == "suggested"
    assert c[7]["status"] == "hint" and "obstacle" not in c[7]
    assert c[9]["status"] == "suggested" and c[9]["kind"] == "boulder"
    assert c[12]["status"] == "modelled" and c[12]["explained_by"] == ["rock"]
    assert c[15]["status"] == "rejected"


def test_files_provider_reprojects_foreign_crs_inputs():
    from rivergen.channels.files import import_topo

    # a 200 m x 200 m DEM in UTM 32N (as e.g. Austrian/German data), sloping eastwards
    d = TMP / "foreign"
    d.mkdir(exist_ok=True)
    from pyproj import Transformer

    to_utm = Transformer.from_crs("EPSG:2056", "EPSG:32632", always_xy=True)
    x0, y0 = to_utm.transform(2600000, 1200000)
    a = np.tile(np.arange(400, dtype=np.float32) * 0.01, (400, 1))
    with rasterio.open(d / "dem.tif", "w", driver="GTiff", width=400, height=400, count=1, dtype="float32",
                       crs="EPSG:32632", transform=from_origin(x0 - 100, y0 + 300, 1.0, 1.0)) as dst:
        dst.write(a, 1)
    to_wgs = Transformer.from_crs("EPSG:2056", "EPSG:4326", always_xy=True)
    river = LineString([to_wgs.transform(2600050, 1200000), to_wgs.transform(2600050, 1200100)])
    (d / "river.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {}, "geometry": mapping(river)}]}))
    proj = Project(ROOT / "config" / "x.yaml", {
        "name": "_test", "crs": "EPSG:2056", "aoi": {"xmin": 2600000, "ymin": 1200000, "xmax": 2600100, "ymax": 1200100},
        "resolution": 2.0, "simulation": {"boundary_buffer": 0}})
    out = TMP / "out"
    import_topo(proj, {"dem": "work/_test/foreign/dem.tif",
                       "vectors": {"river_centerline": {"path": "work/_test/foreign/river.geojson"}}}, out, log=lambda *_: None)
    with rasterio.open(out / "dem.tif") as src:
        assert src.crs.to_string() == "EPSG:2056" and src.shape == (50, 50)
        z = src.read(1)
    assert np.isfinite(z).all() and np.all(np.diff(z.mean(axis=0)) > 0)  # still slopes eastwards
    fc = json.loads((out / "vectors" / "river_centerline.geojson").read_text())
    x, y = fc["features"][0]["geometry"]["coordinates"][0]
    assert x == pytest.approx(2600050, abs=0.01) and y == pytest.approx(1200000, abs=0.01)
