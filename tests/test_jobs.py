import asyncio
import hashlib
import io
import json
import os
import select
import shutil
import signal
import subprocess
import threading
import time
import uuid
import wave
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import wait_for

from split import catalog, weights
from split.jobs import IDLE_WORKER_SECONDS, KEEP_JOBS, Jobs, Supervisor


def spec(source, **extra):
    return {
        "name": "song",
        "source": str(source),
        "task": "vocals",
        "tier": "best",
        "stems": ["vocals", "instrumental"],
        "format": "wav",
        **extra,
    }


def _echo(inbox, outbox):
    while (request := inbox.get(timeout=10)) is not None:
        outbox.put(request)


def _cancel_encoder_worker(inbox, outbox):
    outbox.put({"type": "ready", "device": {"kind": "cpu"}})
    while (request := inbox.get()) is not None:
        folder = Path(request["job_dir"])
        folder.mkdir(parents=True, exist_ok=True)
        if request["name"] == "after":
            outputs = {stem: f"{stem}.wav" for stem in request["stems"]}
            for name in outputs.values():
                shutil.copyfile(request["source"], folder / name)
            outbox.put(
                {
                    "type": "done",
                    "key": request["key"],
                    "outputs": outputs,
                    "original": None,
                    "duration": 12,
                }
            )
            continue
        command = [
            shutil.which("ffmpeg"),
            "-hide_banner",
            "-nostdin",
            "-y",
            "-re",
            "-i",
            request["source"],
            "-flush_packets",
            "1",
            str(folder / "partial.wav"),
        ]
        with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as encoder:
            temp = folder / "encoder.tmp"
            temp.write_text(str(encoder.pid))
            temp.replace(folder / "encoder.pid")
            encoder.wait(timeout=20)


@contextmanager
def _watch_encoder(pid):
    # Hold a handle to the exact child, not a process name or a potentially reused PID.
    if os.name == "nt":
        import ctypes as c
        from ctypes import wintypes as w

        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
        kernel.OpenProcess.restype = w.HANDLE
        kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
        kernel.WaitForSingleObject.restype = w.DWORD
        kernel.TerminateProcess.argtypes = (w.HANDLE, w.UINT)
        kernel.TerminateProcess.restype = w.BOOL
        kernel.CloseHandle.argtypes = (w.HANDLE,)
        kernel.CloseHandle.restype = w.BOOL
        handle = kernel.OpenProcess(0x00100001, False, pid)  # SYNCHRONIZE and TERMINATE
        if not handle:
            raise c.WinError()
        try:
            yield lambda seconds: kernel.WaitForSingleObject(handle, int(1000 * seconds)) == 0
        finally:
            if kernel.WaitForSingleObject(handle, 0) != 0:
                kernel.TerminateProcess(handle, 1)
                kernel.WaitForSingleObject(handle, 2000)
            kernel.CloseHandle(handle)
    else:
        handle = os.pidfd_open(pid)
        try:
            yield lambda seconds: bool(select.select([handle], [], [], seconds)[0])
        finally:
            if not select.select([handle], [], [], 0)[0]:
                signal.pidfd_send_signal(handle, signal.SIGKILL)
                select.select([handle], [], [], 2)
            os.close(handle)


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or (os.name != "nt" and not hasattr(os, "pidfd_open")),
    reason="requires FFmpeg and a process handle",
)
def test_cancel_stops_real_encoder_before_cleanup_and_the_next_job(tmp_path):
    source = tmp_path / "input.wav"
    with wave.open(str(source), "wb") as track:
        track.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
        track.writeframes(bytes(44100 * 12 * 2))
    jobs = Jobs(tmp_path / "jobs", Supervisor(target=_cancel_encoder_worker))
    jobs.start()
    try:
        first = jobs.submit(spec(source))["id"]
        work = jobs.job_dir(first) / "work"
        marker = work / "encoder.pid"
        partial = work / "partial.wav"
        deadline = time.monotonic() + 10
        while not (marker.is_file() and partial.is_file() and partial.stat().st_size > 44):
            assert time.monotonic() < deadline, "encoder did not start"
            time.sleep(0.02)
        with _watch_encoder(int(marker.read_text())) as finished:
            assert not finished(0)
            assert jobs.cancel(first)
            assert wait_for(jobs, first)["status"] == "cancelled"
            assert finished(1), "encoder escaped the cancelled worker"
            assert not work.exists(), "encoder held a staged output open"
        after = jobs.submit(spec(source, name="after"))["id"]
        assert wait_for(jobs, after)["status"] == "done"
        assert {file.name for file in jobs.job_dir(after).glob("*.wav")} == {"vocals.wav", "instrumental.wav"}
    finally:
        jobs.stop()
        jobs._thread.join(2)


def test_idle_retirement_drops_ipc_queues_and_restarts():
    worker = Supervisor(target=_echo)
    try:
        for index in range(2):
            request = {"key": str(index)}
            worker.send(request)
            assert worker.receive(10) == request
            worker.retire()
            assert not worker.alive()
            assert worker.inbox is worker.outbox is None
    finally:
        worker.stop()


def test_warm_worker_waits_once_per_idle_period(make_jobs, tmp_path, monkeypatch):
    jobs = make_jobs()
    waiting = threading.Event()
    timeouts = []
    wait = jobs.lock.wait

    def track_wait(timeout=None):
        if threading.current_thread() is jobs._thread:
            timeouts.append(timeout)
            waiting.set()
        return wait(timeout)

    monkeypatch.setattr(jobs.lock, "wait", track_wait)
    jobs.start()
    assert waiting.wait(2)
    assert jobs.supervisor.device["kind"] == "cpu"
    waiting.clear()
    record = jobs.submit(spec(tmp_path / "a.wav"))
    assert wait_for(jobs, record["id"])["status"] == "done"
    assert waiting.wait(2)
    assert timeouts == [IDLE_WORKER_SECONDS, IDLE_WORKER_SECONDS]
    jobs.stop()
    jobs._thread.join(2)
    assert not jobs._thread.is_alive()


def test_idle_worker_takes_new_submissions_while_retiring(make_jobs, tmp_path, monkeypatch):
    jobs = make_jobs()
    worker = jobs.supervisor
    monkeypatch.setattr("split.jobs.IDLE_WORKER_SECONDS", 0)
    retiring = threading.Event()
    release = threading.Event()
    retired = threading.Event()
    stop = worker.stop
    batches = []

    def retire():
        if threading.current_thread() is jobs._thread:
            batches.append(len(worker.requests))
            retiring.set()
            release.wait(5)
        stop()
        if len(batches) == 2:
            retired.set()

    monkeypatch.setattr(worker, "stop", retire)
    jobs.start()
    try:
        # Startup still reports the device, even when the first job comes much later.
        assert retiring.wait(2)
        assert jobs.snapshot()["device"]["kind"] == "cpu"
        ids = [jobs.submit(spec(tmp_path / name))["id"] for name in ("a.wav", "b.wav")]
    finally:
        release.set()
    assert retired.wait(5)
    assert batches == [0, 2]
    assert not worker.alive()
    assert [jobs.get(key)["status"] for key in ids] == ["done", "done"]
    assert jobs.snapshot()["device"]["kind"] == "cpu"
    third = jobs.submit(spec(tmp_path / "c.wav"))
    assert wait_for(jobs, third["id"])["status"] == "done"


def test_a_remembered_device_defers_the_worker_until_a_file_is_staged(make_jobs, tmp_path, monkeypatch):
    jobs = make_jobs()
    worker = jobs.supervisor
    known = {"kind": "cuda", "name": "GPU", "memory": 1, "note": ""}
    monkeypatch.setattr(worker, "probe", lambda: known)
    jobs.start()
    # the badge is filled at once, and torch stays unloaded
    assert jobs.snapshot()["device"] == known
    time.sleep(0.1)
    assert not worker.alive()
    jobs.warm()
    with jobs.lock:
        assert jobs.lock.wait_for(lambda: worker.device["kind"] == "cpu", timeout=5)
    # the worker's own answer replaces the remembered one and is kept for the next launch
    assert worker.alive()
    assert worker.remembered["kind"] == "cpu"
    record = jobs.submit(spec(tmp_path / "a.wav"))
    assert wait_for(jobs, record["id"])["status"] == "done"
    assert len(worker.requests) == 1


def test_warming_a_running_worker_restarts_its_idle_countdown(make_jobs, monkeypatch):
    jobs = make_jobs()
    worker = jobs.supervisor
    monkeypatch.setattr(worker, "probe", lambda: {"kind": "cpu", "name": "CPU", "memory": 0, "note": ""})
    timeouts = []
    wait_for_ = jobs.lock.wait_for

    def track(predicate, timeout=None):
        if threading.current_thread() is jobs._thread:
            timeouts.append(timeout)
        return wait_for_(predicate, timeout)

    monkeypatch.setattr(jobs.lock, "wait_for", track)
    retired = threading.Event()
    stop = worker.stop

    def retire():
        stop()
        retired.set()

    monkeypatch.setattr(worker, "stop", retire)
    jobs.start()
    jobs.warm()
    deadline = time.monotonic() + 5
    while len(timeouts) < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    jobs.warm()
    while len(timeouts) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert timeouts == [IDLE_WORKER_SECONDS, IDLE_WORKER_SECONDS]
    assert worker.alive() and not retired.is_set()


def test_warming_after_retirement_starts_one_worker(make_jobs, monkeypatch):
    jobs = make_jobs()
    worker = jobs.supervisor
    monkeypatch.setattr("split.jobs.IDLE_WORKER_SECONDS", 0)
    starts = []
    ensure = worker.ensure

    def counted():
        if not worker.alive():
            starts.append(time.monotonic())
        ensure()

    monkeypatch.setattr(worker, "ensure", counted)
    jobs.start()
    deadline = time.monotonic() + 5
    while (len(starts) < 1 or worker.alive()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(starts) == 1 and not worker.alive()
    jobs.warm()
    while (len(starts) < 2 or worker.alive()) and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    # a retired worker is not brought back by a stale request
    assert len(starts) == 2 and not worker.alive()


def test_warming_skips_an_engine_that_failed_to_start(make_jobs, monkeypatch):
    jobs = make_jobs()
    worker = jobs.supervisor
    monkeypatch.setattr(worker, "probe", lambda: {"kind": "cpu", "name": "CPU", "memory": 0, "note": ""})
    jobs.start()
    jobs._note({"type": "fatal", "kind": "init", "message": "broken"})
    jobs.warm()
    time.sleep(0.2)
    assert not worker.alive()
    assert jobs.snapshot()["fatal"]["message"] == "broken"


def test_idle_shutdown_does_not_interrupt_a_running_job(make_jobs, tmp_path, monkeypatch):
    jobs = make_jobs("hang")
    monkeypatch.setattr("split.jobs.IDLE_WORKER_SECONDS", 0)
    key = jobs.submit(spec(tmp_path / "a.wav"))["id"]
    jobs.start()
    wait_for(jobs, key, statuses=("running",))
    assert jobs.supervisor.alive()
    assert jobs.supervisor.kills == 0
    assert jobs.cancel(key)
    assert wait_for(jobs, key)["status"] == "cancelled"


def test_job_runs_to_done_and_persists(make_jobs, tmp_path):
    jobs = make_jobs()
    jobs.start()
    record = jobs.submit(spec(tmp_path / "a.wav"))
    done = wait_for(jobs, record["id"])
    assert done["status"] == "done"
    assert done["outputs"] == {"vocals": "vocals.wav", "instrumental": "instrumental.wav"}
    saved = json.loads((jobs.job_dir(record["id"]) / "job.json").read_text())
    assert saved["status"] == "done"
    assert jobs.snapshot()["device"]["kind"] == "cpu"


def test_jobs_run_one_at_a_time_in_order(make_jobs, tmp_path):
    jobs = make_jobs()
    jobs.start()
    ids = [jobs.submit(spec(tmp_path / f"{i}.wav"))["id"] for i in range(3)]
    for job_id in ids:
        wait_for(jobs, job_id)
    assert [r["key"] for r in jobs.supervisor.requests] == ids


def test_failure_keeps_message_and_kind(make_jobs, tmp_path):
    jobs = make_jobs("fail")
    jobs.start()
    record = wait_for(jobs, jobs.submit(spec(tmp_path / "a.wav"))["id"])
    assert record["status"] == "error"
    assert record["error_kind"] == "oom"


def test_worker_crash_is_reported(make_jobs, tmp_path):
    jobs = make_jobs("crash")
    jobs.start()
    record = wait_for(jobs, jobs.submit(spec(tmp_path / "a.wav"))["id"])
    assert record["status"] == "error"
    assert record["error_kind"] == "crash"


def test_cancel_running_kills_the_worker(make_jobs, tmp_path):
    jobs = make_jobs("hang")
    jobs.start()
    record = jobs.submit(spec(tmp_path / "a.wav"))
    wait_for(jobs, record["id"], statuses=("running",))
    assert jobs.cancel(record["id"])
    assert wait_for(jobs, record["id"])["status"] == "cancelled"
    assert jobs.supervisor.kills == 1


def test_cancel_queued_never_reaches_the_worker(make_jobs, tmp_path):
    jobs = make_jobs()
    record = jobs.submit(spec(tmp_path / "a.wav"))
    assert jobs.cancel(record["id"])
    jobs.start()
    assert jobs.get(record["id"])["status"] == "cancelled"
    assert not jobs.supervisor.requests


def test_interrupted_jobs_are_marked_on_reload(make_jobs, tmp_path):
    root = tmp_path / "jobs"
    first = make_jobs("hang", root=root)
    first.start()
    record = first.submit(spec(tmp_path / "a.wav"))
    wait_for(first, record["id"], statuses=("running",))
    reloaded = make_jobs(root=root)
    again = reloaded.get(record["id"])
    assert again["status"] == "error"
    assert again["error_kind"] == "interrupted"


def test_errors_clear_the_work_folder(make_jobs, tmp_path):
    jobs = make_jobs("fail")
    jobs.start()
    record = wait_for(jobs, jobs.submit(spec(tmp_path / "a.wav"))["id"])
    assert record["status"] == "error"
    assert not (jobs.job_dir(record["id"]) / "work").exists()


@pytest.mark.parametrize("reply", ["fail", "garbled", "crash", "hang"])
def test_failed_final_encode_drops_unpublished_outputs(make_jobs, tmp_path, monkeypatch, reply):
    jobs = make_jobs(reply)
    source = tmp_path / "input.wav"
    source.write_bytes(b"keep")
    key = jobs.submit(spec(source, format="mp3"))["id"]
    folder = jobs.job_dir(key)
    send = jobs.supervisor.send
    encoding = threading.Event()

    def partial(request):
        send(request)
        dest = Path(request["job_dir"])
        for name in ["vocals.mp3", "original.flac", "lossless/vocals.flac", "peaks/vocals.json"]:
            path = dest / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"partial")
        encoding.set()

    monkeypatch.setattr(jobs.supervisor, "send", partial)
    jobs.start()
    assert encoding.wait(3)
    if reply == "hang":
        assert not (folder / "vocals.mp3").exists()
        assert jobs.cancel(key)
    result = wait_for(jobs, key)
    assert result["status"] == ("cancelled" if reply == "hang" else "error")
    assert result["outputs"] == {}
    assert {p.name for p in folder.iterdir()} <= {"job.json", "error.log"}
    assert source.read_bytes() == b"keep"


@pytest.mark.parametrize("failure", ["collision", "rename", "missing"])
def test_unpublishable_stems_leave_no_partial_set(make_jobs, tmp_path, monkeypatch, failure):
    jobs = make_jobs()
    key = jobs.submit(spec(tmp_path / "song.wav", format="mp3"))["id"]
    folder = jobs.job_dir(key)
    previous = folder / "vocals.mp3"
    expected = {"job.json", "error.log"}
    if failure == "collision":
        previous.write_bytes(b"existing")
        expected.add(previous.name)
    elif failure == "rename":
        rename = Path.rename
        moved = []

        def interrupt(path, target):
            if target.parent == folder:
                if moved:
                    raise OSError("second rename failed")
                moved.append(path)
            return rename(path, target)

        monkeypatch.setattr(Path, "rename", interrupt)
    else:
        send = jobs.supervisor.send

        def missing(request):
            send(request)
            (Path(request["job_dir"]) / "original.flac").unlink()

        monkeypatch.setattr(jobs.supervisor, "send", missing)
    jobs.start()
    result = wait_for(jobs, key)
    assert result["status"] == "error" and not result["outputs"]
    assert {p.name for p in folder.iterdir()} == expected
    if failure == "collision":
        assert previous.read_bytes() == b"existing"
    if failure == "rename":
        assert moved


def test_a_broken_reply_fails_one_job_and_the_queue_goes_on(make_jobs, tmp_path):
    jobs = make_jobs("garbled")
    jobs.start()
    broken = wait_for(jobs, jobs.submit(spec(tmp_path / "a.wav"))["id"])
    assert (broken["status"], broken["error_kind"]) == ("error", "internal")
    assert "KeyError" in (jobs.job_dir(broken["id"]) / "error.log").read_text(encoding="utf-8")
    assert not (jobs.job_dir(broken["id"]) / "work").exists()
    jobs.supervisor.behaviour = "finish"
    assert wait_for(jobs, jobs.submit(spec(tmp_path / "b.wav"))["id"])["status"] == "done"


@pytest.mark.parametrize("reply", ["fail", "garbled"])
def test_failed_job_cleanup_keeps_queue_readable_and_retry_input(make_jobs, tmp_path, monkeypatch, reply):
    jobs = make_jobs(reply)
    source = tmp_path / "song.wav"
    source.write_bytes(b"fixture")
    upload = jobs.store_upload(source)
    record = jobs.submit(spec(source), upload=upload)
    key = record["id"]
    started = threading.Event()
    release = threading.Event()
    cleanup = jobs._discard_work

    def wait_for_cleanup(job_id):
        started.set()
        release.wait(5)
        cleanup(job_id)

    monkeypatch.setattr(jobs, "_discard_work", wait_for_cleanup)
    jobs.start()
    try:
        assert started.wait(3)
        assert jobs.lock.acquire(blocking=False)
        try:
            assert jobs.get(key)["status"] == "running"
            with pytest.raises(RuntimeError, match="Cancel"):
                jobs.delete(key)
        finally:
            jobs.lock.release()
    finally:
        release.set()
    assert wait_for(jobs, key)["status"] == "error"
    assert not (jobs.job_dir(key) / "work").exists()
    assert upload.read_bytes() == b"fixture"
    jobs.supervisor.behaviour = "finish"
    assert wait_for(jobs, jobs.retry(key)["id"])["status"] == "done"
    assert upload.read_bytes() == source.read_bytes()


def test_quitting_mid_job_reads_as_interrupted(make_jobs, tmp_path):
    jobs = make_jobs("hang")
    jobs.start()
    record = jobs.submit(spec(tmp_path / "a.wav"))
    wait_for(jobs, record["id"], statuses=("running",))
    jobs.stop()
    assert wait_for(jobs, record["id"])["error_kind"] == "interrupted"


def test_retry_and_delete(make_jobs, tmp_path):
    jobs = make_jobs("fail")
    jobs.start()
    first = wait_for(jobs, jobs.submit(spec(tmp_path / "a.wav"))["id"])
    second = jobs.retry(first["id"])
    assert second["id"] != first["id"]
    wait_for(jobs, second["id"])
    assert jobs.delete(first["id"])
    assert jobs.get(first["id"]) is None
    assert not jobs.job_dir(first["id"]).exists()


def test_a_retried_upload_keeps_its_input_when_the_old_job_goes(make_jobs, tmp_path):
    jobs = make_jobs("fail")
    jobs.start()
    upload = tmp_path / "upload.wav"
    upload.write_bytes(b"x")
    first = wait_for(jobs, jobs.submit(spec(upload, owns_source=True))["id"])
    second = jobs.retry(first["id"])
    assert second["source"] != first["source"]
    jobs.delete(first["id"])
    assert not upload.exists()
    assert Path(second["source"]).read_bytes() == b"x"


def test_interrupted_retry_copy_preserves_only_the_original_input(make_jobs, tmp_path, monkeypatch):
    jobs = make_jobs("fail")
    jobs.start()
    original = tmp_path / "input.wav"
    original.write_bytes(b"the entire original take")
    failed = wait_for(jobs, jobs.submit(spec(original, owns_source=True))["id"])

    def interrupted(source, dest):
        dest.write_bytes(source.read_bytes()[:3])
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr("split.jobs.shutil.copyfile", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            jobs.retry(failed["id"])
    assert not list((jobs.root / "uploads").iterdir())
    assert original.read_bytes() == b"the entire original take"
    retried = jobs.retry(failed["id"])
    assert Path(retried["source"]).read_bytes() == original.read_bytes()


def test_a_queued_job_cannot_be_retried(make_jobs, tmp_path):
    jobs = make_jobs()
    record = jobs.submit(spec(tmp_path / "a.wav"))
    with pytest.raises(RuntimeError):
        jobs.retry(record["id"])


def test_uploads_are_removed_with_their_job(make_jobs, tmp_path):
    jobs = make_jobs()
    jobs.start()
    upload = tmp_path / "upload.wav"
    upload.write_bytes(b"x")
    record = wait_for(jobs, jobs.submit(spec(upload, owns_source=True))["id"])
    assert not upload.exists()
    jobs.delete(record["id"])


def test_a_long_batch_keeps_every_job(make_jobs, tmp_path):
    jobs = make_jobs()
    jobs.start()
    ids = [jobs.submit(spec(tmp_path / f"{i}.wav"))["id"] for i in range(KEEP_JOBS + 5)]
    for job_id in ids:
        wait_for(jobs, job_id)
    assert len(jobs.list()) == KEEP_JOBS + 5
    old = jobs.list()[-1]
    assert jobs.sweep(now=old["created"] + 30 * 86400) == KEEP_JOBS + 5


def test_startup_trims_earlier_sessions_to_the_newest(make_jobs, tmp_path):
    root = tmp_path / "jobs"
    earlier = make_jobs(root=root)
    earlier.start()
    ids = [earlier.submit(spec(tmp_path / f"{i}.wav"))["id"] for i in range(KEEP_JOBS + 3)]
    for job_id in ids:
        wait_for(earlier, job_id)
    earlier.stop()
    later = make_jobs(root=root)
    later.start()
    assert {r["id"] for r in later.list()} == set(ids[3:])


def test_export_jobs_selects_finished_stems_including_creation_time_ties(make_jobs, tmp_path):
    jobs = make_jobs()
    for created, status in [(2, "done"), (1, "queued"), (1, "done"), (1, "error"), (2, "done")]:
        key = jobs.submit(spec(tmp_path / "song.wav"))["id"]
        jobs.records[key].update(created=created, status=status, outputs={"vocals": "vocals.wav"})
    rows = jobs.export_jobs()
    assert [r["id"] for r in rows] == [r["id"] for r in reversed(jobs.list()) if r["status"] == "done"]
    assert all(set(r) == {"id", "status", "name", "format", "outputs"} for r in rows)
    jobs.records[rows[0]["id"]]["name"] = "changed"
    assert rows[0]["name"] == "song"


def test_progress_moves_the_tick_and_leaves_the_list_alone(make_jobs, tmp_path):
    jobs = make_jobs("hang")
    jobs.start()
    record = jobs.submit(spec(tmp_path / "a.wav"))
    wait_for(jobs, record["id"], statuses=("running",))
    deadline = time.monotonic() + 5
    while jobs.progress()["jobs"].get(record["id"], {}).get("fraction") != 0.5:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    seen = (jobs.version, jobs.tick)
    jobs.supervisor.events.put({"type": "progress", "key": record["id"], "phase": "encode", "fraction": 0.8})
    version, tick = jobs.wait(seen, 5.0)
    assert version == seen[0] and tick > seen[1]
    assert jobs.progress()["jobs"][record["id"]]["phase"] == "encode"


def test_progress_does_not_scan_queue_or_history(make_jobs, tmp_path):
    class IndexedRecords(dict):
        def items(self):
            pytest.fail("progress should read only the current job")

    jobs = make_jobs("hang")
    jobs.records = IndexedRecords(jobs.records)
    first, second = [jobs.submit(spec(tmp_path / name))["id"] for name in ("a.wav", "b.wav")]
    assert jobs.progress()["jobs"] == {}
    jobs.start()
    wait_for(jobs, first, statuses=("running",))
    assert list(jobs.progress()["jobs"]) == [first]
    assert jobs.cancel(first)
    wait_for(jobs, second, statuses=("running",))
    assert list(jobs.progress()["jobs"]) == [second]
    assert jobs.cancel(second)
    wait_for(jobs, second)
    assert jobs.progress()["jobs"] == {}


def test_snapshot_copies_mutable_rows_and_never_alters_queue(make_jobs):
    jobs = make_jobs()
    previous = {}
    queued = {"id": "a", "status": "queued", "created": 3}
    running = {"id": "b", "status": "running", "created": 1, "fraction": 0.1}
    jobs.records = {"b": running, "a": queued}
    first = jobs.snapshot(previous)["jobs"]
    assert first == jobs.list() == [queued, running]
    assert all(row is not jobs.records[row["id"]] for row in first)

    running["fraction"] = 0.5
    changed = jobs.snapshot(previous)["jobs"]
    assert changed == [0, running]
    assert first[1]["fraction"] == 0.1
    queued["status"] = "cancelled"
    running.update(status="error", error="failed")
    assert jobs.snapshot(previous)["jobs"] == [queued, running]
    assert jobs.snapshot(previous)["jobs"] == [0, 1]
    assert jobs.snapshot()["jobs"] == [queued, running]
    assert changed[1]["status"] == "running"


@pytest.mark.prefetch
@pytest.mark.parametrize("outcome", ["cancelled", "error"])
def test_unused_prefetch_keeps_a_resumable_untrusted_partial(make_jobs, tmp_path, monkeypatch, outcome):
    jobs = make_jobs("fail")
    owner = jobs.submit(spec(tmp_path / "song.wav", task="karaoke", stems=["lead"]))
    if outcome == "cancelled":
        jobs.submit(spec(tmp_path / "other.wav"))  # unrelated work must not keep this transfer alive
    data = bytes(range(256)) * 4
    file = catalog.WeightFile(
        "test.bin", "https://fixture.invalid/test.bin", len(data), hashlib.sha256(data).hexdigest()
    )
    model = replace(catalog.MODELS["karaoke-anvuew"], files=(file,))
    monkeypatch.setitem(catalog.MODELS, model.id, model)
    monkeypatch.setattr(weights, "CHUNK", 256)
    requests = []

    class Response(io.BytesIO):
        status = 200

        def readinto(self, block):
            count = super().readinto(block)
            if self.tell() == 256 and len(requests) == 1:
                if outcome == "cancelled":
                    jobs.cancel(owner["id"])
                else:
                    # The next job can fail before asking the worker for these weights.
                    jobs.start()
                    wait_for(jobs, owner["id"])
            return count

    def serve(request, **_kwargs):
        assert request.full_url == file.url
        requests.append(request.get_header("Range"))
        response = Response(data)
        if requests[-1] == "bytes=256-":
            response.status = 206
            response.seek(256)
        return response

    monkeypatch.setattr(weights.urllib.request, "urlopen", serve)
    finished = threading.Event()
    prefetch = jobs._prefetch

    def tracked(*args):
        try:
            prefetch(*args)
        finally:
            finished.set()

    monkeypatch.setattr(jobs, "_prefetch", tracked)
    jobs.prefetch(owner)
    assert finished.wait(5)
    assert jobs.get(owner["id"])["status"] == outcome
    assert not jobs.prefetching
    assert requests == [None]
    target = weights.file_path(file)
    part = target.with_suffix(".bin.part")
    assert part.read_bytes() == data[:256]
    assert not target.exists()
    assert weights.missing_files(model) == [file]
    weights.fetch(model)
    assert requests == [None, "bytes=256-"]
    assert not part.exists()
    assert not weights.missing_files(model)
    assert target.read_bytes() == data


@pytest.mark.parametrize("consumer", ["job", "download", "none", "shutdown"])
@pytest.mark.parametrize("outcome", ["deleted", "error"])
def test_prefetch_stops_only_when_no_longer_needed(make_jobs, tmp_path, monkeypatch, consumer, outcome):
    jobs = make_jobs()
    request = spec(tmp_path / "song.wav", task="karaoke", stems=["lead"])
    owner = jobs.submit(request)
    model = catalog.MODELS["karaoke-anvuew"]
    if consumer == "job":
        other = jobs.submit(request)
    if consumer == "download":
        jobs.download(model.id)
    checkpoints = []

    def fetch(model, progress):
        checkpoints.append(0)
        if consumer == "shutdown":
            jobs.stop()
        elif outcome == "error":
            with jobs.lock:
                jobs._finish(jobs.records[owner["id"]], "error")
        else:
            jobs.cancel(owner["id"])
            jobs.delete(owner["id"])
        progress(1, 3)
        checkpoints.append(1)
        if consumer == "job":
            jobs.cancel(other["id"])
        if consumer == "download":
            jobs.cancel_download(model.id)
        progress(2, 3)
        checkpoints.append(2)

    monkeypatch.setattr(weights, "fetch", fetch)
    jobs._prefetch(model, owner["id"])
    assert checkpoints == ([0, 1] if consumer in ("job", "download") else [0])
    # Cancellation can also win before a background thread gets to start.
    jobs._prefetch(model, owner["id"])
    assert checkpoints == ([0, 1] if consumer in ("job", "download") else [0])


def test_failed_retry_metadata_keeps_the_old_input_and_no_ghost_job(make_jobs, tmp_path, monkeypatch):
    jobs = make_jobs()
    original = tmp_path / "input.wav"
    original.write_bytes(b"the entire original take")
    first = jobs.submit(spec(original, owns_source=True))
    assert jobs.cancel(first["id"])
    version = jobs.version
    replace = Path.replace

    def reject_metadata(path, target):
        if path.name == "job.json.tmp":
            raise OSError("disk full")
        return replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", reject_metadata)
        with pytest.raises(OSError, match="disk full"):
            jobs.retry(first["id"])
        with pytest.raises(OSError, match="disk full"):
            jobs.submit(spec(original, owns_source=True))
    assert jobs.version == version
    assert not jobs.pending
    assert [job["id"] for job in jobs.list()] == [first["id"]]
    assert not list((jobs.root / "uploads").iterdir())
    assert original.read_bytes() == b"the entire original take"
    recovered = jobs.retry(first["id"])
    assert Path(recovered["source"]).read_bytes() == original.read_bytes()


def test_submit_cannot_replace_an_existing_job_directory(make_jobs, tmp_path, monkeypatch):
    jobs = make_jobs()
    fixed = uuid.uuid4()
    monkeypatch.setattr(uuid, "uuid4", lambda: fixed)
    first = jobs.submit(spec(tmp_path / "a.wav"))
    metadata = jobs.job_dir(first["id"]) / "job.json"
    previous = metadata.read_bytes()
    with pytest.raises(FileExistsError):
        jobs.submit(spec(tmp_path / "b.wav"))
    assert metadata.read_bytes() == previous
    assert jobs.list() == [first]
    assert list(jobs.pending) == [("job", first["id"])]


def test_sweep_skips_young_history_but_expires_jobs_after_clock_changes(make_jobs, tmp_path, monkeypatch):
    from split import jobs as module

    now = 2_000_000.0
    monkeypatch.setattr(module, "_now", lambda: now)
    jobs = make_jobs()
    first = jobs.submit(spec(tmp_path / "old.wav"))
    assert jobs.cancel(first["id"])
    assert jobs.sweep(startup=True) == 0
    now += module.KEEP_DAYS * 86400

    class NoScan(dict):
        def values(self):
            pytest.fail("nothing can have expired yet")

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "records", NoScan(jobs.records))
        assert jobs.sweep() == 0  # exactly one week is retained
    active = jobs.submit(spec(tmp_path / "active.wav"))
    now += 1
    assert jobs.sweep() == 1
    assert jobs.get(first["id"]) is None
    assert jobs.get(active["id"]) == active

    # A clock rollback can put a newly submitted job before the last lower bound.
    present = now
    now -= module.KEEP_DAYS * 86400 + 1
    earlier = jobs.submit(spec(tmp_path / "earlier.wav"))
    now = present
    assert jobs.sweep() == 0  # never discard an active job
    assert jobs.cancel(earlier["id"])
    assert jobs.sweep() == 1
    assert jobs.list() == [active]


def test_first_sweep_handles_loaded_records_even_before_start(make_jobs, tmp_path):
    jobs = make_jobs()
    job = jobs.submit(spec(tmp_path / "old.wav"))
    assert jobs.cancel(job["id"])
    later = make_jobs(root=jobs.root)
    assert later.sweep(now=job["created"] + 30 * 86400) == 1
    assert later.list() == []


def test_async_wait_notifies_every_listener_and_releases_cancelled_ones(make_jobs):
    jobs = make_jobs()

    async def exercise():
        initial = await jobs.wait_async((-1, -1), 0)
        assert initial == (0, 0)
        assert await jobs.wait_async(initial, 0.001) == initial
        assert not jobs._listeners
        first, second, lost = [asyncio.create_task(jobs.wait_async(initial, 5)) for _ in range(3)]
        await asyncio.sleep(0)
        assert len(jobs._listeners) == 3
        lost.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lost
        assert len(jobs._listeners) == 2

        def publish():
            with jobs.lock:
                jobs._progressed()
                jobs._changed()
                jobs._progressed()

        await asyncio.to_thread(publish)
        assert await first == await second == (1, 2)
        assert not jobs._listeners
        assert await jobs.wait_async(initial, 0) == (1, 2)
        pending = asyncio.create_task(jobs.wait_async((1, 2), 5))
        await asyncio.sleep(0)
        await asyncio.to_thread(jobs._note, {"type": "ready", "device": {"kind": "cpu"}})
        assert await pending == (2, 2)
        assert not jobs._listeners

    asyncio.run(exercise())
