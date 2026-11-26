"""Command line entry point:  rivergen <stage> [--config config/bad_ragaz.yaml]

Stages: import | build | simulate | validate | export | all | serve
  import   – all input channels (topo, imagery, video) through their providers
  build    – evidence per channel, fusion, riverbed reconstruction
  simulate – 2-D shallow-water simulation
  validate – compare the flow with imagery / video evidence
  export   – river asset (cropped to the AOI)
"""
from __future__ import annotations

import argparse
import time

from .config import ROOT, Project


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="rivergen")
    p.add_argument("stage", choices=["import", "build", "simulate", "validate", "export", "all", "serve"])
    p.add_argument("--config", default=str(ROOT / "config" / "bad_ragaz.yaml"))
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--quick", action="store_true", help="short simulation (for smoke tests)")
    p.add_argument("--channel", action="append", choices=["topo", "imagery", "video"],
                   help="import only these channels (repeatable)")
    a = p.parse_args(argv)
    project = Project.load(a.config)
    run(project, a.stage, quick=a.quick, port=a.port, channels=a.channel)


def run(project: Project, stage: str, quick: bool = False, port: int = 8000, log=print, channels=None) -> None:
    stages = ["import", "build", "simulate", "validate", "export"] if stage == "all" else [stage]
    for s in stages:
        t0 = time.time()
        log(f"[{s}] {project.name}")
        if s == "import":
            from .importer import import_sources
            import_sources(project, log, only=channels)
        elif s == "build":
            from .riverbed import build
            build(project, log)
        elif s == "simulate":
            from .simulate import simulate
            simulate(project, quick=quick, log=log)
        elif s == "validate":
            from .validate import validate
            validate(project, log)
        elif s == "export":
            from .export import export
            export(project, log)
        elif s == "serve":
            from .server import serve
            serve(project, port)
        log(f"[{s}] done in {time.time() - t0:.1f} s")


if __name__ == "__main__":
    main()
