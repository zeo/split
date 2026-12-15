import queue
import shutil
import time
import types
import urllib.request
from pathlib import Path

import pytest

from split.jobs import FINISHED, Jobs


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("SPLIT_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    # queued jobs prefetch real weights; tests must never reach the network
    def refuse(*args, **kwargs):
        raise AssertionError("tests do not download")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)


@pytest.fixture(autouse=True)
def quiet_background(request, monkeypatch):
    # prefetch threads outlive the test and its offline patch, and free space depends on the machine
    if not request.node.get_closest_marker("prefetch"):
        monkeypatch.setattr(Jobs, "prefetch", lambda self, record: None)
    monkeypatch.setattr(shutil, "disk_usage", lambda folder: types.SimpleNamespace(free=1 << 40))


class FakeSupervisor:
    """Stands in for the worker process: answers requests from a queue, instantly."""

    def __init__(self, behaviour: str = "finish"):
        self.behaviour = behaviour
        self.events: queue.Queue = queue.Queue()
        self.device = None
        self.fatal = None
        self.running = False
        self.kills = 0
        self.requests: list[dict] = []

    def ensure(self) -> None:
        if not self.running:
            self.running = True
            self.events.put(
                {"type": "ready", "device": {"kind": "cpu", "name": "CPU", "memory": 0, "note": ""}}
            )

    def alive(self) -> bool:
        return self.running

    def probe(self):
        # like a first launch: nothing remembered, so the worker starts with the app
        return None

    def remember(self, device: dict) -> None:
        self.remembered = device

    def send(self, request: dict) -> None:
        self.ensure()
        self.requests.append(request)
        key = request["key"]
        if request["kind"] != "separate":
            self.events.put({"type": "done", "key": key})
            return
        # the engine keeps its intermediate files here until the job ends
        (Path(request["job_dir"]) / "work").mkdir(parents=True, exist_ok=True)
        self.events.put(
            {
                "type": "progress",
                "key": key,
                "phase": "separate",
                "detail": "Separating",
                "fraction": 0.5,
                "phase_fraction": 0.5,
            }
        )
        if self.behaviour == "hang":
            return
        if self.behaviour == "crash":
            self.running = False
            return
        if self.behaviour == "garbled":
            self.events.put({"type": "done", "key": key})
            return
        if self.behaviour == "fail":
            self.events.put(
                {"type": "error", "key": key, "kind": "oom", "message": "The GPU ran out of memory."}
            )
            return
        job_dir = Path(request["job_dir"])
        (job_dir / "peaks").mkdir(parents=True, exist_ok=True)
        outputs = {}
        for stem in request["stems"]:
            name = f"{stem}.{request['format']}"
            (job_dir / name).write_bytes(stem.encode() * 64)
            (job_dir / "peaks" / f"{stem}.json").write_text('{"duration": 1.0, "peak": [0.5], "rms": [0.2]}')
            outputs[stem] = name
            if request["format"] == "mp3":
                (job_dir / "lossless").mkdir(exist_ok=True)
                (job_dir / "lossless" / f"{stem}.flac").write_bytes(stem.encode() * 96)
        (job_dir / "original.flac").write_bytes(b"mix" * 64)
        (job_dir / "peaks" / "original.json").write_text('{"duration": 1.0, "peak": [0.9], "rms": [0.4]}')
        self.events.put(
            {"type": "done", "key": key, "outputs": outputs, "original": "original.flac", "duration": 1.0}
        )

    def receive(self, timeout: float):
        try:
            return self.events.get(timeout=min(timeout, 0.05))
        except queue.Empty:
            return None

    def kill(self) -> None:
        self.running = False
        self.kills += 1
        while not self.events.empty():
            self.events.get_nowait()

    def stop(self) -> None:
        self.running = False

    def retire(self) -> None:
        self.stop()


@pytest.fixture
def make_jobs(tmp_path):
    started = []

    def build(behaviour: str = "finish", root: Path | None = None) -> Jobs:
        jobs = Jobs(root or tmp_path / "jobs", FakeSupervisor(behaviour))
        started.append(jobs)
        return jobs

    yield build
    for jobs in started:
        jobs.stop()


def wait_for(jobs: Jobs, job_id: str, statuses=FINISHED, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with jobs.lock:
            seen = jobs.version, jobs.tick
            record = jobs.get(job_id)
        if record and record["status"] in statuses:
            return record
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        # The existing wait rechecks the version before blocking. Keep the
        # 20ms poll as a fallback for test-only mutations without a notification.
        jobs.wait(seen, min(remaining, 0.02))
    raise AssertionError(f"{job_id} stuck at {jobs.get(job_id)}")
