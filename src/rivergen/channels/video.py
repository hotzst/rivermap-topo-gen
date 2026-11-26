"""Video channel: first-person footage of the reach.

Inputs (inputs/<reach>/videos.json, edited in the viewer):

  {"version": 1, "videos": [{
     "id": "run-1", "file": "data/video/run-1.mp4",          # large media stays out of git
     "discharge_m3s": null,                                  # discharge on the day, if known
     "telemetry": {"gpx": "data/video/run-1.gpx", "time_offset_s": 0.0},   # optional GPS track
     "registration": {"landmarks": [{"landmark": "bridge-railways", "t": 41.2}, ...]},
     "drift_segments": [[t0, t1], ...],                      # not paddling: boat speed ~ surface speed
     "observations": [{"id": "obs-1", "t": 63.0, "type": "pier", "position": [E, N] | null,
                       "radius": 1.5, "confidence": 0.8, "note": ""}]}]}

Matching to the other channels
  * time -> position: either a GPS track (GPX, e.g. exported from GoPro/DJI telemetry), or the
    moments the boat passes landmarks that are known from the topo channel (bridge decks crossing the
    river). Between landmarks the boat is assumed to move along the river centreline at constant
    speed. `suggest_landmark_passes` proposes candidate times automatically from the video itself
    (the sky region goes dark while passing under a deck).
  * observations without an explicit map position are placed at the registered boat position, with
    a correspondingly larger positional uncertainty.

Outputs: work/<name>/source/video/<id>/probe.json, brightness.npy (sky brightness profile),
         suggestions.json; evidence/video.geojson + evidence/video_tracks.geojson (after registration).
"""
from __future__ import annotations

import json
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import numpy as np
from pyproj import Transformer
from shapely.geometry import LineString, Point, mapping

from ..config import ROOT, Project

OBJECT_TYPES = {"pier", "boulder", "rock", "obstacle"}
HYDRAULIC_TYPES = {"wave", "hole", "whitewater", "pillow", "eddy", "eddy_line", "boil"}
SAMPLE_FPS = 4.0


# --------------------------------------------------------------------------- ingest
def probe(path: Path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                        str(path)], capture_output=True, text=True, check=True)
    d = json.loads(r.stdout)
    v = next(s for s in d["streams"] if s.get("codec_type") == "video")
    num, den = (v.get("avg_frame_rate") or "0/1").split("/")
    tags = {**(d.get("format", {}).get("tags") or {}), **(v.get("tags") or {})}
    return {"duration_s": float(d["format"]["duration"]), "fps": float(num) / float(den or 1),
            "width": v["width"], "height": v["height"], "codec": v.get("codec_name"),
            "creation_time": tags.get("creation_time"),
            "data_streams": [s.get("codec_tag_string") for s in d["streams"] if s.get("codec_type") == "data"]}


def sky_brightness(path: Path, fps: float = SAMPLE_FPS) -> np.ndarray:
    """Mean brightness of the upper third of the frame, sampled at `fps` (0..255)."""
    w, h = 32, 18
    cmd = ["ffmpeg", "-v", "error", "-i", str(path), "-vf", f"fps={fps},scale={w}:{h},format=gray",
           "-f", "rawvideo", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    frames = np.frombuffer(raw, np.uint8).reshape(-1, h, w)
    return frames[:, : h // 3, :].mean(axis=(1, 2)).astype(np.float32)


def suggest_landmark_passes(brightness: np.ndarray, fps: float = SAMPLE_FPS, min_drop: float = 0.35,
                            max_len_s: float = 8.0) -> list[dict]:
    """Short, strong darkenings of the sky region = passing under a bridge deck (suggestions only)."""
    from scipy.ndimage import median_filter

    if brightness.size < 5:
        return []
    k = max(3, int(fps * 20) | 1)
    base = median_filter(brightness, size=k, mode="nearest")
    rel = 1.0 - brightness / np.maximum(base, 1.0)
    dark = rel > min_drop
    out, i = [], 0
    while i < len(dark):
        if dark[i]:
            j = i
            while j < len(dark) and dark[j]:
                j += 1
            dur = (j - i) / fps
            if dur <= max_len_s:
                mid = (i + j - 1) / 2 / fps
                out.append({"t": round(mid, 2), "duration_s": round(dur, 2),
                            "darkening": round(float(rel[i:j].max()), 2)})
            i = j
        else:
            i += 1
    return out


def read_gpx(path: Path, crs: str) -> list[tuple[float, float, float]]:
    """GPX track points -> [(unix_time, x, y)] in the project CRS."""
    t = Transformer.from_crs("EPSG:4326", crs, always_xy=True)
    root = ET.parse(path).getroot()
    pts = []
    for el in root.iter():
        if el.tag.endswith("trkpt"):
            tm = next((c.text for c in el if c.tag.endswith("time")), None)
            if tm is None:
                continue
            ts = datetime.fromisoformat(tm.replace("Z", "+00:00")).timestamp()
            x, y = t.transform(float(el.get("lon")), float(el.get("lat")))
            pts.append((ts, x, y))
    return sorted(pts)


def import_video(project: Project, cfg: dict, out: Path, log=print) -> None:
    videos = project.load_videos()["videos"]
    if not videos:
        log(f"    no videos registered yet ({project.video_manifest_path.relative_to(ROOT)})")
    for v in videos:
        path = ROOT / v["file"]
        d = out / v["id"]
        d.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            log(f"    video {v['id']}: file {v['file']} not found – skipped")
            continue
        pr = probe(path)
        (d / "probe.json").write_text(json.dumps(pr, indent=2))
        b = sky_brightness(path)
        np.save(d / "brightness.npy", b)
        sug = suggest_landmark_passes(b)
        (d / "suggestions.json").write_text(json.dumps({"sample_fps": SAMPLE_FPS, "passes": sug}, indent=2))
        log(f"    video {v['id']}: {pr['duration_s']:.0f} s, {pr['width']}x{pr['height']} @ {pr['fps']:.1f} fps, "
            f"{len(sug)} possible bridge passes detected")


# --------------------------------------------------------------------------- registration
class Track:
    """time [s, video clock] -> position in the project CRS."""

    def __init__(self, t, x, y, method: str, line: LineString | None = None):
        self.t, self.x, self.y, self.method, self.line = np.asarray(t), np.asarray(x), np.asarray(y), method, line

    def at(self, t: float) -> tuple[float, float]:
        return float(np.interp(t, self.t, self.x)), float(np.interp(t, self.t, self.y))

    def covers(self, t: float) -> bool:
        return self.t[0] <= t <= self.t[-1]


def register(video: dict, landmarks: dict, centerline: LineString, crs: str) -> tuple[Track | None, list[str]]:
    """Build the time->position mapping of one video. Returns (track, messages)."""
    msgs = []
    tel = video.get("telemetry") or {}
    if tel.get("gpx") and (ROOT / tel["gpx"]).exists():
        pts = read_gpx(ROOT / tel["gpx"], crs)
        if len(pts) >= 2:
            t0 = video.get("start_unix") or pts[0][0]
            ts = np.array([p[0] - t0 + float(tel.get("time_offset_s", 0.0)) for p in pts])
            return Track(ts, [p[1] for p in pts], [p[2] for p in pts], "gps"), msgs
        msgs.append("GPX has fewer than 2 timed points – falling back to landmarks")
    passes = []
    for lm in (video.get("registration") or {}).get("landmarks", []):
        L = landmarks.get(lm["landmark"])
        if L is None:
            msgs.append(f"unknown landmark {lm['landmark']!r}")
            continue
        passes.append((float(lm["t"]), float(L["station"])))
    passes.sort()
    if len(passes) < 2:
        msgs.append("needs at least 2 landmark passes (or a GPX track) to register")
        return None, msgs
    ts, ss = np.array([p[0] for p in passes]), np.array([p[1] for p in passes])
    if np.any(np.diff(ss) <= 0):
        msgs.append("landmark order contradicts the flow direction (station must increase with time)")
        return None, msgs
    # extrapolate 30 s beyond the first/last landmark with the adjacent segment speed
    v0 = (ss[1] - ss[0]) / (ts[1] - ts[0])
    v1 = (ss[-1] - ss[-2]) / (ts[-1] - ts[-2])
    tt = np.concatenate([[ts[0] - 30], ts, [ts[-1] + 30]])
    st = np.clip(np.concatenate([[ss[0] - 30 * v0], ss, [ss[-1] + 30 * v1]]), 0, centerline.length)
    dense = np.arange(tt[0], tt[-1] + 0.5, 0.5)
    sd = np.interp(dense, tt, st)
    pts = [centerline.interpolate(s) for s in sd]
    return Track(dense, [p.x for p in pts], [p.y for p in pts], "landmarks", centerline), msgs


def video_evidence(project: Project, landmarks: dict, centerline: LineString, log=print):
    """Evidence features + segment speeds from all registered videos."""
    feats, tracks, segments = [], [], []
    for v in project.load_videos()["videos"]:
        track, msgs = register(v, landmarks, centerline, project.crs)
        for m in msgs:
            log(f"    video {v['id']}: {m}")
        if track is not None:
            tracks.append({"type": "Feature", "properties": {"video": v["id"], "method": track.method,
                                                              "t": [round(x, 2) for x in track.t[::4]]},
                           "geometry": mapping(LineString(list(zip(track.x[::4], track.y[::4]))))})
        for o in v.get("observations", []):
            pos, unc = o.get("position"), 5.0
            if pos is None:
                if track is None or not track.covers(o["t"]):
                    log(f"    video {v['id']}: observation {o.get('id')} has no position and the video is not registered")
                    continue
                pos, unc = list(track.at(o["t"])), (15.0 if track.method == "landmarks" else 8.0)
            typ = o.get("type", "other")
            kind = "object" if typ in OBJECT_TYPES else "hydraulic_feature" if typ in HYDRAULIC_TYPES else "other"
            feats.append({"type": "Feature", "id": f"video:{v['id']}:{o.get('id')}",
                          "properties": {"channel": "video", "kind": kind, "type": typ, "video": v["id"], "t": o["t"],
                                         "confidence": float(o.get("confidence", 0.6)), "uncertainty_m": unc,
                                         "radius": o.get("radius"), "note": o.get("note", "")},
                          "geometry": mapping(Point(pos))})
        # landmark-to-landmark speeds (boat speed along the river)
        lms = sorted((float(l["t"]), l["landmark"]) for l in (v.get("registration") or {}).get("landmarks", [])
                     if l["landmark"] in landmarks)
        drift = [tuple(d) for d in v.get("drift_segments", [])]
        for (t0, a), (t1, b) in zip(lms, lms[1:]):
            ds = landmarks[b]["station"] - landmarks[a]["station"]
            if t1 <= t0 or ds <= 0:
                continue
            inside = sum(max(0.0, min(t1, d1) - max(t0, d0)) for d0, d1 in drift) / (t1 - t0)
            speed = ds / (t1 - t0)
            if not 0.2 <= speed <= 8.0:
                log(f"    video {v['id']}: {a}->{b} implies {speed:.1f} m/s – implausible, check the landmark times")
            segments.append({"video": v["id"], "from": a, "to": b, "t0": t0, "t1": t1, "plausible": 0.2 <= speed <= 8.0,
                             "station0": landmarks[a]["station"], "station1": landmarks[b]["station"],
                             "speed_ms": round(ds / (t1 - t0), 3), "drift_fraction": round(inside, 2),
                             "discharge_m3s": v.get("discharge_m3s")})
    return feats, tracks, segments
