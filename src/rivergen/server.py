"""Development server for the inspection / editing / fusion tool.

  GET  /                        -> viewer/index.html
  GET  /viewer/*, /assets/*     -> static files
  GET  /media/<video id>        -> the video file (HTTP Range supported, only files listed in videos.json)
  GET  /api/project             -> {name, asset url, config}
  GET  /api/edits | PUT         -> manual edits (validated, atomic write)
  GET  /api/videos | PUT        -> video channel manifest (registration, drift segments, observations)
  GET  /api/fusion              -> channels status, landmarks, evidence, candidates, tracks, validation
  POST /api/run  {"stages": ["import:video", "build", "simulate", "validate", "export"], "quick": false}
  GET  /api/status              -> {running, log[], error}

Binds to 127.0.0.1 only: it can rewrite input files and run the pipeline.
"""
from __future__ import annotations

import json
import mimetypes
import posixpath
import re
import threading
import traceback
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

from .config import ROOT, Project

STATE = {"running": False, "log": [], "error": None, "run_id": 0}
LOCK = threading.Lock()
STAGES = ("import", "import:topo", "import:imagery", "import:video", "build", "simulate", "validate", "export")


def _validate_edits(e: dict) -> None:
    from .obstacles import geometry

    if not isinstance(e, dict) or "obstacles" not in e:
        raise ValueError("edits must be an object with an 'obstacles' list")
    ids = set()
    for o in e["obstacles"]:
        if o["id"] in ids:
            raise ValueError(f"duplicate obstacle id {o['id']}")
        ids.add(o["id"])
        g = geometry(o)
        if not g.is_valid or g.area <= 0:
            raise ValueError(f"obstacle {o['id']}: invalid geometry")


def _validate_videos(v: dict) -> None:
    if not isinstance(v, dict) or not isinstance(v.get("videos"), list):
        raise ValueError("videos manifest must be an object with a 'videos' list")
    ids = set()
    for x in v["videos"]:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", x.get("id", "")):
            raise ValueError(f"invalid video id {x.get('id')!r} (letters, digits, - _ . only)")
        if x["id"] in ids:
            raise ValueError(f"duplicate video id {x['id']}")
        ids.add(x["id"])
        p = (ROOT / x["file"]).resolve()
        if ROOT.resolve() not in p.parents:
            raise ValueError(f"video file must be inside the project directory: {x['file']}")
        for lm in (x.get("registration") or {}).get("landmarks", []):
            float(lm["t"])
        for o in x.get("observations", []):
            float(o["t"])


def _fusion_payload(project: Project) -> dict:
    ev = project.evidence_dir

    def j(p, default):
        return json.loads(p.read_text()) if p.exists() else default

    out = {"landmarks": j(ev / "landmarks.json", {}), "candidates": j(ev / "candidates.json", []),
           "segments": j(ev / "video_segments.json", []),
           "tracks": j(ev / "video_tracks.geojson", {"features": []})["features"],
           "evidence": {c: j(ev / f"{c}.geojson", {"features": []})["features"] for c in ("topo", "imagery", "video")},
           "validation": j(project.sim_dir / "validation.json", None), "channels": {}, "videos": {}}
    for c in ("topo", "imagery", "video"):
        cfg = project.channel_cfg(c)
        out["channels"][c] = {"provider": cfg.get("provider"), "configured": bool(cfg),
                              "provenance": j(project.source_dir / c / "provenance.json", None)}
    for v in project.load_videos()["videos"]:
        d = project.source_dir / "video" / v["id"]
        out["videos"][v["id"]] = {"probe": j(d / "probe.json", None), "suggestions": j(d / "suggestions.json", None),
                                  "file_exists": (ROOT / v["file"]).exists()}
    return out


def serve(project: Project, port: int = 8000) -> None:
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(ROOT), **kw)

        def log_message(self, fmt, *args):
            if "/api/status" not in str(args[0] if args else ""):
                super().log_message(fmt, *args)

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def _json(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def _body(self):
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n) or b"{}")

        def _media(self, vid):
            v = next((x for x in project.load_videos()["videos"] if x["id"] == vid), None)
            path = (ROOT / v["file"]).resolve() if v else None
            if not path or not path.is_file() or ROOT.resolve() not in path.parents:
                return self._json({"error": "unknown video"}, 404)
            size = path.stat().st_size
            start, end = 0, size - 1
            m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = size - int(m.group(2))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                try:
                    while left > 0:
                        chunk = f.read(min(1 << 20, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self.send_response(302)
                self.send_header("Location", "/viewer/index.html")
                self.end_headers()
                return
            if path == "/api/project":
                return self._json({"name": project.name, "title": project.cfg.get("title"),
                                   "asset": f"/assets/{project.name}/", "config": project.cfg})
            if path == "/api/edits":
                return self._json(project.load_edits())
            if path == "/api/videos":
                return self._json(project.load_videos())
            if path == "/api/fusion":
                return self._json(_fusion_payload(project))
            if path == "/api/status":
                with LOCK:
                    return self._json(dict(STATE))
            if path.startswith("/media/"):
                return self._media(unquote(path[len("/media/"):]))
            clean = posixpath.normpath(unquote(path))
            if not (clean.startswith("/viewer/") or clean.startswith("/assets/")):
                return self._json({"error": "not found"}, 404)
            return super().do_GET()

        def do_PUT(self):
            try:
                body = self._body()
                if self.path == "/api/edits":
                    _validate_edits(body)
                    project.save_edits(body)
                elif self.path == "/api/videos":
                    _validate_videos(body)
                    project.save_videos(body)
                else:
                    return self._json({"error": "not found"}, 404)
                return self._json({"ok": True})
            except Exception as ex:  # noqa: BLE001
                return self._json({"error": str(ex)}, 400)

        def do_POST(self):
            if self.path != "/api/run":
                return self._json({"error": "not found"}, 404)
            req = self._body()
            stages = [s for s in req.get("stages", ["build", "simulate", "validate", "export"]) if s in STAGES]
            with LOCK:
                if STATE["running"]:
                    return self._json({"error": "a run is already in progress"}, 409)
                STATE.update(running=True, log=[], error=None, run_id=STATE["run_id"] + 1)
            threading.Thread(target=_run, args=(project, stages, bool(req.get("quick"))), daemon=True).start()
            return self._json({"ok": True, "run_id": STATE["run_id"]})

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"viewer: http://127.0.0.1:{port}/viewer/index.html   (Ctrl+C to stop)")
    httpd.serve_forever()


def _run(project: Project, stages, quick):
    from .cli import run

    def log(msg):
        with LOCK:
            STATE["log"].append(str(msg))
            STATE["log"] = STATE["log"][-400:]
        print(msg)

    try:
        for s in stages:
            stage, _, ch = s.partition(":")
            run(Project.load(project.path), stage, quick=quick, log=log, channels=[ch] if ch else None)
    except Exception as ex:  # noqa: BLE001
        log(traceback.format_exc())
        with LOCK:
            STATE["error"] = str(ex)
    finally:
        with LOCK:
            STATE["running"] = False
