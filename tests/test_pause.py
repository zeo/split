"""Exercise pause controls through the desktop HTTP API and its spawned worker."""

import io
import json
import shutil
import threading
import time
import wave
from pathlib import Path
from queue import Queue

import pytest
import soundfile as sf
from starlette.testclient import TestClient

from split import engine
from split.job_control import WorkerPause, WorkerStopped
from split.jobs import Jobs, Supervisor
from split.server import create_app

TOKEN = "pause-test-token"


def _wait_for(check, description):
    deadline = time.monotonic() + 15
    while not (value := check()):
        assert time.monotonic() < deadline, description
        time.sleep(0.01)
    return value


class _FixtureRunner(engine.Runner):
    """Run the real pipeline around two controllable, deterministic model chunks."""

    def __init__(self):
        self.device = {"kind": "cpu"}

    def _ensure_weights(self, model, report):
        pass

    def separate(self, request, emit, **kwargs):
        self.gate = Path(request["source"]).with_suffix(".gate")
        return super().separate(request, emit, **kwargs)

    def _run_model(self, model, source, out, report, **kwargs):
        if self.gate.is_dir():
            for i in range(2):
                (self.gate / f"entered-{i}").touch()
                _wait_for((self.gate / f"finish-{i}").exists, f"fixture chunk {i} was not released")
                # The chunk is safe to pause now. Recheck until the fixture says
                # to start the next one; commands travel on a real process queue.
                done = (self.gate / f"leave-{i}").exists
                while not done():
                    report((i + 1) / 2)
                    time.sleep(0.01)
                report((i + 1) / 2)
        out.mkdir(parents=True)
        return {
            stem: Path(shutil.copyfile(source, out / f"{stem}.wav")) for stem in ("vocals", "instrumental")
        }


def _fixture_worker(inbox, outbox):
    engine.Runner = _FixtureRunner
    engine.worker_main(inbox, outbox)


class _RecordingSupervisor(Supervisor):
    def __init__(self):
        super().__init__(target=_fixture_worker)
        self.controls = []

    def set_paused(self, key: str, paused: bool) -> None:
        self.controls.append((key, paused))
        super().set_paused(key, paused)


def _tone(path, *, gate=False):
    with wave.open(str(path), "wb") as track:
        track.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
        # A non-silent deterministic 0.2-second source.
        track.writeframes(b"".join((i % 777 - 388).to_bytes(2, "little", signed=True) for i in range(8820)))
    if gate:
        path.with_suffix(".gate").mkdir()
    return path


def _post(client, path, **kwargs):
    response = client.post(path, headers={"x-split-token": TOKEN}, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def _enqueue(client, path):
    return _post(
        client,
        "/api/jobs",
        json={"paths": [str(path)], "task": "vocals", "stems": ["vocals"], "format": "wav"},
    )["jobs"][0]["id"]


def _job_when(jobs, job_id, **fields):
    def match():
        record = jobs.get(job_id)
        return record if record and all(record.get(key) == value for key, value in fields.items()) else None

    return _wait_for(match, f"{job_id} did not reach {fields}: {jobs.get(job_id)}")


def _finish_chunk(gate, i):
    (gate / f"finish-{i}").touch()


def _leave_chunk(gate, i):
    (gate / f"leave-{i}").touch()


def _assert_unpaused_after_finish(jobs, job_id):
    live = jobs.get(job_id)
    on_disk = json.loads((jobs.job_dir(job_id) / "job.json").read_text())
    for item in (live, on_disk):
        assert not {"pause_state", "paused_at", "paused_seconds"} & item.keys()


def test_worker_applies_commands_only_at_its_own_checkpoint():
    inbox, outbox = Queue(), Queue()
    drained = []
    worker = WorkerPause("song", inbox, outbox, lambda: drained.append(True))
    inbox.put({"kind": "pause", "key": "older", "paused": True})
    for paused in (False, True, True, False, False):
        inbox.put({"kind": "pause", "key": "song", "paused": paused})

    thread = threading.Thread(target=worker.checkpoint)
    thread.start()
    thread.join(2)
    assert not thread.is_alive() and outbox.empty()
    worker.checkpoint()
    assert [outbox.get_nowait()["paused"] for _ in range(2)] == [True, False]
    assert outbox.empty() and drained == [True]

    inbox.put({"kind": "pause", "key": "song", "paused": True})
    inbox.put(None)
    with pytest.raises(WorkerStopped):
        worker.checkpoint()
    assert outbox.get_nowait()["paused"] is True


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


@needs_ffmpeg
def test_desktop_pause_keeps_progress_queue_and_audio_through_repeated_toggles(tmp_path):
    source = _tone(tmp_path / "gated.wav", gate=True)
    gate = source.with_suffix(".gate")
    normal = _tone(tmp_path / "unpaused.wav")
    jobs = Jobs(tmp_path / "jobs", Supervisor(target=_fixture_worker))
    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as client:
        first = _enqueue(client, source)
        second = _enqueue(client, normal)
        url = f"/api/jobs/{first}"
        _wait_for((gate / "entered-0").exists, "first chunk did not start")
        assert client.post(f"{url}/pause").status_code == 403
        assert _post(client, f"/api/jobs/{second}/pause") == {"accepted": False}
        assert _post(client, f"{url}/pause") == {"accepted": True}
        assert client.get(url).json()["pause_state"] == "pausing"
        assert _post(client, f"{url}/resume") == {"accepted": True}
        assert _post(client, f"{url}/pause") == {"accepted": True}
        assert _post(client, f"{url}/pause") == {"accepted": True}

        _finish_chunk(gate, 0)
        paused = _job_when(jobs, first, pause_state="paused")
        assert paused["status"] == "running" and paused["phase_fraction"] == 0.5
        assert jobs.busy() and client.get(f"{url}/stems/vocals").status_code == 404
        _leave_chunk(gate, 0)
        time.sleep(0.075)
        assert not (gate / "entered-1").exists()
        assert client.get(url).json()["fraction"] == paused["fraction"]
        assert jobs.get(second)["status"] == "queued"
        assert (
            not {"pause_state", "paused_at"}
            & json.loads((jobs.job_dir(first) / "job.json").read_text()).keys()
        )

        assert _post(client, f"{url}/resume") == {"accepted": True}
        assert _post(client, f"{url}/resume") == {"accepted": True}
        _wait_for((gate / "entered-1").exists, "resumed worker did not reach the second chunk")
        resumed = _job_when(jobs, first, pause_state=None)
        assert resumed["paused_seconds"] > 0
        assert _post(client, f"{url}/pause") == {"accepted": True}
        _finish_chunk(gate, 1)
        _job_when(jobs, first, pause_state="paused")
        _leave_chunk(gate, 1)
        assert _post(client, f"{url}/resume") == {"accepted": True}

        _job_when(jobs, first, status="done")
        _job_when(jobs, second, status="done")
        assert _post(client, f"{url}/pause") == {"accepted": False}
        assert _post(client, f"{url}/resume") == {"accepted": False}
        _assert_unpaused_after_finish(jobs, first)

        paused_output = client.get(f"{url}/stems/vocals")
        normal_output = client.get(f"/api/jobs/{second}/stems/vocals")
        assert paused_output.status_code == normal_output.status_code == 200
        a, ar = sf.read(io.BytesIO(paused_output.content), dtype="int32")
        b, br = sf.read(io.BytesIO(normal_output.content), dtype="int32")
        assert ar == br == 44100 and (a == b).all() and (a != 0).any()
        assert (
            client.get(f"{url}/peaks/vocals").json() == client.get(f"/api/jobs/{second}/peaks/vocals").json()
        )

        # Simulate the pause control that was already in flight when a song
        # finished. It must not be interpreted as work or pause the next song.
        jobs.supervisor.set_paused(first, True)
        third = _enqueue(client, normal)
        _job_when(jobs, third, status="done")
        _assert_unpaused_after_finish(jobs, third)


@needs_ffmpeg
def test_cancelling_a_paused_job_cleans_scratch_and_unblocks_the_queue(tmp_path):
    source = _tone(tmp_path / "cancel.wav", gate=True)
    gate = source.with_suffix(".gate")
    jobs = Jobs(tmp_path / "jobs", Supervisor(target=_fixture_worker))
    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as client:
        first = _enqueue(client, source)
        second = _enqueue(client, _tone(tmp_path / "next.wav"))
        url = f"/api/jobs/{first}"
        _wait_for((gate / "entered-0").exists, "first chunk did not start")
        assert _post(client, f"{url}/pause") == {"accepted": True}
        _finish_chunk(gate, 0)
        _job_when(jobs, first, pause_state="paused")
        assert (jobs.job_dir(first) / "work").is_dir()
        assert _post(client, f"{url}/cancel") == {"cancelled": True}
        assert _post(client, f"{url}/resume") == {"accepted": False}
        _job_when(jobs, first, status="cancelled")
        assert not (jobs.job_dir(first) / "work").exists()
        assert client.get(f"{url}/stems/vocals").status_code == 404
        _assert_unpaused_after_finish(jobs, first)
        _job_when(jobs, second, status="done")


@needs_ffmpeg
def test_shutdown_releases_a_paused_worker_and_does_not_restore_it(tmp_path):
    source = _tone(tmp_path / "shutdown.wav", gate=True)
    gate = source.with_suffix(".gate")
    supervisor = _RecordingSupervisor()
    jobs = Jobs(tmp_path / "jobs", supervisor)
    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as client:
        job_id = _enqueue(client, source)
        _wait_for((gate / "entered-0").exists, "first chunk did not start")
        assert _post(client, f"/api/jobs/{job_id}/pause") == {"accepted": True}
        _finish_chunk(gate, 0)
        _job_when(jobs, job_id, pause_state="paused")

    jobs._thread.join(5)
    assert not jobs._thread.is_alive() and not supervisor.alive()
    assert supervisor.controls == [(job_id, True)]
    assert not (gate / "entered-1").exists()
    assert not (jobs.job_dir(job_id) / "work").exists()
    reloaded = Jobs(jobs.root)
    assert reloaded.get(job_id)["error_kind"] == "interrupted"
    _assert_unpaused_after_finish(reloaded, job_id)
