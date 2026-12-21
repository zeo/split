"""Job records on disk, a FIFO queue, and the supervisor that drives the worker process."""

from __future__ import annotations

import contextlib
import json
import logging
import multiprocessing
import os
import queue
import shutil
import signal
import threading
import time
import traceback
import uuid
from collections import deque
from collections.abc import Callable
from operator import itemgetter
from pathlib import Path
from tempfile import TemporaryDirectory

from . import catalog, hardware, paths, weights

KEEP_DAYS = 7
KEEP_JOBS = 40
IDLE_WORKER_SECONDS = 120
ACTIVE = ("queued", "running")
CRASHED = "The separation process stopped unexpectedly. Try again, or pick a lighter tier."
INTERRUPTED = "Split closed before this job finished"
INTERNAL = "Split hit an internal error on this job."
FINISHED = ("done", "error", "cancelled")
# fields a running job updates many times a second
PROGRESS = ("phase", "detail", "fraction", "phase_fraction", "duration", "device")


def _now() -> float:
    return time.time()


def _compact_jobs(
    jobs: list[dict], previous: dict[str, tuple[str, int]], base: int | None = None
) -> list[dict | int] | dict:
    """Use positions from the last snapshot, or patch stable queues on opted-in streams."""
    # For long queues the order usually stays fixed for many snapshots.
    # Fall back within this same pass on any replacement or reorder.
    sparse = base is not None and len(jobs) == len(previous) >= 32
    changes = []
    rows = []
    for index, job in enumerate(jobs):
        key = job["id"]
        status = job["status"]
        prior = previous.get(key)
        if prior and prior[0] == status and (status == "queued" or status in FINISHED):
            if prior[1] == index:
                if not sparse:
                    rows.append(prior[1])
                continue
            row = prior[1]
        else:
            row = job.copy()
        # Fall back for bulk transitions too: indexing every changed row can cost more.
        if sparse and prior and prior[1] == index and len(changes) < len(jobs) // 8:
            changes.append((index, row))
        else:
            if sparse:
                sparse = False
                rows = list(range(index))
                for slot, updated in changes:
                    rows[slot] = updated
            rows.append(row)
        previous[key] = (status, index)
    if sparse:
        return {"base": base, "changes": changes}
    # Records have distinct IDs. Every current ID was just visited, so
    # only deletions need a sweep to keep this connection's map bounded.
    if len(previous) > 2 * len(jobs):
        # A bulk clear should also release the old table's capacity.
        previous.clear()
        previous.update((row["id"], (row["status"], i)) for i, row in enumerate(jobs))
    elif len(previous) > len(jobs):
        for key in previous.keys() - map(itemgetter("id"), jobs):
            del previous[key]
    return rows


class _StopPrefetch(Exception):
    pass


def _planned_models(record: dict) -> tuple[str, ...]:
    steps = catalog.plan(
        record["task"],
        record["tier"],
        record.get("isolate", False),
        record.get("lead_back", False),
        record.get("mode", "balanced"),
        record.get("stems"),
    )
    return tuple(dict.fromkeys(model_id for step in steps for model_id in step.models))


def _worker_session(target, inbox, outbox, start):
    if start is not None:
        # Windows must associate the worker before it can create any encoders.
        if not start.wait(10.0):
            return
    elif hasattr(os, "setsid"):
        with contextlib.suppress(OSError):
            os.setsid()
    target(inbox, outbox)


class Supervisor:
    """Owns the worker and its encoders; restarts after a cancel or a crash."""

    def __init__(self, target: Callable | None = None):
        self._target = target
        self._ctx = multiprocessing.get_context("spawn")
        self._stop_lock = threading.RLock()
        self.process = None
        self._windows_job = None
        self.inbox = None
        self.outbox = None
        self.device: dict | None = None
        self.fatal: dict | None = None

    def _start(self) -> None:
        if self._target is None:
            from .engine import worker_main

            self._target = worker_main
        self.inbox = self._ctx.Queue()
        self.outbox = self._ctx.Queue()
        start = self._ctx.Event() if os.name == "nt" else None
        self.process = self._ctx.Process(
            target=_worker_session, args=(self._target, self.inbox, self.outbox, start), daemon=True
        )
        self.process.start()
        if start is not None:
            try:
                from .processes import WindowsWorkerJob

                # The sentinel is this worker's Windows process handle, not a reused PID.
                self._windows_job = WindowsWorkerJob(self.process.sentinel)
            except OSError:
                logging.getLogger(__name__).warning("Could not contain this worker's encoders", exc_info=True)
            finally:
                start.set()

    def alive(self) -> bool:
        with self._stop_lock:
            return self.process is not None and self.process.is_alive()

    def probe(self) -> dict | None:
        """The device a new worker would report, if known without starting one."""
        return hardware.probe()

    def remember(self, device: dict) -> None:
        hardware.remember(device)

    def ensure(self) -> None:
        with self._stop_lock:
            if not self.alive():
                if self.process is not None:
                    self.kill()
                self._start()

    def send(self, request: dict) -> None:
        with self._stop_lock:
            self.ensure()
            self.inbox.put(request)

    def set_paused(self, key: str, paused: bool) -> None:
        # A late control must never start a replacement worker after cancel or shutdown.
        with self._stop_lock:
            if self.alive():
                self.inbox.put({"kind": "pause", "key": key, "paused": paused})

    def receive(self, timeout: float) -> dict | None:
        try:
            return self.outbox.get(timeout=timeout)
        except queue.Empty:
            return None

    def kill(self) -> None:
        with self._stop_lock:
            process, job = self.process, self._windows_job
            if job is not None:
                try:
                    job.stop()
                except OSError:
                    logging.getLogger(__name__).warning("Could not stop the encoder group", exc_info=True)
                self._windows_job = None
            if process is not None:
                if hasattr(os, "killpg") and process.is_alive():
                    # Only signal a private group created by this live worker; never our own group.
                    pid = process.pid
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        if os.getpgid(pid) == pid:
                            os.killpg(pid, signal.SIGKILL)
                process.kill()
                process.join(5)
            self.process = None

    def stop(self) -> None:
        # App shutdown can coincide with an idle worker retiring.
        with self._stop_lock:
            if self.alive():
                self.inbox.put(None)
                self.process.join(3)
            self.kill()

    def retire(self) -> None:
        # Only the queue loop retires an idle worker. Unlike a shutdown
        # during a job, no send or receive can still be using these pipes.
        self.stop()
        self.inbox = self.outbox = None


class Jobs:
    def __init__(self, root: Path | None = None, supervisor: Supervisor | None = None):
        self.root = root or paths.jobs_dir()
        self.root.mkdir(parents=True, exist_ok=True)
        self.supervisor = supervisor or Supervisor()
        self.lock = threading.Condition()
        self._listeners: set[Callable[[], None]] = set()
        self.records: dict[str, dict] = {}
        self.downloads: dict[str, dict] = {}
        self.pending: deque[tuple[str, str]] = deque()
        self.version = 0
        self.tick = 0
        self.current: str | None = None
        self.cancel_requested = False
        self.pause_requested = False
        self.opened: dict = {"seq": 0, "paths": [], "error": None}
        self.prefetching: set[str] = set()
        self._stopping = False
        # a warm-up was asked for; the queue loop starts the worker so only it manages the process
        self._warm = False
        # the running worker has sent its ready or fatal message
        self._greeted = False
        self.session_started = _now()
        self._oldest_created = float("-inf")  # establish a lower bound on the first sweep
        self._load()
        self._thread = threading.Thread(target=self._loop, name="split-supervisor", daemon=True)

    def start(self) -> None:
        self.sweep(startup=True)
        # A device remembered from an earlier launch lets torch wait for the first staged
        # file; without one, warm the worker so the device is known before the first job.
        known = self.supervisor.probe()
        if known is None:
            self.supervisor.ensure()
        else:
            self.supervisor.device = known
        self._thread.start()

    def warm(self) -> None:
        """Start the worker ahead of a likely job, so torch loads while settings are picked."""
        with self.lock:
            self._warm = True
            # Also restarts an idle worker's retirement countdown.
            self.lock.notify_all()

    def stop(self) -> None:
        with self.lock:
            self._stopping = True
            self._notify()
        self.supervisor.stop()

    # records

    def _load(self) -> None:
        for job_file in self.root.glob("*/job.json"):
            try:
                record = json.loads(job_file.read_text())
            except (OSError, ValueError):
                continue
            if record.get("status") in ACTIVE:
                record.update(status="error", error=INTERRUPTED, error_kind="interrupted")
            self.records[record["id"]] = record

    def _save(self, record: dict, *, new: bool = False) -> None:
        job_dir = self.root / record["id"]
        job_dir.mkdir(parents=True, exist_ok=not new)
        temporary = job_dir / "job.json.tmp"
        try:
            temporary.write_text(json.dumps(record))
            temporary.replace(job_dir / "job.json")
        except OSError:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
                if new:
                    job_dir.rmdir()
            raise

    def _notify(self) -> None:
        self.lock.notify_all()
        # One wake per listener, even if a batch publishes many changes
        # before the HTTP loop gets a chance to take its next snapshot.
        while self._listeners:
            wake = self._listeners.pop()
            wake()

    def _changed(self) -> None:
        self.version += 1
        self._notify()

    def _progressed(self) -> None:
        self.tick += 1
        self._notify()

    def touch(self) -> None:
        """Wake event listeners when something outside the queue changed what the page shows."""
        with self.lock:
            self._changed()

    def busy(self, *, include_downloads: bool = True) -> bool:
        with self.lock:
            if any(r["status"] in ACTIVE for r in self.records.values()):
                return True
            return include_downloads and any(d["status"] in ACTIVE for d in self.downloads.values())

    def submit(self, spec: dict, *, upload: Path | None = None) -> dict:
        """On failure discard only a fresh inbox copy passed via upload."""
        if upload is not None:
            if upload.parent != self.root / "uploads":
                raise ValueError("Expected a staged upload")
            spec = {**spec, "source": str(upload), "owns_source": True}
        record = {
            "id": uuid.uuid4().hex[:12],
            "name": spec["name"],
            "source": spec["source"],
            "owns_source": spec.get("owns_source", False),
            "task": spec["task"],
            "tier": spec["tier"],
            "isolate": spec.get("isolate", False),
            "lead_back": spec.get("lead_back", False),
            "mode": spec.get("mode", "balanced"),
            "stems": list(spec["stems"]),
            "format": spec["format"],
            "status": "queued",
            "phase": "queued",
            "detail": "Waiting",
            "fraction": 0.0,
            "phase_fraction": None,
            "error": None,
            "error_kind": None,
            "outputs": {},
            "duration": None,
            "created": _now(),
            "started": None,
            "finished": None,
        }
        with self.lock:
            # A full disk must not leave a runnable job behind an unsuccessful
            # request. Only the new inbox copy is ours to discard, never the input.
            try:
                self._save(record, new=True)
            except OSError:
                if upload is not None:
                    with contextlib.suppress(OSError):
                        upload.unlink(missing_ok=True)
                raise
            self.records[record["id"]] = record
            self._oldest_created = min(self._oldest_created, record["created"])
            self.pending.append(("job", record["id"]))
            self._changed()
        return dict(record)

    def retry(self, job_id: str) -> dict:
        old = self.get(job_id)
        if old is None:
            raise KeyError(job_id)
        if old["status"] in ACTIVE:
            raise RuntimeError("This job is still in the queue")
        if not old["owns_source"]:
            return self.submit(old)
        source = Path(old["source"])
        if not source.exists():
            raise FileNotFoundError("The uploaded file for this job was cleaned up, add it again")
        # the retry gets its own copy, so removing either job leaves the other its input
        return self.submit(old, upload=self.store_upload(source))

    def store_upload(self, source: Path) -> Path:
        inbox = self.root / "uploads"
        inbox.mkdir(exist_ok=True)
        dest = inbox / f"{uuid.uuid4().hex}{source.suffix}"
        # No job owns the file yet. Don't leave a partial upload on disk
        # when copying a stem or retry input fails midway.
        with TemporaryDirectory(dir=inbox) as folder:
            partial = Path(folder) / "input"
            shutil.copyfile(source, partial)
            partial.replace(dest)
        return dest

    def get(self, job_id: str) -> dict | None:
        with self.lock:
            record = self.records.get(job_id)
            return dict(record) if record else None

    def _ordered(self) -> list[dict]:
        # Live records: callers hold the lock and copy only the rows they return.
        return sorted(self.records.values(), key=itemgetter("created"), reverse=True)

    def list(self) -> list[dict]:
        with self.lock:
            return [r.copy() for r in self._ordered()]

    def export_jobs(self) -> list[dict]:
        """Oldest first so later exports of the same name get the suffix."""
        with self.lock:
            # Keep only the fields needed during a potentially long copy.
            # Reverse the existing order to preserve ties in creation time.
            return [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "format": r["format"],
                    "outputs": r["outputs"],
                    "status": "done",
                }
                for r in reversed(self._ordered())
                if r["status"] == "done"
            ]

    def job_dir(self, job_id: str) -> Path:
        return self.root / job_id

    def cancel(self, job_id: str) -> bool:
        with self.lock:
            record = self.records.get(job_id)
            if record is None or record["status"] not in ACTIVE:
                return False
            if record["status"] == "queued":
                self.pending = deque(item for item in self.pending if item != ("job", job_id))
                self._finish(record, "cancelled")
            else:
                self.cancel_requested = True
                self._notify()
            return True

    def set_paused(self, job_id: str, paused: bool) -> bool:
        with self.lock:
            if self.current != job_id or self.cancel_requested or self._stopping:
                return False
            if self.pause_requested != paused:
                self.pause_requested = paused
                self._pause_changed(self.records[job_id])
            return True

    def _pause_changed(self, record: dict) -> None:
        # Keep the running status and the latest progress; this is a live overlay,
        # not a new job or a state that can be recovered after app shutdown.
        acknowledged = "paused_at" in record
        if self.pause_requested:
            record["pause_state"] = "paused" if acknowledged else "pausing"
        elif acknowledged:
            record["pause_state"] = "resuming"
        else:
            record.pop("pause_state", None)
        self._changed()

    def delete(self, job_id: str) -> bool:
        with self.lock:
            record = self.records.get(job_id)
            if record is None:
                return False
            if record["status"] in ACTIVE:
                raise RuntimeError("Cancel the job before deleting it")
            del self.records[job_id]
            self._changed()
        self._discard(record)
        return True

    def clear_finished(self) -> int:
        with self.lock:
            doomed = [r for r in self.records.values() if r["status"] in FINISHED]
            for record in doomed:
                del self.records[record["id"]]
            if doomed:
                self._changed()
        for record in doomed:
            self._discard(record)
        return len(doomed)

    def _discard(self, record: dict) -> None:
        shutil.rmtree(self.root / record["id"], ignore_errors=True)
        if record.get("owns_source"):
            Path(record["source"]).unlink(missing_ok=True)

    def download(self, model_id: str) -> None:
        with self.lock:
            if self.downloads.get(model_id, {}).get("status") in ACTIVE:
                return
            self.downloads[model_id] = {"status": "queued", "fraction": 0.0, "error": None}
            self.pending.append(("download", model_id))
            self._changed()

    def wait(self, seen: tuple[int, int], timeout: float) -> tuple[int, int]:
        """Block until the job list changes or progress moves; returns (version, tick)."""
        with self.lock:
            if (self.version, self.tick) == seen:
                self.lock.wait(timeout)
            return self.version, self.tick

    async def wait_async(self, seen: tuple[int, int], timeout: float | None) -> tuple[int, int]:
        """Wait for a stream update without parking a thread after a disconnect."""
        import asyncio

        with self.lock:
            if (self.version, self.tick) != seen:
                return self.version, self.tick
            loop = asyncio.get_running_loop()
            ready = asyncio.Event()

            def wake() -> None:
                # The worker may finish as the HTTP loop shuts down.
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(ready.set)

            self._listeners.add(wake)
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ready.wait(), timeout)
        finally:
            with self.lock:
                self._listeners.discard(wake)
                current = self.version, self.tick
        return current

    def progress(self) -> dict:
        """Just the moving numbers of running work, for the many updates between structural changes."""
        with self.lock:
            # The single supervisor sets and clears current under this lock.
            # Don't walk every queued and finished job on each progress tick.
            jobs = {}
            if self.current is not None:
                record = self.records[self.current]
                jobs[self.current] = {field: record.get(field) for field in PROGRESS}
            return {
                "jobs": jobs,
                "downloads": {
                    key: {"fraction": state["fraction"]}
                    for key, state in self.downloads.items()
                    if state["status"] == "running"
                },
            }

    def worker_status(self) -> tuple[dict | None, dict | None]:
        """Get just the worker state for /api/system, independent of queue length."""
        with self.lock:
            return self.supervisor.device, self.supervisor.fatal

    def snapshot(
        self, previous: dict[str, tuple[str, int]] | None = None, *, base: int | None = None
    ) -> dict:
        with self.lock:
            return {
                "version": self.version,
                "jobs": self.list() if previous is None else _compact_jobs(self._ordered(), previous, base),
                "downloads": dict(self.downloads),
                "device": self.supervisor.device,
                "fatal": self.supervisor.fatal,
                "opened": dict(self.opened),
            }

    def offer(self, files: list[str], error: str | None = None) -> None:
        """Files handed to the app from outside the page: drops, a second launch, open-with."""
        with self.lock:
            self.opened = {"seq": self.opened["seq"] + 1, "paths": list(files), "error": error}
            self._changed()

    def sweep(self, now: float | None = None, startup: bool = False) -> int:
        """Drop finished jobs older than a week; at startup also trim earlier sessions to the newest few."""
        now = now or _now()
        with self.lock:
            # Unless trimming an earlier session, no job could have expired
            # while even the oldest record is younger than the retention limit.
            if not startup and now - self._oldest_created <= KEEP_DAYS * 86400:
                return 0
            finished = sorted(
                (r for r in self.records.values() if r["status"] in FINISHED),
                key=lambda r: r["created"],
                reverse=True,
            )
            doomed = [
                r
                for i, r in enumerate(finished)
                if now - r["created"] > KEEP_DAYS * 86400
                or (startup and i >= KEEP_JOBS and r["created"] < self.session_started)
            ]
            for record in doomed:
                del self.records[record["id"]]
            self._oldest_created = min((r["created"] for r in self.records.values()), default=now)
            if doomed:
                self._changed()
        for record in doomed:
            self._discard(record)
        return len(doomed)

    def _finish(self, record: dict, status: str, **fields) -> None:
        for field in ("pause_state", "paused_at", "paused_seconds"):
            record.pop(field, None)
        record.update(status=status, phase=status, finished=_now(), **fields)
        if status == "done":
            record.update(fraction=1.0, detail="Done")
        elif status == "cancelled":
            record.update(detail="Cancelled")
        if record.get("owns_source") and status == "done":
            Path(record["source"]).unlink(missing_ok=True)
        self._save(record)
        self._changed()

    # supervisor loop

    def _next(self) -> tuple[str, str] | None:
        while True:
            with self.lock:
                if self._stopping:
                    return None
                if self.pending:
                    # the job's own request starts the worker if it is not running
                    self._warm = False
                    return self.pending.popleft()
                # Only the handshake of a worker started at launch or by warm() arrives
                # without a request. Submit, download, warm and stop wake this condition.
                worker = self.supervisor
                warm, self._warm = self._warm and worker.fatal is None and not worker.alive(), False
                if warm:
                    self._greeted = False
                elif worker.fatal is not None or not worker.alive():
                    self.lock.wait()
                    continue
                else:
                    ready = self._greeted
                    if ready and self.lock.wait_for(
                        lambda: self.pending or self._stopping or self._warm, IDLE_WORKER_SECONDS
                    ):
                        continue
            if warm:
                worker.ensure()
                continue
            if ready:
                # A drained queue keeps its warm model briefly, not for the lifetime
                # of the window. Keep the device label. Joining outside the lock
                # lets submissions queue up; send() restarts the worker on demand.
                worker.retire()
                continue
            event = worker.receive(0.5)
            if event is not None and event["type"] in ("ready", "fatal"):
                self._note(event)

    def _note(self, event: dict) -> None:
        with self.lock:
            self._greeted = True
            if event["type"] == "ready":
                self.supervisor.device = event["device"]
                self.supervisor.fatal = None
            else:
                self.supervisor.fatal = event
            self._changed()
        if event["type"] == "ready":
            self.supervisor.remember(event["device"])

    def _loop(self) -> None:
        while (item := self._next()) is not None:
            kind, key = item
            try:
                if kind == "job":
                    self._run_job(key)
                else:
                    self._run_download(key)
                self.sweep()
            except Exception:
                logging.getLogger(__name__).exception("the queue failed on %s %s", kind, key)
                self._abandon(kind, key, traceback.format_exc())

    def _discard_work(self, job_id: str) -> None:
        # Only the supervisor can finish a running job. Keep it running
        # (and thus undeletable) without blocking queue reads during cleanup.
        shutil.rmtree(self.job_dir(job_id) / "work", ignore_errors=True)

    def _publish(self, job_id: str, outputs: dict, original: str | None) -> None:
        """Only expose encoded files from a complete worker reply."""
        folder = self.job_dir(job_id)
        staged = folder / "work"
        required = set(outputs.values())
        if original:
            required.add(original)
        # Match direct children rather than constructing paths from a reply.
        names = required | {"peaks", "lossless"}
        found = {p.name: p for p in staged.iterdir() if p.name in names}
        if not required.issubset(found) or any(not found[name].is_file() for name in required):
            raise FileNotFoundError("Missing encoded output")
        with contextlib.ExitStack() as rollback:
            for name, path in found.items():
                target = folder / name
                if target.exists(follow_symlinks=False):
                    raise FileExistsError(target)
                path.rename(target)
                rollback.callback(target.rename, path)
            rollback.pop_all()

    def _abandon(self, kind: str, key: str, trace: str) -> None:
        """Fail the item that broke the loop, so the queue moves on instead of stalling for good."""
        # the worker may still be busy with the request, and the next one must not queue behind it
        self.supervisor.kill()
        if kind == "job":
            record = self.get(key)
            if record and record["status"] == "running":
                self._discard_work(key)
        with self.lock:
            self.current = None
            state = self.records.get(key) if kind == "job" else self.downloads.get(key)
            if state is None or state["status"] not in ACTIVE:
                return
            if kind == "job":
                # a full disk may be what broke the loop; the record is marked in memory before saving
                with contextlib.suppress(OSError):
                    self._finish(state, "error", error=INTERNAL, error_kind="internal")
                    (self.root / key / "error.log").write_text(trace, encoding="utf-8")
            else:
                state.update(status="error", error=INTERNAL)
            self._changed()

    def _exchange(self, request: dict, on_event: Callable[[dict], None]) -> dict:
        """Send one request and pump events until it ends, the worker dies, or a cancel lands."""
        self.supervisor.send(request)
        separation = request["kind"] == "separate"
        sent_pause = False
        while True:
            with self.lock:
                cancelled = self.cancel_requested
                paused = self.pause_requested if separation and not self._stopping else None
            if cancelled:
                self.supervisor.kill()
                return {"type": "cancelled"}
            if paused is not None and paused != sent_pause:
                self.supervisor.set_paused(request["key"], paused)
                sent_pause = paused
            event = self.supervisor.receive(0.25)
            if event is None:
                if not self.supervisor.alive():
                    self.supervisor.kill()
                    if self._stopping:
                        return {"type": "error", "kind": "interrupted", "message": INTERRUPTED}
                    return {"type": "error", "kind": "crash", "message": CRASHED}
                continue
            if event["type"] == "ready":
                self._note(event)
                continue
            if event["type"] == "fatal":
                self._note(event)
                self.supervisor.kill()
                return {"type": "error", "kind": event["kind"], "message": event["message"]}
            if event.get("key") != request["key"]:
                continue
            if event["type"] == "progress" or (separation and event["type"] == "pause"):
                on_event(event)
                continue
            return event

    def _run_job(self, job_id: str) -> None:
        with self.lock:
            record = self.records.get(job_id)
            if record is None or record["status"] != "queued":
                return
            record.update(status="running", phase="starting", detail="Starting", started=_now())
            # Cleared with the status change, so a control that sees "running" is never lost.
            self.cancel_requested = self.pause_requested = False
            self.current = job_id
            self._save(record)
            self._changed()
            # Encoders can leave partial stems, previews and lossless copies
            # when interrupted. Stage all worker writes under the same scratch
            # tree we already discard on cancellation, failure or a bad reply.
            staging = self.job_dir(job_id) / "work"
            request = {"kind": "separate", "key": job_id, "job_dir": str(staging), **record}
            upcoming = next((self.records[key] for kind, key in self.pending if kind == "job"), None)
        if upcoming is not None:
            self.prefetch(upcoming)

        def on_event(event: dict) -> None:
            with self.lock:
                if event["type"] == "pause":
                    if event["paused"]:
                        record["paused_at"] = _now()
                    elif (started := record.pop("paused_at", None)) is not None:
                        record["paused_seconds"] = record.get("paused_seconds", 0.0) + max(
                            0, _now() - started
                        )
                    self._pause_changed(record)
                    return
                for field in PROGRESS:
                    if event.get(field) is not None or field == "phase_fraction":
                        record[field] = event.get(field)
                self._progressed()

        result = self._exchange(request, on_event)
        completed = None
        if result["type"] == "done":
            completed = {
                "outputs": result["outputs"],
                "duration": result["duration"],
                "trim_db": result.get("trim_db", 0.0),
                "notes": result.get("notes", []),
                "original": result.get("original"),
            }
            self._publish(job_id, completed["outputs"], completed["original"])
        self._discard_work(job_id)
        with self.lock:
            self.current = None
            if completed is not None:
                self._finish(record, "done", **completed)
            elif result["type"] == "cancelled":
                self._finish(record, "cancelled")
            else:
                if trace := result.get("trace"):
                    (self.root / job_id / "error.log").write_text(trace, encoding="utf-8")
                self._finish(record, "error", error=result["message"], error_kind=result["kind"])

    def _run_download(self, model_id: str) -> None:
        with self.lock:
            state = self.downloads[model_id]
            state.update(status="running")
            self.cancel_requested = False
            self._changed()

        def on_event(event: dict) -> None:
            with self.lock:
                state["fraction"] = event.get("fraction") or 0.0
                self._progressed()

        result = self._exchange({"kind": "download", "key": f"model:{model_id}", "model": model_id}, on_event)
        with self.lock:
            if result["type"] == "done":
                state.update(status="done", fraction=1.0)
            elif result["type"] == "cancelled":
                state.update(status="cancelled")
            else:
                state.update(status="error", error=result["message"])
            self._changed()

    def prefetch(self, record: dict) -> None:
        """Fetch the weights the next job needs while the current one keeps the gpu busy."""
        for model_id in _planned_models(record):
            model = catalog.MODELS[model_id]
            with self.lock:
                if model_id in self.prefetching or not weights.missing_files(model, deep=False):
                    continue
                self.prefetching.add(model_id)
            threading.Thread(
                target=self._prefetch,
                args=(model, record.get("id")),
                name=f"split-prefetch-{model_id}",
                daemon=True,
            ).start()

    def _prefetch(self, model: catalog.Model, owner: str | None) -> None:
        checked = None

        def check(_written: int = 0, _total: int = 0) -> None:
            nonlocal checked
            with self.lock:
                if self._stopping:
                    raise _StopPrefetch
                if checked == self.version:
                    return
                checked = self.version
                # Only scan other consumers after the original request
                # ends or is removed, and only on queue changes, not each chunk.
                # A decode error can arrive before the first model is needed.
                record = self.records.get(owner) if owner is not None else None
                if owner is None or (record is not None and record["status"] in ACTIVE):
                    return
                if self.downloads.get(model.id, {}).get("status") in ACTIVE:
                    return
                if not any(
                    job["status"] in ACTIVE and model.id in _planned_models(job)
                    for job in self.records.values()
                ):
                    raise _StopPrefetch

        try:
            check()
            weights.fetch(model, check)
        except _StopPrefetch:
            # fetch closes the stream, releases the file lock and leaves its
            # partial subject to the same resume and hash checks as before.
            pass
        except Exception:
            # the job itself retries the download and reports whatever still fails
            logging.getLogger(__name__).warning("prefetching %s failed", model.id, exc_info=True)
        finally:
            with self.lock:
                self.prefetching.discard(model.id)

    def cancel_download(self, model_id: str) -> None:
        with self.lock:
            state = self.downloads.get(model_id)
            if state is None:
                return
            if state["status"] == "queued":
                self.pending = deque(item for item in self.pending if item != ("download", model_id))
                state.update(status="cancelled")
                self._changed()
            elif state["status"] == "running":
                self.cancel_requested = True
