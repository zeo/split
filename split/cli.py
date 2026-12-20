"""Command line: separate files, manage models, or serve the web ui."""

from __future__ import annotations

import argparse
import errno
import json
import os
import sys
import tempfile
from pathlib import Path

from . import __version__, catalog, paths

# jobs.ACTIVE, repeated so the queue check runs without importing the queue
ACTIVE = ("queued", "running")


def _human(size: int) -> str:
    return f"{size / 1e9:.2f} GB" if size >= 1e8 else f"{size / 1e6:.0f} MB"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="split", description="Local stem separation studio")
    parser.add_argument("--version", action="version", version=f"split {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("separate", help="split audio files into stems")
    run.add_argument("inputs", nargs="+", type=Path, help="audio or video files, or folders of them")
    run.add_argument(
        "-o", "--output", type=Path, default=Path("stems"), help="output folder (default: ./stems)"
    )
    run.add_argument("-t", "--task", default="vocals", choices=list(catalog.TASKS))
    run.add_argument("-q", "--tier", help="quality tier; defaults to the task's best")
    run.add_argument("-s", "--stems", nargs="+", help="only write these stems")
    run.add_argument("-f", "--format", default="wav", choices=catalog.FORMATS)
    run.add_argument("--isolate", action="store_true", help="dereverb and denoise: isolate vocals first")
    run.add_argument("--lead-back", action="store_true", help="vocals: split lead and back vocals")
    run.add_argument(
        "--mode",
        default="balanced",
        choices=list(catalog.MODES),
        help="how multi-model tiers combine: clear for less bleed, deep for more detail",
    )
    run.add_argument("--cpu", action="store_true", help="run on the cpu even if a gpu is present")
    run.add_argument("--json", action="store_true", help="print progress as json lines")

    models = commands.add_parser("models", help="list models or preview a task's model files")
    models.add_argument("--task", "-t", choices=list(catalog.TASKS), help="preview the full task recipe")
    models.add_argument("--tier", "-q", help="preview quality tier; requires --task")
    models.add_argument("--json", action="store_true")

    fetch = commands.add_parser("download", help="download model weights ahead of time")
    fetch.add_argument("models", nargs="+", help="model ids, or 'all'")

    serve = commands.add_parser("serve", help="run the web ui in your browser")
    serve.add_argument("--port", type=int, default=8000)
    return parser


def _list(as_json: bool) -> int:
    from . import weights

    status = weights.status()
    if as_json:
        data = catalog.public()
        for model_id, state in status.items():
            data["models"][model_id].update(state)
        print(json.dumps(data, indent=2))
        return 0
    for task in catalog.TASKS.values():
        print(f"{task.id:13} {task.label}: {task.blurb}")
        print(f"{'':13} stems: {', '.join(task.stems)}")
        if task.splittable:
            print(f"{'':13} --lead-back: {', '.join(task.stems_for(False, True))}")
        for tier in task.tiers:
            mark = "*" if tier.id == task.default_tier else " "
            print(f"{'':13} {mark} {tier.id:7} {tier.label:11} {tier.blurb}")
    print("\nmodels")
    for model in catalog.MODELS.values():
        state = "ready" if status[model.id]["present"] else _human(status[model.id]["missing"])
        print(f"  {model.id:18} {model.author} {model.label} [{model.license}] {state}")
    return 0


def _tier_id(task: catalog.Task, tier: str | None) -> str | None:
    # The app shows tier labels, so "Aggressive" works as well as "strong"; an ID wins a clash.
    wanted = (tier or task.default_tier).lower()
    named = {t.label.lower(): t.id for t in task.tiers} | {t.id: t.id for t in task.tiers}
    if wanted not in named:
        print(f"{task.label} tiers are: {', '.join(t.id for t in task.tiers)}", file=sys.stderr)
        return None
    return named[wanted]


def _preview(args: argparse.Namespace) -> int:
    from . import weights

    task = catalog.TASKS[args.task]
    tier = _tier_id(task, args.tier)
    if tier is None:
        return 2
    recipe = catalog.plan(task.id, tier)
    models = list(dict.fromkeys(model for step in recipe for model in step.models))
    files = {f.name: f for model in models for f in catalog.MODELS[model].files}
    sized = {name: f for name, f in files.items() if isinstance(f.size, int) and f.size > 0}
    try:
        cached = weights.cached_files(sized.values())
    except OSError as exc:
        print(f"Could not read the model cache: {exc.strerror or exc}", file=sys.stderr)
        return 1

    rows = [
        {
            "name": name,
            "size_bytes": f.size if name in sized else None,
            "cached": name in cached if name in sized else None,
        }
        for name, f in files.items()
    ]
    known_missing = sum(f.size for name, f in sized.items() if name not in cached)
    missing_bytes = known_missing if len(sized) == len(files) else None
    if args.json:
        print(
            json.dumps(
                {
                    "task": task.id,
                    "tier": tier,
                    "models": models,
                    "files": rows,
                    "known_missing_bytes": known_missing,
                    "missing_bytes": missing_bytes,
                },
                indent=2,
            )
        )
    else:
        print(f"{task.label} / {task.tier(tier).label}")
        for row in rows:
            if row["cached"] is None:
                print(f"  {row['name']}: unknown size and cache status")
            elif not row["cached"]:
                print(f"  {row['name']}: {row['size_bytes']:,} bytes")
        if missing_bytes is None:
            print(f"Known missing file sizes add up to {known_missing:,} bytes; total unknown.")
        elif missing_bytes:
            print(f"Full size of missing files: {missing_bytes:,} bytes (before resuming partial downloads).")
        else:
            print("All required model files are cached.")
    return 0


def _download(ids: list[str]) -> int:
    from http.client import HTTPException
    from urllib.error import HTTPError, URLError

    from . import weights

    chosen = list(catalog.MODELS) if ids == ["all"] else ids
    unknown = [i for i in chosen if i not in catalog.MODELS]
    if unknown:
        print(f"unknown model: {', '.join(unknown)}", file=sys.stderr)
        return 2
    for model_id in chosen:
        model = catalog.MODELS[model_id]
        reported = False

        def report(done: int, total: int, label: str = model.label) -> None:
            nonlocal reported
            print(f"\r{label}: {done * 100 // max(total, 1):3d}%", end="", flush=True)
            reported = True

        try:
            weights.fetch(model, report)
        except paths.NoSpace as exc:
            detail = f"{exc}. Free some disk space, then try again."
        except PermissionError:
            detail = "Check write permissions for the model cache, then try again."
        except HTTPError as exc:
            if exc.code in (404, 410):
                detail = f"The file is unavailable from the download host (HTTP {exc.code})."
            elif exc.code in (401, 403):
                detail = f"The host denied access (HTTP {exc.code}). Check whether the model is public."
            else:
                detail = f"The download host returned HTTP {exc.code}. Try again later."
        except BrokenPipeError:
            # A closed stdout pipe is not a failed model download.
            raise
        except (URLError, TimeoutError, ConnectionError, HTTPException):
            detail = "Check your network connection, then try again."
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
                detail = "The model cache ran out of space. Free some disk space, then try again."
            elif exc.errno == errno.EROFS:
                detail = "The model cache is read-only. Choose a writable location, then try again."
            else:
                raise
        else:
            print(f"\r{model.label}: ready")
            continue

        if reported:
            print(flush=True)
        print(f"Could not download {model.label}: {detail}", file=sys.stderr)
        return 1
    return 0


def _app_busy() -> bool:
    """True while the desktop app has a job queued or running, which would share the gpu with this run."""
    endpoint = paths.read_instance_endpoint()
    if endpoint is None:
        return False
    port, _ = endpoint

    import http.client

    # straight to loopback, as the desktop hand-off does: urllib would load the system
    # certificates and send the request through any configured proxy
    try:
        app = http.client.HTTPConnection(f"127.0.0.1:{port}", timeout=3)
        try:
            app.request("GET", "/api/state?job_activity=true")
            reply = app.getresponse()
            if not 200 <= reply.status < 300:
                return False
            state = json.load(reply)
            # Older desktops ignore the flag and send their normal full snapshot.
            if "jobs" in state:
                return any(job["status"] in ACTIVE for job in state["jobs"])
            return state["jobs_active"] is True
        finally:
            app.close()
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        return False


def _report_file_failure(source: Path, as_json: bool, kind: str, message: str) -> None:
    if as_json:
        print(json.dumps({"file": str(source), "error": message, "kind": kind}), flush=True)
    else:
        print(f"\n{source.name}: {message}", file=sys.stderr)


def _separate(args: argparse.Namespace) -> int:
    task = catalog.TASKS[args.task]
    if args.isolate and not task.isolatable:
        supported = ", ".join(t.id for t in catalog.TASKS.values() if t.isolatable)
        print(f"{task.label} does not support --isolate. Supported tasks: {supported}.", file=sys.stderr)
        return 2
    if args.lead_back and not task.splittable:
        supported = ", ".join(t.id for t in catalog.TASKS.values() if t.splittable)
        print(f"{task.label} does not support --lead-back. Supported tasks: {supported}.", file=sys.stderr)
        return 2
    tier = _tier_id(task, args.tier)
    if tier is None:
        return 2
    allowed = task.stems_for(args.isolate, args.lead_back)
    if args.stems and not set(args.stems) <= set(allowed):
        print(f"{task.label} stems are: {', '.join(allowed)}", file=sys.stderr)
        return 2
    stems = [s for s in allowed if not args.stems or s in args.stems]
    from . import media

    try:
        inputs = media.collect(args.inputs, exclude_folder=args.output)
    except media.MediaError as exc:
        print(exc, file=sys.stderr)
        return 2
    if not inputs:
        print("no audio or video files found", file=sys.stderr)
        return 2
    if _app_busy():
        print("The Split app is separating right now. Try again once its queue is empty.", file=sys.stderr)
        return 2
    if args.cpu:
        os.environ["SPLIT_DEVICE"] = "cpu"
    paths.expose_ffmpeg()

    try:
        args.output.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Could not create output folder {args.output}: {exc.strerror or exc}", file=sys.stderr)
        return 2

    from .engine import Runner, classify_error

    runner = Runner()
    if not args.json:
        print(f"{task.label} / {tier} on {runner.device['name']}")
    failures = 0
    for source in inputs:

        def emit(source: Path = source, **event) -> None:
            if args.json:
                print(json.dumps({"file": str(source), **event}), flush=True)
            elif event.get("detail"):
                print(f"\r  {event['fraction'] * 100:5.1f}%  {event['detail'][:60]:60}", end="", flush=True)

        try:
            workspace = tempfile.TemporaryDirectory(prefix="split-")
        except OSError as exc:
            failures += 1
            if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
                kind, advice = "disk", "Free space on the temporary drive, then try again."
            else:
                kind, advice = "setup", "Check that the temporary folder is writable, then try again."
            message = f"Could not create a temporary workspace: {exc.strerror or exc}. {advice}"
            _report_file_failure(source, args.json, kind, message)
            continue

        with workspace as work:
            request = {
                "job_dir": work,
                "source": str(source),
                "task": task.id,
                "tier": tier,
                "isolate": args.isolate,
                "lead_back": args.lead_back,
                "mode": args.mode,
                "stems": stems,
                "format": args.format,
                "original": False,
                "lossless": False,
                "waveforms": False,
            }
            try:
                result = runner.separate(request, emit)
                targets = paths.export_stems(
                    Path(work), result["outputs"], args.output, source.stem, args.format, temporary=True
                )
            # audio-separator calls sys.exit on a model it cannot load
            except (Exception, SystemExit) as exc:
                failures += 1
                kind, message = classify_error(exc)
                _report_file_failure(source, args.json, kind, message)
                continue
        written = {stem: str(target) for stem, target in targets.items()}
        if args.json:
            print(json.dumps({"file": str(source), "outputs": written}), flush=True)
        else:
            print(f"\r{source.name}{'':70}")
            for stem, dest in written.items():
                print(f"  {stem:13} {dest}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "models":
        if args.task is not None:
            return _preview(args)
        if args.tier is not None:
            print("models --tier requires --task", file=sys.stderr)
            return 2
        return _list(args.json)
    if args.command == "download":
        return _download(args.models)
    if args.command == "serve":
        from .server import serve

        print(f"Split is running at http://127.0.0.1:{args.port}  (Ctrl+C to stop)")
        serve(port=args.port)
        return 0
    return _separate(args)


if __name__ == "__main__":
    raise SystemExit(main())
