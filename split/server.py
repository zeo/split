"""Local HTTP API and the web ui. Binds to loopback only."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager, closing, suppress
from email.utils import formatdate
from functools import lru_cache, partial
from pathlib import Path
from tempfile import SpooledTemporaryFile, TemporaryDirectory
from weakref import WeakValueDictionary
from zlib import crc32

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, Headers, MutableHeaders, UploadFile
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import __version__, catalog, media, paths, preview_cache, weights
from .jobs import Jobs
from .updates import UpdateError, Updates

TOKEN_HEADER = "x-split-token"
TOKEN_SLOT = '<meta name="split-token" content="">'
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_SUFFIX = re.compile(r"\.[a-z0-9]{1,8}")
# the mixer's faders top out at +6 dB
MAX_MIX_GAIN = 2.0
_DOWNLOAD_BLOCK = 256 * 1024


class _DownloadResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        # Amortise worker hand-offs for whole files. Keep the smaller reads on ranges.
        self.chunk_size = FileResponse.chunk_size if "range" in Headers(scope=scope) else _DOWNLOAD_BLOCK
        await super().__call__(scope, receive, send)


class _MixdownResponse(_DownloadResponse):
    def __init__(self, path: Path, *, workspace: TemporaryDirectory, **kwargs):
        super().__init__(path, **kwargs)
        self.workspace = workspace

    async def __call__(self, scope, receive, send):
        # A normal background task never runs when sending the file raises.
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.to_thread(self.workspace.cleanup)


# A live events connection leaves only five HTTP/1.1 connections in Chromium.
# Large media reads can hold them while waiting for playback to drain their
# buffers, stranding the last lanes. Give the next lane a turn between ranges.
_PREVIEW_BYTES = 512 * 1024


class _PreviewResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        # Limit only forward single ranges (RFC 9110 §15.3.7). Leave file size,
        # validators, suffix/multipart requests and error handling to FileResponse.
        scope = scope.copy()
        headers = MutableHeaders(scope=scope)
        match = re.fullmatch(r"bytes=([0-9]{1,19})-([0-9]{0,19})", headers.get("range", ""))
        if match:
            start, end = match.groups()
            last = int(start) + _PREVIEW_BYTES - 1
            if not end or int(end) > last:
                headers["range"] = f"bytes={start}-{last}"
        await super().__call__(scope, receive, send)


def _preview_asset(path: Path, request: Request, response=FileResponse, *, small=False, **kwargs) -> Response:
    """Revalidate cached previews without reading or sending their audio again."""
    try:
        with path.open("rb") as file:
            info = os.fstat(file.fileno())
            tag = preview_cache.file_tag(file, info)
            ranged = "range" in request.headers
            policy = "private" if ranged else "private, no-cache"
            headers = {"Cache-Control": policy if tag else "private, no-store"}
            if tag:
                headers["ETag"] = tag
            asset = response(path, stat_result=info, headers=headers, **kwargs)
            if not ranged:
                # The completed job and file were checked before honoring the validator.
                conditions = ("if-match", "if-unmodified-since")
                if tag and not any(k in request.headers for k in conditions):
                    supplied = ",".join(request.headers.getlist("if-none-match"))
                    if preview_cache.matches(supplied, tag):
                        return Response(
                            status_code=304,
                            headers={
                                key: asset.headers[key] for key in ("etag", "last-modified", "cache-control")
                            },
                        )
                if small and info.st_size < FileResponse.chunk_size:
                    data = file.read(info.st_size + 1)
                    if len(data) == info.st_size:
                        return Response(data, headers=asset.headers)
            return asset
    except (FileNotFoundError, IsADirectoryError):
        raise HTTPException(404, "Preview file is no longer available") from None


# Query flags parse as they did under FastAPI's pydantic validation.
_TRUE = frozenset(("1", "on", "t", "true", "y", "yes"))
_FALSE = frozenset(("0", "off", "f", "false", "n", "no"))


def _flag(name: str, raw: str) -> bool:
    value = raw.lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise HTTPException(422, f"{name} must be true or false")


async def _error(request: Request, exc: HTTPException) -> Response:
    # The page reads error messages from {"detail": ...}.
    if exc.status_code < 200 or exc.status_code in (204, 304):
        return Response(status_code=exc.status_code, headers=exc.headers)
    return JSONResponse({"detail": exc.detail}, exc.status_code, headers=exc.headers)


class _Api(Route):
    """One API endpoint. Path parameters, and query parameters named in the handler's
    signature with a str or bool default, arrive as keyword arguments; a dict comes
    back as JSON. Plain functions run on the thread pool, as they did under FastAPI.
    """

    def __init__(self, method: str, path: str, handler, guard=None):
        parameters = inspect.signature(handler).parameters
        query = {
            name: isinstance(parameter.default, bool)
            for name, parameter in parameters.items()
            if isinstance(parameter.default, str | bool)
        }
        wants_request = "request" in parameters
        call = handler if inspect.iscoroutinefunction(handler) else partial(run_in_threadpool, handler)

        async def endpoint(request: Request) -> Response:
            if guard is not None:
                guard(request)
            arguments = dict(request.path_params)
            if wants_request:
                arguments["request"] = request
            for name, flag in query.items():
                raw = request.query_params.get(name)
                if raw is not None:
                    arguments[name] = _flag(name, raw) if flag else raw
            result = await call(**arguments)
            return result if isinstance(result, Response) else JSONResponse(result)

        super().__init__(path, endpoint, methods=[method], name=handler.__name__)
        # GET routes answered no implicit HEAD before; keep the plain handler for direct calls.
        self.methods = {method}
        self.endpoint = handler


def safe_name(name: str) -> str:
    cleaned = " ".join(_UNSAFE.sub(" ", name).split()).strip(" .")
    return cleaned[:120] or "audio"


def _validate(spec: dict) -> dict:
    task = catalog.TASKS.get(spec.get("task", ""))
    if task is None:
        raise HTTPException(400, f"Unknown task {spec.get('task')!r}")
    tier = spec.get("tier") or task.default_tier
    try:
        task.tier(tier)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    isolate = bool(spec.get("isolate")) and task.isolatable
    lead_back = bool(spec.get("lead_back")) and task.splittable
    mode = spec.get("mode") or "balanced"
    if mode not in catalog.MODES:
        raise HTTPException(400, f"Mode must be one of {', '.join(catalog.MODES)}")
    allowed = task.stems_for(isolate, lead_back)
    stems = spec.get("stems") or list(allowed)
    if isinstance(stems, str):
        stems = [s for s in stems.split(",") if s]
    unknown = [s for s in stems if s not in allowed]
    if unknown or not stems:
        raise HTTPException(400, f"Pick stems from {', '.join(allowed)}")
    fmt = spec.get("format") or "wav"
    if fmt not in media.FORMATS:
        raise HTTPException(400, f"Format must be one of {', '.join(media.FORMATS)}")
    return {
        "task": task.id,
        "tier": tier,
        "isolate": isolate,
        "lead_back": lead_back,
        "mode": mode,
        "stems": [s for s in allowed if s in stems],
        "format": fmt,
    }


def _save_upload(upload, dest: Path, previous=None, *, exclusive: bool = False) -> None:
    # The form holds all multipart spools until the batch returns. Release only
    # the previous, already queued file here, off the event loop, before copying more.
    if previous is not upload and isinstance(previous, SpooledTemporaryFile):
        with suppress(OSError):
            previous.close()

    # A failed copy has no job to clean it up. Claim a fresh inbox file
    # directly; only replacements need staging to protect the old contents.
    try:
        output = dest.open("xb")
    except FileExistsError:
        if exclusive:
            raise
        with TemporaryDirectory(dir=dest.parent) as folder:
            partial = Path(folder) / "upload"
            with partial.open("xb") as staged:
                paths.copy_audio(upload, staged)
            partial.replace(dest)
        return
    try:
        with output:
            paths.copy_audio(upload, output)
    except BaseException:
        with suppress(OSError):
            dest.unlink(missing_ok=True)
        raise


_ZIP_BLOCK = 512 * 1024


class _ZipPlan:
    """Seekable ZipFile sink. Keep ordinary headers and CRCs, not a second copy of every stem."""

    def __init__(self):
        self.parts: dict[int, bytes | tuple[Path, zipfile.ZipInfo]] = {}
        self.position = 0
        self.end = None

    def tell(self):
        return self.position

    def seek(self, offset):
        if self.end is not None and self.position != self.end:
            raise OSError("Stem changed during ZIP creation")
        self.end = None
        self.position = offset
        return offset

    def flush(self):
        pass

    def include(self, path: Path, info: zipfile.ZipInfo):
        # Only ZIP_STORED: the file body is exactly the original stem.
        self.end = self.position + info.file_size
        if info.file_size:
            self.parts[self.position] = (path, info)

    def write(self, data):
        if self.end is not None:
            if self.position + len(data) > self.end:
                raise OSError("Stem changed during ZIP creation")
        elif data:
            # ZipFile seeks back to replace each provisional header with its CRC.
            self.parts[self.position] = bytes(data)
        self.position += len(data)
        return len(data)

    def chunks(self):
        for part in self.parts.values():
            if isinstance(part, bytes):
                yield part
                continue
            path, info = part
            checksum = 0
            remaining = info.file_size
            with path.open("rb") as source:
                while data := source.read(_ZIP_BLOCK):
                    remaining -= len(data)
                    if remaining < 0:
                        raise OSError("Stem grew during ZIP download")
                    checksum = crc32(data, checksum)
                    yield data
            # Never complete the archive with stale headers after an external edit.
            if remaining or checksum != info.CRC:
                raise OSError("Stem changed during ZIP download")


class _ZipStream(StreamingResponse):
    def __init__(self, plan, headers):
        self.chunks = plan.chunks()
        super().__init__(self.chunks, headers=headers)

    async def stream_response(self, send):
        # Close the current stem even when a client cancels partway through.
        with closing(self.chunks):
            await super().stream_response(send)


def _stamp(path: Path):
    stat = path.stat()
    return path.name, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino


def _zip_stems(partial: Path | _ZipPlan, job_dir: Path, job: dict) -> None:
    # ZipFile.write uses fresh 8 KiB chunks. Reuse one larger block across every stem.
    block = memoryview(bytearray(_DOWNLOAD_BLOCK))
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_STORED) as archive:
        for stem, name in job["outputs"].items():
            path = job_dir / name
            label = f"{job['name']} - {stem}.{job['format']}"
            info = zipfile.ZipInfo.from_file(path, label)
            if info.is_dir():
                archive.write(path, label)
                continue
            with path.open("rb", buffering=0) as source, archive.open(info, "w") as target:
                if isinstance(partial, _ZipPlan):
                    partial.include(path, info)
                while count := source.readinto(block):
                    target.write(block[:count])


_zip_guard = threading.Lock()
_zip_locks: WeakValueDictionary[Path, threading.Lock] = WeakValueDictionary()


def _zip_lock(target: Path) -> threading.Lock:
    # Keep one builder per song only while callers need it. Never wait or do I/O
    # under the registry lock; an unrelated job can build its archive in parallel.
    with _zip_guard:
        return _zip_locks.setdefault(target, threading.Lock())


def _stem_archive(job_dir: Path, job: dict) -> Path:
    target = job_dir / "stems.zip"
    if target.is_file():
        return target

    with _zip_lock(target):
        if not target.is_file():
            partial = job_dir / f"stems.{uuid.uuid4().hex}.tmp"
            try:
                _zip_stems(partial, job_dir, job)
                partial.replace(target)
            finally:
                partial.unlink(missing_ok=True)
    return target


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "The request body is not valid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "The request body must be a JSON object")
    return body


def _reveal(target: Path) -> None:
    if sys.platform == "win32":
        subprocess.Popen(["explorer", f"/select,{target}"] if target.is_file() else ["explorer", str(target)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target if target.is_dir() else target.parent)])


def create_app(
    jobs: Jobs | None = None, token: str | None = None, updates: Updates | None = None
) -> Starlette:
    token = token or secrets.token_urlsafe(24)
    holder: dict = {}

    @asynccontextmanager
    async def lifespan(app: Starlette):
        if jobs is None:
            paths.migrate_legacy_models(catalog.file_names())
        holder["jobs"] = jobs or Jobs()
        holder["updates"] = updates or Updates(on_change=lambda: holder["jobs"].touch())
        holder["jobs"].start()
        holder["updates"].start()
        yield
        holder["updates"].stop()
        holder["jobs"].stop()

    app = Starlette(
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])],
        exception_handlers={HTTPException: _error},
        lifespan=lifespan,
    )
    app.state.token = token
    app.state.focus = lambda: None
    app.state.quit = lambda: None

    def open_files(files: list[str]) -> None:
        try:
            store().offer([str(p) for p in media.collect(Path(f) for f in files)])
        except media.MediaError as exc:
            store().offer([], str(exc))

    app.state.open_files = open_files

    def store() -> Jobs:
        return holder["jobs"]

    def snapshot(previous: dict | None = None, base: int | None = None) -> dict:
        queue = store().snapshot(previous, base=base) if base is not None else store().snapshot(previous)
        return queue | {"update": holder["updates"].snapshot()}

    def guard(request: Request) -> None:
        # a custom header forces a cors preflight, which this server never approves
        if not secrets.compare_digest(request.headers.get(TOKEN_HEADER, ""), token):
            raise HTTPException(403, "This request did not come from the Split window")

    def route(method: str, path: str, *, guarded: bool = False):
        def register(handler):
            app.router.routes.append(_Api(method, path, handler, guard if guarded else None))
            return handler

        return register

    def record(job_id: str) -> dict:
        found = store().get(job_id)
        if found is None:
            raise HTTPException(404, "No such job")
        return found

    def output(job_id: str, stem: str) -> tuple[dict, Path]:
        job = record(job_id)
        name = job["outputs"].get(stem)
        path = store().job_dir(job_id) / name if name else None
        if job["status"] != "done" or path is None or not path.is_file():
            raise HTTPException(404, "That stem is not ready")
        return job, path

    @route("GET", "/")
    def index() -> HTMLResponse:
        html = (paths.web_dir() / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(
            html.replace(TOKEN_SLOT, f'<meta name="split-token" content="{token}">'),
            headers={"Cache-Control": "no-store"},
        )

    # Task definitions are fixed for the life of this app. A restarted
    # server always sends a complete catalog even if disk sizes match.
    catalog_epoch = secrets.token_bytes(16)

    @route("GET", "/api/catalog")
    def get_catalog(known: str = "") -> JSONResponse:
        status, unused = weights.inventory()
        state = json.dumps([status, unused]).encode()
        tag = hashlib.blake2b(state, salt=catalog_epoch, digest_size=16).hexdigest()
        if known == tag:
            data = {"revision": tag}
        else:
            data = catalog.public()
            for model_id, state in status.items():
                data["models"][model_id].update(state)
            data |= {"formats": list(media.FORMATS), "unused": unused, "revision": tag}
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @route("GET", "/api/system")
    def system() -> dict:
        device, fatal = store().worker_status()
        return {
            "version": __version__,
            "device": device,
            "fatal": fatal,
            "data_dir": str(paths.data_root()),
        }

    @route("GET", "/api/state")
    def state(job_activity: bool = False) -> dict:
        if job_activity:
            # The CLI only needs to know whether a job is competing for the GPU.
            return {"jobs_active": store().busy(include_downloads=False)}
        return snapshot()

    @route("GET", "/api/events")
    async def events(
        request: Request,
        compact: bool = False,
        compact_offers: bool = False,
        compact_progress: bool = False,
        compact_slots: bool = False,
    ) -> StreamingResponse:
        async def stream():
            # Omit repeated JSON whitespace without building a new encoder on every tick.
            encode = json.JSONEncoder(separators=(",", ":")).encode
            # Each connection starts with a self-contained snapshot, including reconnects.
            previous = {} if compact else None
            base = None
            offered = None
            previous_label = None

            def frame() -> str:
                # A desktop folder drop can carry hundreds of paths. Remember
                # only its sequence number while the stream waits for more work.
                nonlocal offered, base
                state = snapshot(previous, base)
                if compact and compact_slots:
                    base = state["version"]
                if compact_offers:
                    seq = state["opened"]["seq"]
                    if seq == offered:
                        state["opened"] = seq
                    offered = seq
                return f"data: {encode(state)}\n\n"

            def progress_frame() -> str:
                nonlocal previous_label
                progress = store().progress()
                # The UI patches the one running job in place. Between snapshots
                # send its label again only if it (or the running job) changes.
                if compact_progress:
                    for key, fields in progress["jobs"].items():
                        label = (key, fields["phase"], fields["detail"], fields["duration"], fields["device"])
                        if label == previous_label:
                            for field in ("phase", "detail", "duration", "device"):
                                del fields[field]
                        previous_label = label
                return f"event: progress\ndata: {encode(progress)}\n\n"

            seen = (-1, -1)
            # no idle comments: the host check keeps proxies out, and the response
            # task already stops this generator when the page goes away
            while not await request.is_disconnected():
                latest = await store().wait_async(seen, None)
                # a full snapshot only when the list itself changed; ticks carry the running numbers
                if latest[0] != seen[0]:
                    previous_label = None
                    yield frame()
                else:
                    yield progress_frame()
                seen = latest
                await asyncio.sleep(0.1)

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
        )

    @route("POST", "/api/jobs", guarded=True)
    async def create_jobs(request: Request, receipt: bool = False) -> dict:
        # The app follows the first submitted job. Its event stream delivers
        # all the records, so don't also retain and serialize them here.
        created = []

        def enqueue(spec: dict, *, upload: Path | None = None) -> None:
            job = store().submit(spec, upload=upload)
            created.append(job["id"] if receipt else job)

        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            form = await request.form()
            stopped = threading.Event()
            # One worker owns the spools through copying and queueing. A cancelled
            # request must not close a file that the worker is still reading.
            batch = asyncio.get_running_loop().run_in_executor(None, submit_uploads, form, enqueue, stopped)
            try:
                await asyncio.shield(batch)
            except asyncio.CancelledError:
                stopped.set()
                # Even a second cancellation must not leave a late copy error unobserved.
                await asyncio.shield(asyncio.gather(batch, return_exceptions=True))
                raise
        else:
            await asyncio.to_thread(submit_paths, await _body(request), enqueue)
        if receipt:
            return {"first_id": created[0], "count": len(created)}
        return {"jobs": created}

    def submit_uploads(form: FormData, enqueue, stopped: threading.Event) -> None:
        try:
            spec = _validate(
                {key: form.get(key) for key in ("task", "tier", "stems", "format", "mode")}
                | {key: form.get(key) in ("1", "true", "on") for key in ("isolate", "lead_back")}
            )
            uploads = [item for item in form.getlist("files") if hasattr(item, "filename")]
            if not uploads:
                raise HTTPException(400, "Attach at least one file")
            inbox = store().root / "uploads"
            inbox.mkdir(exist_ok=True)
            for index, upload in enumerate(uploads):
                if stopped.is_set():
                    return
                # only a plain extension survives, so a crafted name cannot reach an ntfs stream or a device
                suffix = Path(upload.filename or "").suffix.lower()
                dest = inbox / f"{uuid.uuid4().hex}{suffix if _SUFFIX.fullmatch(suffix) else ''}"
                previous = uploads[index - 1].file if index else None
                name = safe_name(Path(upload.filename or "audio").stem)
                _save_upload(upload.file, dest, previous, exclusive=True)
                if stopped.is_set():
                    # Only this file is unowned. Never disturb jobs already in the queue.
                    dest.unlink(missing_ok=True)
                    return
                enqueue({**spec, "name": name}, upload=dest)
        finally:
            # Release the last spool and any rejected or unvisited uploads too.
            for _, item in form.multi_items():
                if isinstance(item, UploadFile) and not item.file.closed:
                    with suppress(OSError):
                        item.file.close()

    def submit_paths(body: dict, enqueue) -> None:
        spec = _validate(body)
        sources = scan(body.get("paths") or [])
        stems = [stem_source(item) for item in body.get("stems_of") or []]
        if not sources and not stems:
            raise HTTPException(400, "Add at least one file")
        for source in sources:
            enqueue({**spec, "source": str(source), "name": safe_name(source.stem)})
        for job, path in stems:
            # the stem is copied so the new job keeps its input even after the old job is removed
            dest = store().store_upload(path)
            name = safe_name(f"{job['name']} ({path.stem})")
            enqueue({**spec, "name": name}, upload=dest)

    def scan(entries: list[str]) -> list[Path]:
        try:
            return media.collect(Path(p) for p in entries)
        except media.MediaError as exc:
            raise HTTPException(400, str(exc)) from None

    def stem_source(item: dict) -> tuple[dict, Path]:
        return lossless_stem(str(item.get("job", "")), str(item.get("stem", "")))

    def lossless_stem(job_id: str, stem: str) -> tuple[dict, Path]:
        job, path = output(job_id, stem)
        lossless = path.parent / "lossless" / f"{path.stem}.flac"
        return job, lossless if lossless.is_file() else path

    @route("POST", "/api/warm", guarded=True)
    def warm() -> dict:
        # the page stages a file: load the engine while the user picks a task
        store().warm()
        return {"warming": True}

    @route("POST", "/api/scan", guarded=True)
    async def scan_paths(request: Request) -> dict:
        found = await asyncio.to_thread(scan, (await _body(request)).get("paths") or [])
        return {"paths": [str(p) for p in found]}

    @route("DELETE", "/api/jobs", guarded=True)
    def clear_jobs() -> dict:
        return {"deleted": store().clear_finished()}

    @route("GET", "/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict:
        return record(job_id)

    @route("GET", "/api/jobs/{job_id}/log")
    def get_log(job_id: str) -> dict:
        record(job_id)
        log = store().job_dir(job_id) / "error.log"
        if not log.is_file():
            raise HTTPException(404, "This job left no error log")
        return {"log": log.read_text(encoding="utf-8", errors="replace")}

    @route("POST", "/api/jobs/{job_id}/cancel", guarded=True)
    def cancel_job(job_id: str) -> dict:
        record(job_id)
        return {"cancelled": store().cancel(job_id)}

    @route("POST", "/api/jobs/{job_id}/pause", guarded=True)
    def pause_job(job_id: str) -> dict:
        record(job_id)
        return {"accepted": store().set_paused(job_id, True)}

    @route("POST", "/api/jobs/{job_id}/resume", guarded=True)
    def resume_job(job_id: str) -> dict:
        record(job_id)
        return {"accepted": store().set_paused(job_id, False)}

    @route("POST", "/api/jobs/{job_id}/retry", guarded=True)
    def retry_job(job_id: str) -> dict:
        record(job_id)
        try:
            return store().retry(job_id)
        except (FileNotFoundError, RuntimeError) as exc:
            raise HTTPException(409, str(exc)) from None

    @route("DELETE", "/api/jobs/{job_id}", guarded=True)
    def delete_job(job_id: str) -> dict:
        record(job_id)
        try:
            store().delete(job_id)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"deleted": job_id}

    @route("GET", "/api/jobs/{job_id}/stems/{stem}")
    def get_stem(
        job_id: str, stem: str, request: Request, download: bool = False, preview: bool = False
    ) -> Response:
        job, path = output(job_id, stem)
        media_type = media.MEDIA_TYPES[job["format"]]
        filename = f"{job['name']} - {stem}.{job['format']}"
        if download:
            return _DownloadResponse(path, media_type=media_type, filename=filename)
        if preview:
            return _PreviewResponse(
                path, media_type=media_type, filename=filename, content_disposition_type="inline"
            )
        return _preview_asset(
            path,
            request,
            _DownloadResponse,
            media_type=media_type,
            filename=filename,
            content_disposition_type="inline",
        )

    @route("GET", "/api/jobs/{job_id}/mixdown")
    def get_mixdown(job_id: str, gains: str = "") -> FileResponse:
        job = record(job_id)
        levels = {}
        for pair in filter(None, gains.split(",")):
            stem, _, level = pair.partition(":")
            try:
                levels[stem] = float(level)
            except ValueError:
                raise HTTPException(400, f"Bad gain for {stem}") from None
            if stem not in job["outputs"] or not 0 <= levels[stem] <= MAX_MIX_GAIN:
                raise HTTPException(400, f"Bad gain for {stem}")
        heard = {stem: level for stem, level in levels.items() if level > 0}
        if not heard:
            raise HTTPException(400, "Every lane is silent")
        sources = [lossless_stem(job_id, stem)[1] for stem in heard]
        fmt = job["format"]
        workspace = TemporaryDirectory(prefix="mix.", dir=store().job_dir(job_id))
        try:
            folder = Path(workspace.name)
            work, dest = folder / "work.wav", folder / f"mixdown.{fmt}"
            source, gain = media.mixdown(sources, work, list(heard.values()))
            media.encode(work, dest, fmt, source, gain)
            work.unlink(missing_ok=True)
            return _MixdownResponse(
                dest,
                workspace=workspace,
                media_type=media.MEDIA_TYPES[fmt],
                filename=f"{job['name']} - mix.{fmt}",
                content_disposition_type="attachment",
            )
        except BaseException as exc:
            workspace.cleanup()
            if isinstance(exc, media.MediaError):
                raise HTTPException(500, str(exc)) from None
            raise

    def original(job_id: str) -> Path:
        job = record(job_id)
        path = store().job_dir(job_id) / job["original"] if job.get("original") else None
        if job["status"] != "done" or path is None or not path.is_file():
            raise HTTPException(404, "This job kept no copy of the original")
        return path

    @route("GET", "/api/jobs/{job_id}/original")
    def get_original(job_id: str, request: Request, preview: bool = False) -> Response:
        path = original(job_id)
        if preview:
            return _PreviewResponse(path, media_type="audio/flac")
        return _preview_asset(path, request, _DownloadResponse, media_type="audio/flac")

    @route("GET", "/api/jobs/{job_id}/peaks/{stem}")
    def get_peaks(job_id: str, stem: str, request: Request) -> Response:
        if stem == "original":
            original(job_id)
        else:
            output(job_id, stem)
        path = store().job_dir(job_id) / "peaks" / f"{stem}.json"
        if not path.is_file():
            raise HTTPException(404, "No waveform for that stem")
        # Normal waveforms still fit in one read; matching validators need no read at all.
        return _preview_asset(path, request, small=True, media_type="application/json")

    # Share CRC scans across repeat and concurrent clicks, never the audio itself.
    @lru_cache(maxsize=8)
    def zip_plan(job_id: str, stamps: tuple) -> _ZipPlan:
        plan = _ZipPlan()
        _zip_stems(plan, store().job_dir(job_id), record(job_id))
        return plan

    @route("GET", "/api/jobs/{job_id}/zip")
    def get_zip(job_id: str, request: Request, stream: bool = False) -> Response:
        job = record(job_id)
        if job["status"] != "done":
            raise HTTPException(404, "Stems are not ready")
        folder = store().job_dir(job_id)
        target = folder / "stems.zip"
        response = _DownloadResponse(
            target, media_type="application/zip", filename=f"{job['name']} - stems.zip"
        )
        if stream and "range" not in request.headers:
            with _zip_lock(target):
                if not target.is_file():
                    stamps = tuple(_stamp(folder / name) for name in job["outputs"].values())
                    plan = zip_plan(job_id, stamps)
                    response.headers["content-length"] = str(plan.tell())
                    return _ZipStream(plan, response.headers)
        # Old clients, existing archives and resumable ranges still use FileResponse.
        _stem_archive(folder, job)
        return response

    @route("POST", "/api/jobs/{job_id}/export", guarded=True)
    async def export_job(job_id: str, request: Request) -> dict:
        folder = Path((await _body(request)).get("folder") or "")
        targets = await asyncio.to_thread(export_to, record(job_id), folder)
        return {"files": [str(path) for path in targets.values()]}

    def export_to(job: dict, folder: Path, numbers: dict | None = None) -> dict[str, Path]:
        if job["status"] != "done":
            raise HTTPException(409, "Stems are not ready")
        if not folder.is_dir():
            raise HTTPException(400, "Pick a folder that exists")
        try:
            return paths.export_stems(
                store().job_dir(job["id"]),
                job["outputs"],
                folder,
                job["name"],
                job["format"],
                numbers=numbers,
            )
        except OSError as exc:
            raise HTTPException(500, f"Could not export {job['name']}: {exc.strerror or exc}") from exc

    @route("POST", "/api/export", guarded=True)
    async def export_finished(request: Request, receipt: bool = False) -> dict:
        folder = Path((await _body(request)).get("folder") or "")
        finished = store().export_jobs()
        if not finished:
            raise HTTPException(409, "No finished jobs to export")

        def export_all() -> dict:
            numbers = {} if len({job["name"] for job in finished}) < len(finished) else None
            batches = (export_to(job, folder, numbers) for job in finished)
            # The dock only displays the saved count. Don't collect and send
            # every destination path unless the caller asked for the list.
            if receipt:
                return {"count": sum(map(len, batches))}
            return {"files": [str(path) for batch in batches for path in batch.values()]}

        return await asyncio.to_thread(export_all)

    @route("POST", "/api/jobs/{job_id}/reveal", guarded=True)
    def reveal_job(job_id: str) -> dict:
        job = record(job_id)
        folder = store().job_dir(job_id)
        first = next(iter(job["outputs"].values()), None)
        _reveal(folder / first if first else folder)
        return {"revealed": str(folder)}

    @route("POST", "/api/focus", guarded=True)
    async def focus(request: Request) -> dict:
        await asyncio.to_thread(focus_with, (await _body(request)).get("paths") or [])
        return {"focused": True}

    def focus_with(paths: list[str]) -> None:
        files = [p for p in paths if Path(p).exists()]
        app.state.focus()
        if files:
            app.state.open_files(files)

    @route("DELETE", "/api/models/unused", guarded=True)
    def delete_unused() -> dict:
        return {"freed": weights.remove_unused()}

    @route("POST", "/api/models/{model_id}/download", guarded=True)
    def download_model(model_id: str) -> dict:
        if model_id not in catalog.MODELS:
            raise HTTPException(404, "No such model")
        store().download(model_id)
        return {"queued": model_id}

    @route("POST", "/api/models/{model_id}/cancel", guarded=True)
    def cancel_model(model_id: str) -> dict:
        store().cancel_download(model_id)
        return {"cancelled": model_id}

    @route("DELETE", "/api/models/{model_id}", guarded=True)
    def delete_model(model_id: str) -> dict:
        model = catalog.MODELS.get(model_id)
        if model is None:
            raise HTTPException(404, "No such model")
        weights.remove(model)
        return {"deleted": model_id}

    @route("GET", "/api/update")
    def get_update() -> dict:
        return holder["updates"].snapshot()

    @route("POST", "/api/update", guarded=True)
    def install_update() -> dict:
        if store().busy():
            raise HTTPException(409, "Finish or cancel the queue first, then install the update")
        try:
            holder["updates"].install(os.getpid())
        except UpdateError as exc:
            raise HTTPException(409, str(exc)) from None
        # answer the page before the window closes; the installer waits for this process to exit
        threading.Timer(0.5, app.state.quit).start()
        return {"installing": holder["updates"].snapshot()["version"]}

    app.router.routes.append(Mount("/", FreshStaticFiles(directory=paths.web_dir()), name="web"))
    return app


class FreshStaticFiles(StaticFiles):
    # the webview keeps its http cache across launches; revalidate so an update never runs stale ui code
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def http_server(
    app, host: str = "127.0.0.1", port: int = 0, *, startup_complete: threading.Event | None = None
):
    """A uvicorn server that sleeps until a request or a shutdown arrives.

    Stock uvicorn wakes ten times a second for as long as it runs, only to refresh its
    Date header and look for a shutdown. Here the header is built when a response asks
    for it, and setting should_exit wakes the loop directly, from any thread.
    """
    import uvicorn
    from uvicorn.server import ServerState

    config = uvicorn.Config(app, host=host, port=port, log_level="warning")

    class State(ServerState):
        def __init__(self) -> None:
            self._second = None
            self._headers: list[tuple[bytes, bytes]] = []
            super().__init__()

        @property
        def default_headers(self) -> list[tuple[bytes, bytes]]:
            second = int(time.time())
            if second != self._second:
                date = [(b"date", formatdate(second, usegmt=True).encode())] if config.date_header else []
                self._headers, self._second = date + config.encoded_headers, second
            return self._headers

        @default_headers.setter
        def default_headers(self, value) -> None:
            pass

    class Server(uvicorn.Server):
        def __init__(self) -> None:
            self._exit = False
            self._wake = None
            super().__init__(config)
            self.server_state = State()

        @property
        def should_exit(self) -> bool:
            return self._exit

        @should_exit.setter
        def should_exit(self, value: bool) -> None:
            self._exit = value
            if value and self._wake is not None:
                # the loop may already be gone after a failed startup
                with suppress(RuntimeError):
                    self._wake()

        async def main_loop(self) -> None:
            loop, stop = asyncio.get_running_loop(), asyncio.Event()
            self._wake = partial(loop.call_soon_threadsafe, stop.set)
            if not self.should_exit:
                if startup_complete is not None:
                    startup_complete.set()
                await stop.wait()

    return Server()


def serve(host: str = "127.0.0.1", port: int = 8000, token: str | None = None) -> None:
    paths.expose_ffmpeg()
    server = http_server(create_app(token=token), host, port)
    with suppress(KeyboardInterrupt):
        server.run()
    if not server.started:
        raise SystemExit(3)
