import asyncio
import io
import json
import os
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, aclosing
from pathlib import Path
from tempfile import SpooledTemporaryFile
from unittest.mock import AsyncMock
from urllib.parse import unquote

import numpy as np
import pytest
import soundfile as sf
from conftest import wait_for
from starlette import formparsers
from starlette.datastructures import FormData, UploadFile
from starlette.testclient import TestClient

from split import server
from split.jobs import _compact_jobs
from split.server import create_app, safe_name

TOKEN = "test-token"


@pytest.fixture
def client(make_jobs):
    jobs = make_jobs()
    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as test_client:
        test_client.jobs = jobs
        yield test_client


def authed(client, method, url, **kwargs):
    return client.request(method, url, headers={"x-split-token": TOKEN}, **kwargs)


def test_startup_migrates_known_legacy_models_without_discarding_custom_files(tmp_path, monkeypatch):
    legacy = tmp_path / "models_cache"
    legacy.mkdir()
    model = "BS-Roformer-SW.yaml"
    (legacy / model).write_text("known")
    custom = legacy / "custom.ckpt"
    custom.write_text("custom")
    monkeypatch.setattr(server.paths, "legacy_model_dirs", lambda: [legacy])
    monkeypatch.setattr(server.Jobs, "start", lambda self: None)
    monkeypatch.setattr(server.Jobs, "stop", lambda self: None)
    monkeypatch.setattr(server.Updates, "start", lambda self: None)
    monkeypatch.setattr(server.Updates, "stop", lambda self: None)
    app = create_app()

    async def startup():
        async with app.router.lifespan_context(app):
            assert (server.paths.models_dir() / model).read_text() == "known"
            assert not (legacy / model).exists()
            assert custom.read_text() == "custom"

    asyncio.run(startup())


def test_index_carries_the_session_token(client):
    page = client.get("/")
    assert page.status_code == 200
    assert f'<meta name="split-token" content="{TOKEN}">' in page.text


def test_only_opted_in_streams_reuse_unchanged_rows(client, tmp_path):
    song = tmp_path / "song.wav"
    song.write_bytes(b"x")
    body = {"paths": [str(song)], "task": "vocals"}
    job = authed(client, "POST", "/api/jobs", json=body).json()["jobs"][0]
    wait_for(client.jobs, job["id"])
    initial = client.get("/api/state").json()
    events = next(route.endpoint for route in client.app.routes if route.path == "/api/events")
    request = AsyncMock()
    request.is_disconnected.return_value = False

    async def read(stream):
        message = await anext(stream)
        assert message.startswith("data: ")
        return json.loads(message[6:])

    async def exercise():
        plain = (await events(request)).body_iterator
        compact = (await events(request, compact=True)).body_iterator
        both = (await events(request, compact=True, compact_offers=True)).body_iterator
        async with aclosing(plain), aclosing(compact), aclosing(both):
            assert await read(both) == await read(compact) == await read(plain) == initial
            client.jobs.offer(["next.wav"])
            full = await read(plain)
            reduced = await read(compact)
            assert await read(both) == reduced == full | {"jobs": [0]}
            assert full["jobs"][0]["id"] == job["id"]
            assert full["opened"]["paths"] == ["next.wav"]
            async with aclosing((await events(request, compact=True)).body_iterator) as again:
                assert await read(again) == full

            client.jobs.touch()
            current = await read(plain)
            assert await read(compact) == current | {"jobs": [0]}
            assert await read(both) == current | {"jobs": [0], "opened": full["opened"]["seq"]}

            client.jobs.offer([], error="Could not read the folder")
            failed = await read(plain)
            assert failed["opened"]["error"] == "Could not read the folder"
            assert await read(both) == failed | {"jobs": [0]}
            client.jobs.touch()
            current = await read(plain)
            assert await read(both) == current | {"jobs": [0], "opened": failed["opened"]["seq"]}
            fresh = (await events(request, compact=True, compact_offers=True)).body_iterator
            async with aclosing(fresh):
                assert await read(fresh) == current

    asyncio.run(exercise())


def test_sparse_events_only_patch_the_same_queue_on_the_same_stream(make_jobs, monkeypatch):
    jobs = make_jobs()
    monkeypatch.setattr(jobs, "start", lambda: None)
    rows = [{"id": str(i), "created": -i, "status": "queued"} for i in range(40)]
    jobs.records = {row["id"]: row for row in rows}
    request = AsyncMock()
    request.is_disconnected.return_value = False

    async def read(stream):
        return json.loads((await anext(stream)).removeprefix("data: "))

    async def exercise(events):
        async def open_stream(**options):
            return (await events(request, **options)).body_iterator

        options = {"compact": True, "compact_slots": True}
        old = await open_stream(compact=True)
        new = await open_stream(**options)
        async with aclosing(old), aclosing(new):
            first = await read(new)
            assert first == await read(old)
            assert first["jobs"] == rows
            rows[3]["status"] = "running"
            jobs.touch()
            current = await read(old)
            assert current["jobs"][3] == rows[3]
            assert current["jobs"][4] == 4
            patch = {"base": first["version"], "changes": [[3, rows[3]]]}
            assert await read(new) == current | {"jobs": patch}
            async with aclosing(await open_stream(**options)) as fresh:
                assert (await read(fresh))["jobs"] == rows

            # Fall back after a partial patch. Do not lose the running row.
            jobs.records.pop("38")
            jobs.records["other"] = rows[38] | {"id": "other"}
            jobs.touch()
            assert await read(new) == await read(old)
            for row in jobs.records.values():
                row["status"] = "cancelled"
            jobs.touch()
            assert await read(new) == await read(old)

    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as client:
        events = next(route.endpoint for route in client.app.routes if route.path == "/api/events")
        asyncio.run(exercise(events))


def test_compact_jobs_follow_reordering_transitions_and_removal():
    previous = {}
    queued = {"id": "a", "status": "queued"}
    done = {"id": "b", "status": "done"}
    running = {"id": "c", "status": "running", "fraction": 0.1}
    first = [queued, done, running]
    first = _compact_jobs(first, previous)
    assert first == [queued, done, running]

    later = running | {"fraction": 0.5}
    retry = queued | {"id": "d"}
    changed = [retry, later, done, queued]
    changed = _compact_jobs(changed, previous)
    assert changed == [retry, later, 1, 0]

    cancelled = queued | {"status": "cancelled"}
    failed = running | {"status": "error", "error": "failed"}
    final = [retry, failed, cancelled]
    final = _compact_jobs(final, previous)
    assert final == [0, failed, cancelled]
    assert _compact_jobs([], previous) == []
    assert not previous


def test_compact_jobs_forget_replaced_ids_even_when_the_length_stays_constant():
    previous = {}
    original = [{"id": str(i), "status": "queued"} for i in range(10)]
    assert _compact_jobs(original, previous) == original
    replacement = {"id": "new", "status": "done"}
    assert _compact_jobs([replacement, *original[1:]], previous) == [replacement, *range(1, 10)]
    assert len(previous) == 10
    # ID 0 wasn't in the last frame. Sending its old position would
    # make the UI show the replacement instead.
    assert _compact_jobs([original[0], original[5]], previous) == [original[0], 5]
    assert len(previous) == 2
    assert _compact_jobs([original[5], original[0]], previous) == [1, 0]
    assert _compact_jobs([], previous) == []
    assert not previous


def test_foreign_host_is_refused(client):
    assert client.get("/api/catalog", headers={"host": "evil.example"}).status_code == 400


def test_mutations_need_the_token(client, tmp_path):
    song = tmp_path / "song.wav"
    song.write_bytes(b"x")
    body = {"paths": [str(song)], "task": "vocals"}
    assert client.post("/api/jobs", json=body).status_code == 403
    assert client.post("/api/jobs", json=body, headers={"x-split-token": "nope"}).status_code == 403
    assert client.delete("/api/models/deux").status_code == 403
    assert client.post("/api/warm").status_code == 403


def test_staging_warms_the_engine(client, monkeypatch):
    calls = []
    monkeypatch.setattr(client.jobs, "warm", lambda: calls.append(True))
    assert authed(client, "POST", "/api/warm").json() == {"warming": True}
    assert calls == [True]


def test_errors_and_query_flags_keep_their_shape(client):
    # The token is checked before anything else, then flags, then the handler itself.
    assert client.post("/api/jobs/x/cancel?receipt=maybe").status_code == 403
    bad = client.get("/api/jobs/x/stems/vocals?download=maybe")
    assert bad.status_code == 422 and bad.json() == {"detail": "download must be true or false"}
    for flag in ("YES", "on", "T", "1", "off", "No", "f", "0"):
        missing = client.get(f"/api/jobs/x/stems/vocals?download={flag}")
        assert missing.status_code == 404 and missing.json() == {"detail": "No such job"}
    assert client.get("/no-such-file.js").json() == {"detail": "Not Found"}
    wrong = client.put("/api/jobs")
    assert wrong.status_code == 405 and wrong.json() == {"detail": "Method Not Allowed"}
    assert client.get("/api/catalog").headers["cache-control"] == "no-store"


def test_catalog_lists_tasks_models_and_download_state(client):
    data = client.get("/api/catalog").json()
    assert {t["id"] for t in data["tasks"]} >= {"vocals", "band6", "drums", "dereverb"}
    assert data["models"]["sw"]["present"] is False
    assert data["models"]["sw"]["missing"] == data["models"]["sw"]["size"]
    assert data["formats"] == ["wav", "flac", "mp3"]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"task": "nope"}, "Unknown task"),
        ({"task": "vocals", "tier": "legendary"}, "no 'legendary' tier"),
        ({"task": "vocals", "stems": ["drums"]}, "Pick stems"),
        ({"task": "vocals", "format": "ogg"}, "Format must be"),
        ({"task": "vocals", "mode": "loud"}, "Mode must be"),
        ({"task": "vocals", "lead_back": True, "stems": ["vocals"]}, "Pick stems"),
        ({"task": "vocals", "paths": []}, "Add at least one file"),
        ({"task": "vocals", "paths": ["Z:/definitely/missing.wav"]}, "does not exist"),
    ],
)
def test_job_validation(client, body, message):
    response = authed(client, "POST", "/api/jobs", json=body)
    assert response.status_code == 400
    assert message in response.json()["detail"]


def test_receipt_only_changes_the_reply_not_which_jobs_are_submitted(client, tmp_path):
    url = "/api/jobs?receipt=true"
    first, second = [str(song_in(tmp_path / name, name + ".wav")) for name in ("first", "second")]
    paths = {"task": "vocals", "paths": [first, second, first]}
    assert client.post(url, json=paths).status_code == 403
    assert authed(client, "POST", url, json={"task": "vocals", "paths": []}).status_code == 400
    booked = authed(client, "POST", url, json=paths).json()
    assert booked == {"first_id": booked["first_id"], "count": 2}
    assert wait_for(client.jobs, booked["first_id"])["source"] == first

    stem = {"job": booked["first_id"], "stem": "vocals"}
    mixed = authed(client, "POST", url, json={"task": "vocals", "paths": [second], "stems_of": [stem]}).json()
    assert mixed == {"first_id": mixed["first_id"], "count": 2}
    assert wait_for(client.jobs, mixed["first_id"])["source"] == second

    files = [("files", (f"upload-{i}.wav", b"RIFF", "audio/wav")) for i in range(3)]
    upload = authed(client, "POST", url, data={"task": "vocals"}, files=files).json()
    assert upload == {"first_id": upload["first_id"], "count": 3}
    assert wait_for(client.jobs, upload["first_id"])["name"] == "upload-0"
    queued = client.get("/api/state").json()["jobs"]
    assert sorted(j["name"] for j in queued) == [
        "first",
        "first (vocals)",
        "second",
        "second",
        "upload-0",
        "upload-1",
        "upload-2",
    ]


def test_path_job_round_trip(client, tmp_path):
    song = tmp_path / "My   Song.flac"
    song.write_bytes(b"x")
    created = authed(
        client,
        "POST",
        "/api/jobs",
        json={
            "paths": [str(song)],
            "task": "band4",
            "stems": ["drums", "vocals"],
            "format": "flac",
        },
    ).json()["jobs"]
    job = wait_for(client.jobs, created[0]["id"])
    assert job["name"] == "My Song"
    assert list(job["outputs"]) == ["vocals", "drums"]

    stem = client.get(f"/api/jobs/{job['id']}/stems/drums?download=true")
    assert stem.status_code == 200
    assert stem.headers["content-type"] == "audio/flac"
    assert "My Song - drums.flac" in unquote(stem.headers["content-disposition"])
    assert client.get(f"/api/jobs/{job['id']}/stems/bass").status_code == 404
    assert client.get(f"/api/jobs/{job['id']}/peaks/vocals").json()["peak"] == [0.5]

    archive = zipfile.ZipFile(io.BytesIO(client.get(f"/api/jobs/{job['id']}/zip").content))
    assert sorted(archive.namelist()) == ["My Song - drums.flac", "My Song - vocals.flac"]

    export = tmp_path / "export"
    export.mkdir()
    files = authed(client, "POST", f"/api/jobs/{job['id']}/export", json={"folder": str(export)}).json()[
        "files"
    ]
    assert sorted(p.name for p in export.iterdir()) == ["My Song - drums.flac", "My Song - vocals.flac"]
    assert len(files) == 2
    authed(client, "POST", f"/api/jobs/{job['id']}/export", json={"folder": str(export)})
    assert sorted(p.name for p in export.iterdir())[:2] == [
        "My Song (2) - drums.flac",
        "My Song (2) - vocals.flac",
    ]

    assert authed(client, "DELETE", f"/api/jobs/{job['id']}").json() == {"deleted": job["id"]}
    assert client.get(f"/api/jobs/{job['id']}").status_code == 404


def test_stem_zip_preserves_cached_bytes_and_file_metadata(client, tmp_path):
    spec = {"paths": [str(song_in(tmp_path, "音楽.wav"))], "task": "band4"}
    job = wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    folder = client.jobs.job_dir(job["id"])
    url = f"/api/jobs/{job['id']}/zip"
    expected = io.BytesIO()
    lengths = [0, 1, 16384, 49159]
    rng = np.random.default_rng(42)
    with zipfile.ZipFile(expected, "w", zipfile.ZIP_STORED) as archive:
        for (stem, name), size in zip(job["outputs"].items(), lengths, strict=True):
            path = folder / name
            path.write_bytes(rng.bytes(size))
            archive.write(path, f"{job['name']} - {stem}.{job['format']}")

    assert client.get(url).content == expected.getvalue()
    (folder / job["outputs"]["vocals"]).write_bytes(b"changed after the archive was built")
    assert client.get(url).content == expected.getvalue()
    assert not list(folder.glob("stems.*.tmp"))


@pytest.mark.parametrize("zip64", [False, True])
def test_streamed_zip_shares_only_headers_and_can_resume_byte_for_byte(client, tmp_path, monkeypatch, zip64):
    spec = {"paths": [str(song_in(tmp_path, "音楽.wav"))], "task": "band4"}
    job = wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    folder = client.jobs.job_dir(job["id"])
    url = f"/api/jobs/{job['id']}/zip?stream=true"
    if zip64:
        monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 16384)

    def reference():
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w", zipfile.ZIP_STORED) as archive:
            for stem, name in job["outputs"].items():
                archive.write(folder / name, f"音楽 - {stem}.wav")
        return data.getvalue()

    lengths = [0, 1, server._ZIP_BLOCK, server._ZIP_BLOCK + 13]
    rng = np.random.default_rng(42)
    for name, size in zip(job["outputs"].values(), lengths, strict=True):
        (folder / name).write_bytes(rng.bytes(size))
    expected = reference()
    scans = []
    write = server._zip_stems

    def track(partial, *args):
        if isinstance(partial, server._ZipPlan):
            scans.append(partial)
        write(partial, *args)

    monkeypatch.setattr(server, "_zip_stems", track)
    with ThreadPoolExecutor(3) as pool:
        downloads = list(pool.map(client.get, [url] * 3))
    for response in [*downloads, client.get(url)]:
        assert response.content == expected
        assert response.headers["content-type"] == "application/zip"
        assert "音楽 - stems.zip" in unquote(response.headers["content-disposition"])
        assert int(response.headers["content-length"]) == len(expected)
    assert len(scans) == 1
    assert sum(len(p) for p in scans[0].parts.values() if isinstance(p, bytes)) == len(expected) - sum(
        lengths
    )
    assert not (folder / "stems.zip").exists()
    assert not list(folder.glob("stems.*.tmp"))

    changed = folder / job["outputs"]["vocals"]
    changed.write_bytes(b"edited")
    expected = reference()
    assert client.get(url).content == expected
    assert len(scans) == 2
    assert not (folder / "stems.zip").exists()
    resumed = client.get(url, headers={"Range": "bytes=17-"})
    assert resumed.status_code == 206
    assert resumed.content == expected[17:]
    assert (folder / "stems.zip").read_bytes() == expected
    changed.unlink()
    assert client.get(url).content == expected


@pytest.mark.parametrize("changed", [b"", b"same", b"longer"])
def test_streamed_zip_never_finishes_with_a_stale_crc(tmp_path, changed):
    job = {"name": "Song", "format": "wav", "outputs": {"vocals": "vocals.wav"}}
    path = tmp_path / "vocals.wav"
    path.write_bytes(b"song")
    plan = server._ZipPlan()
    server._zip_stems(plan, tmp_path, job)
    path.write_bytes(changed)
    with pytest.raises(OSError, match="ZIP download"):
        list(plan.chunks())


def test_streamed_zip_releases_the_open_stem_on_cancel(tmp_path, monkeypatch):
    job = {"name": "Song", "format": "wav", "outputs": {"vocals": "vocals.wav"}}
    path = tmp_path / "vocals.wav"
    path.write_bytes(b"x" * (server._ZIP_BLOCK + 1))
    plan = server._ZipPlan()
    server._zip_stems(plan, tmp_path, job)
    opened = []
    original = Path.open

    def track(target, *args, **kwargs):
        file = original(target, *args, **kwargs)
        if target == path:
            opened.append(file)
        return file

    async def cancel(message):
        if len(message.get("body", b"")) == server._ZIP_BLOCK:
            raise OSError("disconnected")

    monkeypatch.setattr(Path, "open", track)
    response = server._ZipStream(plan, {})
    with pytest.raises(OSError, match="disconnected"):
        asyncio.run(response.stream_response(cancel))
    assert len(opened) == 1 and opened[0].closed


def test_stem_zip_does_not_publish_a_partial_archive(client, tmp_path):
    spec = {"paths": [str(song_in(tmp_path, "Song.wav"))], "task": "vocals"}
    job = wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    folder = client.jobs.job_dir(job["id"])
    (folder / job["outputs"]["instrumental"]).unlink()
    with pytest.raises(FileNotFoundError):
        client.get(f"/api/jobs/{job['id']}/zip")
    assert not (folder / "stems.zip").exists()
    assert not list(folder.glob("stems.*.tmp"))


@pytest.mark.parametrize("fail_first", [False, True])
def test_concurrent_zip_misses_share_a_build_and_retry_after_failure(tmp_path, monkeypatch, fail_first):
    target = tmp_path / "stems.zip"
    job = {"name": "Song", "format": "wav", "outputs": {"vocals": "vocals.wav"}}
    (tmp_path / "vocals.wav").write_bytes(b"song")
    # Make all four clicks see a cold cache before any writer can publish.
    misses = threading.Barrier(4, timeout=10)
    caller = threading.local()
    is_file = Path.is_file

    def check(path):
        present = is_file(path)
        if path == target and not getattr(caller, "arrived", False):
            caller.arrived = True
            misses.wait()
        return present

    builds = []
    write = server._zip_stems

    def build(partial, folder, record):
        builds.append(partial)
        if fail_first and len(builds) == 1:
            partial.write_bytes(b"incomplete")
            raise OSError("interrupted")
        write(partial, folder, record)

    monkeypatch.setattr(Path, "is_file", check)
    monkeypatch.setattr(server, "_zip_stems", build)
    with ThreadPoolExecutor(4) as pool:
        clicks = [pool.submit(server._stem_archive, tmp_path, job) for _ in range(4)]
    failures = [str(click.exception()) for click in clicks if click.exception()]
    assert failures == (["interrupted"] if fail_first else [])
    assert all(click.result() == target for click in clicks if not click.exception())
    assert len(builds) == (2 if fail_first else 1)
    assert target not in server._zip_locks
    assert not list(tmp_path.glob("stems.*.tmp"))
    with zipfile.ZipFile(target) as archive:
        assert archive.read("Song - vocals.wav") == b"song"


def test_export_all_writes_every_finished_job_without_overwriting(client, tmp_path):
    export = tmp_path / "export"
    export.mkdir()
    assert authed(client, "POST", "/api/export", json={"folder": str(export)}).status_code == 409
    for folder in ("a", "b"):
        spec = {"paths": [str(song_in(tmp_path / folder, "Song.wav"))], "task": "vocals", "stems": ["vocals"]}
        wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    assert client.post("/api/export", json={"folder": str(export)}).status_code == 403
    files = authed(client, "POST", "/api/export", json={"folder": str(export)}).json()["files"]
    assert len(files) == 2
    assert sorted(p.name for p in export.iterdir()) == ["Song (2) - vocals.wav", "Song - vocals.wav"]


def test_export_receipt_counts_only_written_stems_and_keeps_failures(client, tmp_path, monkeypatch):
    folder = tmp_path / "saved"
    folder.mkdir()
    url = "/api/export?receipt=true"
    body = {"folder": str(folder)}
    assert client.post(url, json=body).status_code == 403
    assert authed(client, "POST", url, json=body).status_code == 409
    for case in ("a", "b"):
        spec = {"paths": [str(song_in(tmp_path / case, "Song.wav"))], "task": "vocals"}
        created = authed(client, "POST", "/api/jobs", json=spec).json()
        wait_for(client.jobs, created["jobs"][0]["id"])
    assert authed(client, "POST", url, json={"folder": str(folder / "bad")}).status_code == 400
    assert authed(client, "POST", url, json=body).json() == {"count": 4}
    assert sorted(p.name for p in folder.iterdir()) == [
        "Song (2) - instrumental.wav",
        "Song (2) - vocals.wav",
        "Song - instrumental.wav",
        "Song - vocals.wav",
    ]

    def fail(*args, **kwargs):
        raise OSError(28, "Disk full")

    monkeypatch.setattr(server.paths, "export_stems", fail)
    failed = authed(client, "POST", url, json=body)
    assert failed.status_code == 500 and "Disk full" in failed.json()["detail"]


def test_export_all_reuses_only_matching_numbers_within_one_request(client, tmp_path, monkeypatch):
    folder = tmp_path / "export"
    folder.mkdir()
    existing = folder / "Song - instrumental.wav"
    existing.write_bytes(b"other take")
    both = ["vocals", "instrumental"]
    selections = [(both, "wav")] * 12 + [(["vocals"], "wav"), (both, "flac")]
    for index, (stems, fmt) in enumerate(selections):
        song = song_in(tmp_path / str(index), "Song.wav")
        spec = {"paths": [str(song)], "task": "vocals", "stems": stems, "format": fmt}
        job = authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]
        wait_for(client.jobs, job["id"])

    probes = []
    exists = Path.exists

    def track(path, **kwargs):
        if path.parent == folder:
            probes.append(path.name)
        return exists(path, **kwargs)

    monkeypatch.setattr(Path, "exists", track)
    files = authed(client, "POST", "/api/export", json={"folder": str(folder)}).json()["files"]
    assert [Path(file).name for file in files] == [
        *(f"Song ({i}) - {stem}.wav" for i in range(2, 14) for stem in both),
        "Song - vocals.wav",
        "Song - vocals.flac",
        "Song - instrumental.flac",
    ]
    assert probes.count(existing.name) == 1
    assert len(probes) <= len(files) + 2
    assert existing.read_bytes() == b"other take"

    # A later export must notice a gap that has opened up independently.
    for stem in both:
        (folder / f"Song (4) - {stem}.wav").unlink()
    again = authed(client, "POST", "/api/export", json={"folder": str(folder)}).json()["files"]
    assert [Path(file).name for file in again[:2]] == [f"Song (4) - {stem}.wav" for stem in both]


def test_export_retries_the_whole_set_if_a_name_is_taken_midway(client, tmp_path, monkeypatch):
    from split import paths

    song = song_in(tmp_path, "Song.wav")
    spec = {"paths": [str(song)], "task": "vocals"}
    job = wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    export = tmp_path / "export"
    export.mkdir()
    taken = export / "Song - instrumental.wav"
    choose = paths.free_stem_names

    def race(*args):
        targets = choose(*args)
        # Another export wins the second stem just after this one picked its names.
        if not taken.exists():
            taken.write_bytes(b"other take")
        return targets

    monkeypatch.setattr(paths, "free_stem_names", race)
    response = authed(client, "POST", f"/api/jobs/{job['id']}/export", json={"folder": str(export)})
    assert response.status_code == 200
    assert taken.read_bytes() == b"other take"
    assert not (export / "Song - vocals.wav").exists()
    assert [Path(p).name for p in response.json()["files"]] == [
        "Song (2) - vocals.wav",
        "Song (2) - instrumental.wav",
    ]
    for stem, file in job["outputs"].items():
        target = export / f"Song (2) - {stem}.wav"
        original = client.jobs.job_dir(job["id"]) / file
        assert target.read_bytes() == original.read_bytes()
        assert not target.samefile(original)


def test_export_continues_after_short_reads(client, tmp_path, monkeypatch):
    # Exercise short Python reads even on filesystems with kernel copies.
    monkeypatch.setattr(server.paths.os, "copy_file_range", None, raising=False)
    spec = {"paths": [str(song_in(tmp_path, "Song.wav"))], "task": "vocals", "stems": ["vocals"]}
    job = wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    source = client.jobs.job_dir(job["id"]) / job["outputs"]["vocals"]
    payload = np.random.default_rng(42).bytes((2 << 20) + 37)
    source.write_bytes(payload)
    export = tmp_path / "export"
    export.mkdir()
    open_file = Path.open
    requested = []

    def short_reads(path, mode="r", *args, **kwargs):
        handle = open_file(path, mode, *args, **kwargs)
        if mode == "rb" and path == source:
            read = handle.read

            def short(count):
                requested.append(count)
                return read(min(count, 65539))

            handle.read = short
        return handle

    monkeypatch.setattr(Path, "open", short_reads)
    response = authed(client, "POST", f"/api/jobs/{job['id']}/export", json={"folder": str(export)})
    assert response.status_code == 200
    target = export / "Song - vocals.wav"
    assert 0 < max(requested) <= 256 << 10
    assert target.read_bytes() == payload
    assert not target.samefile(source)


def test_failed_export_cleans_up_only_this_songs_files(client, tmp_path, monkeypatch):
    # This failure is injected at Python's write; kernel rollback has its own test.
    monkeypatch.setattr(server.paths.os, "copy_file_range", None, raising=False)
    song = song_in(tmp_path, "Song.wav")
    spec = {"paths": [str(song)], "task": "vocals"}
    job = wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    export = tmp_path / "export"
    previous = song_in(export, "Song - vocals.wav")
    open_file = Path.open

    def fill_disk(path, mode="r", *args, **kwargs):
        handle = open_file(path, mode, *args, **kwargs)
        if mode == "xb" and path == export / "Song (2) - instrumental.wav":
            write = handle.write

            def fail(data):
                write(data[:7])
                raise OSError("disk full")

            handle.write = fail
        return handle

    monkeypatch.setattr(Path, "open", fill_disk)
    response = authed(client, "POST", f"/api/jobs/{job['id']}/export", json={"folder": str(export)})
    assert response.status_code == 500
    assert "Could not export Song" in response.json()["detail"]
    assert list(export.iterdir()) == [previous]
    assert previous.read_bytes() == b"x"


@pytest.mark.parametrize("size", [0, 65536, (1 << 20) + 37])
def test_save_upload_releases_only_the_previous_parser_spool(tmp_path, size):
    payload = b"x" * size
    first, second = tmp_path / "a.wav", tmp_path / "b.wav"
    with (
        SpooledTemporaryFile(max_size=1 << 20, dir=tmp_path) as previous,
        SpooledTemporaryFile(max_size=1, dir=tmp_path) as current,
    ):
        previous.write(payload)
        previous.seek(0)
        current.write(b"more")
        current.seek(0)
        server._save_upload(previous, first)
        assert not previous.closed
        server._save_upload(current, second, previous)
        assert previous.closed and not current.closed
        assert first.read_bytes() == payload
        assert second.read_bytes() == b"more"
        current.seek(0)
        server._save_upload(current, second, current)
        assert not current.closed and second.read_bytes() == b"more"


def test_upload_handles_short_reads_with_bounded_scratch_space(tmp_path):
    payload = np.random.default_rng(42).bytes((2 << 20) + 37)

    class ShortReads(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 256 << 10
            return super().read(min(size, 65539))

    dest = tmp_path / "upload.wav"
    server._save_upload(ShortReads(payload), dest)
    assert dest.read_bytes() == payload


def test_failed_copy_keeps_the_current_spool_and_close_errors_do_not_block_the_next(tmp_path, monkeypatch):
    dest = tmp_path / "copy.wav"

    def interrupted(*args):
        raise OSError("interrupted")

    with (
        SpooledTemporaryFile(max_size=1, dir=tmp_path) as previous,
        SpooledTemporaryFile(max_size=1, dir=tmp_path) as current,
    ):
        current.write(b"audio")
        current.seek(0)
        with monkeypatch.context() as patch:
            patch.setattr(current, "read", interrupted)
            with pytest.raises(OSError, match="interrupted"):
                server._save_upload(current, dest)
        assert not current.closed
        with monkeypatch.context() as patch:
            patch.setattr(previous, "close", interrupted)
            server._save_upload(current, dest, previous)
        assert dest.read_bytes() == b"audio"

    unrelated = io.BytesIO(b"stream")
    server._save_upload(io.BytesIO(b"more"), dest, unrelated)
    assert not unrelated.closed and dest.read_bytes() == b"more"


@pytest.mark.parametrize("existing", [False, True])
def test_interrupted_upload_does_not_leave_partial_audio(tmp_path, existing):
    dest = tmp_path / "upload.wav"
    if existing:
        dest.write_bytes(b"earlier take")

    class Interrupted:
        reads = 0

        def read(self, size):
            if self.reads:
                raise OSError("interrupted")
            self.reads += 1
            return b"x" * size

    with pytest.raises(OSError, match="interrupted"):
        server._save_upload(Interrupted(), dest)
    if existing:
        assert dest.read_bytes() == b"earlier take"
    assert list(tmp_path.iterdir()) == ([dest] if existing else [])


def test_exclusive_upload_never_replaces_an_existing_file(tmp_path):
    dest = tmp_path / "existing.wav"
    dest.write_bytes(b"earlier take")
    with pytest.raises(FileExistsError):
        server._save_upload(io.BytesIO(b"new"), dest, exclusive=True)
    assert dest.read_bytes() == b"earlier take"


@pytest.fixture
def make_spool():
    with ExitStack() as stack:

        def make(**kwargs):
            return stack.enter_context(SpooledTemporaryFile(**kwargs))

        yield make


@pytest.mark.parametrize("task", ["vocals", "invalid"])
def test_multipart_closes_used_and_unused_spools_before_returning(client, make_spool, monkeypatch, task):
    opened = []

    def track(**kwargs):
        spool = make_spool(**kwargs)
        opened.append(spool)
        return spool

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", track)
    files = [("files", ("song.wav", b"song")), ("ignored", ("extra.wav", b"x" * (1 << 21)))]
    response = authed(client, "POST", "/api/jobs", data={"task": task}, files=files)
    assert response.status_code == (200 if task == "vocals" else 400)
    assert len(opened) == 2 and all(spool.closed for spool in opened)


@pytest.mark.parametrize("fail_copy", [False, True])
def test_cancelled_upload_keeps_only_queued_files(make_jobs, make_spool, monkeypatch, fail_copy):
    jobs = make_jobs()
    monkeypatch.setattr(jobs, "start", lambda: None)
    files = [make_spool(max_size=1) for _ in range(3)]
    for i, file in enumerate(files):
        file.write(f"take {i}".encode())
        file.seek(0)
    uploads = [("files", UploadFile(file, filename=f"{i}.wav")) for i, file in enumerate(files)]
    request = AsyncMock()
    request.headers = {"content-type": "multipart/form-data"}
    request.form.return_value = FormData([("task", "vocals"), *uploads])

    async def cancel_second(endpoint):
        loop = asyncio.get_running_loop()
        started, resume = asyncio.Event(), threading.Event()
        readings, active = [], []
        copy = server.paths.copy_audio

        def pause(source, dest):
            readings.append(source)
            if source is files[1]:
                loop.call_soon_threadsafe(started.set)
                assert resume.wait(5)
                active.append(not source.closed)
                if fail_copy:
                    raise OSError("disk full")
            copy(source, dest)

        monkeypatch.setattr(server.paths, "copy_audio", pause)
        task = asyncio.create_task(endpoint(request, receipt=True))
        try:
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert readings == files[:2] and active == [True]

    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as client:
        route = next(r for r in client.app.routes if r.path == "/api/jobs" and "POST" in r.methods)
        asyncio.run(cancel_second(route.endpoint))
        assert all(file.closed for file in files)
        [first] = jobs.list()
        [uploaded] = (jobs.root / "uploads").iterdir()
        assert uploaded == Path(first["source"]) and uploaded.read_bytes() == b"take 0"


def test_failed_second_upload_leaves_no_unowned_file(client, monkeypatch):
    folder = client.jobs.root / "uploads"
    original = Path.open

    def fill_disk(path, mode="r", *args, **kwargs):
        output = original(path, mode, *args, **kwargs)
        if path.parent == folder and path.suffix == ".flac" and mode == "xb":
            write = output.write

            def fail(data):
                write(data[:7])
                raise OSError("disk full")

            output.write = fail
        return output

    monkeypatch.setattr(Path, "open", fill_disk)
    files = [("files", ("first.wav", b"first")), ("files", ("second.flac", b"x" * (1 << 21)))]
    with pytest.raises(OSError, match="disk full"):
        authed(client, "POST", "/api/jobs?receipt=true", data={"task": "vocals"}, files=files)
    [first] = client.jobs.list()
    assert wait_for(client.jobs, first["id"])["name"] == "first"
    assert not list(folder.iterdir())


def test_upload_job(client):
    response = authed(
        client,
        "POST",
        "/api/jobs",
        data={"task": "vocals", "tier": "fast", "format": "mp3"},
        files=[("files", ("take one.wav", b"RIFF", "audio/wav"))],
    )
    job = response.json()["jobs"][0]
    assert job["owns_source"] is True
    assert job["name"] == "take one"
    assert Path(job["source"]).suffix == ".wav"
    done = wait_for(client.jobs, job["id"])
    assert done["status"] == "done"


def test_upload_keeps_only_a_plain_extension(client):
    response = authed(
        client,
        "POST",
        "/api/jobs",
        data={"task": "vocals"},
        files=[("files", ("take.wav:hidden", b"RIFF", "audio/wav"))],
    )
    source = Path(response.json()["jobs"][0]["source"])
    assert source.suffix == ""


def test_isolate_adds_instrumental_only_for_cleanup_tasks(client, tmp_path):
    song = tmp_path / "a.wav"
    song.write_bytes(b"x")
    cleanup = authed(
        client, "POST", "/api/jobs", json={"paths": [str(song)], "task": "dereverb", "isolate": True}
    ).json()
    assert cleanup["jobs"][0]["stems"] == ["dry", "reverb", "instrumental"]
    band = authed(
        client, "POST", "/api/jobs", json={"paths": [str(song)], "task": "band4", "isolate": True}
    ).json()
    assert band["jobs"][0]["isolate"] is False


def test_lead_back_only_splits_the_vocals_task(client, tmp_path):
    song = tmp_path / "a.wav"
    song.write_bytes(b"x")
    vocals = authed(
        client,
        "POST",
        "/api/jobs",
        json={"paths": [str(song)], "task": "vocals", "lead_back": True, "mode": "clear"},
    ).json()["jobs"][0]
    assert vocals["stems"] == ["lead", "back", "instrumental"]
    assert vocals["lead_back"] is True and vocals["mode"] == "clear"
    karaoke = authed(
        client, "POST", "/api/jobs", json={"paths": [str(song)], "task": "karaoke", "lead_back": True}
    ).json()["jobs"][0]
    assert karaoke["lead_back"] is False and karaoke["stems"] == ["lead", "backing"]


def test_focus_offers_files_to_the_page(client, tmp_path):
    song = tmp_path / "a.wav"
    song.write_bytes(b"x")
    before = client.get("/api/state").json()["opened"]["seq"]
    authed(client, "POST", "/api/focus", json={"paths": [str(song), "Z:/missing.wav"]})
    opened = client.get("/api/state").json()["opened"]
    assert opened["seq"] == before + 1
    assert opened["paths"] == [str(song)]


def test_model_download_is_queued(client):
    assert authed(client, "POST", "/api/models/deux/download").json() == {"queued": "deux"}
    assert authed(client, "POST", "/api/models/unknown/download").status_code == 404


def test_safe_name_strips_path_characters():
    assert safe_name('a/b\\c:d*e?"f<g>h|') == "a b c d e f g h"
    assert safe_name("   ") == "audio"
    assert len(safe_name("x" * 400)) == 120


def test_web_assets_are_clean_utf8():
    from split import paths

    for asset in paths.web_dir().glob("*.*"):
        if asset.suffix in {".js", ".css", ".html"}:
            text = asset.read_bytes().decode("utf-8")
            # utf-8 bytes of a middle dot or curly quote decoded as cp1252
            broken = (chr(0xC2) + chr(0xB7), chr(0xE2) + chr(0x20AC))
            assert not any(b in text for b in broken), f"mojibake in {asset.name}"


def test_ui_assets_are_revalidated(client):
    assert client.get("/app.js").headers["cache-control"] == "no-cache"


def song_in(folder, name):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


def test_folders_expand_to_the_audio_inside(client, tmp_path):
    album = tmp_path / "album"
    song_in(album, "02 b.flac")
    song_in(album, "01 a.mp3")
    song_in(album / "bonus", "03 c.wav")
    song_in(album, "cover.jpg")
    found = authed(client, "POST", "/api/scan", json={"paths": [str(album)]}).json()["paths"]
    assert [Path(p).relative_to(album).as_posix() for p in found] == [
        "01 a.mp3",
        "02 b.flac",
        "bonus/03 c.wav",
    ]
    created = authed(client, "POST", "/api/jobs", json={"paths": [str(album)], "task": "vocals"}).json()
    assert [j["name"] for j in created["jobs"]] == ["01 a", "02 b", "03 c"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert (
        authed(client, "POST", "/api/jobs", json={"paths": [str(empty)], "task": "vocals"}).status_code == 400
    )


def test_dropped_folders_reach_the_page_as_files(client, tmp_path):
    album = tmp_path / "album"
    song = song_in(album, "a.wav")
    authed(client, "POST", "/api/focus", json={"paths": [str(album)]})
    assert client.get("/api/state").json()["opened"]["paths"] == [str(song)]


def test_a_stem_can_feed_a_new_job(client, tmp_path):
    song = song_in(tmp_path, "Song.wav")
    first = authed(client, "POST", "/api/jobs", json={"paths": [str(song)], "task": "vocals"}).json()
    parent = wait_for(client.jobs, first["jobs"][0]["id"])
    body = {"task": "dereverb", "stems_of": [{"job": parent["id"], "stem": "vocals"}]}
    child = authed(client, "POST", "/api/jobs", json=body).json()["jobs"][0]
    assert child["name"] == "Song (vocals)"
    assert child["owns_source"] is True
    # the copy outlives the job it came from
    authed(client, "DELETE", f"/api/jobs/{parent['id']}")
    assert wait_for(client.jobs, child["id"])["status"] == "done"
    missing = {"task": "dereverb", "stems_of": [{"job": parent["id"], "stem": "vocals"}]}
    assert authed(client, "POST", "/api/jobs", json=missing).status_code == 404


def test_an_mp3_stem_feeds_the_new_job_its_lossless_copy(client, tmp_path):
    song = song_in(tmp_path, "Song.wav")
    spec = {"paths": [str(song)], "task": "vocals", "format": "mp3"}
    parent = wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    body = {"task": "dereverb", "stems_of": [{"job": parent["id"], "stem": "vocals"}]}
    child = authed(client, "POST", "/api/jobs", json=body).json()["jobs"][0]
    assert child["name"] == "Song (vocals)"
    assert child["source"].endswith(".flac")
    assert client.get(f"/api/jobs/{parent['id']}/stems/vocals?download=true").content == b"vocals" * 64


def test_original_mix_is_served_beside_the_stems(client, tmp_path):
    song = song_in(tmp_path, "a.wav")
    created = authed(client, "POST", "/api/jobs", json={"paths": [str(song)], "task": "vocals"}).json()
    job = wait_for(client.jobs, created["jobs"][0]["id"])
    assert job["original"] == "original.flac"
    original = client.get(f"/api/jobs/{job['id']}/original")
    assert original.headers["content-type"] == "audio/flac"
    assert client.get(f"/api/jobs/{job['id']}/peaks/original").json()["peak"] == [0.9]


@pytest.mark.parametrize("lane", ["vocals", "original"])
def test_waveform_read_keeps_file_headers_ranges_and_live_contents(client, tmp_path, lane):
    body = {"paths": [str(song_in(tmp_path, "song.wav"))], "task": "vocals"}
    created = authed(client, "POST", "/api/jobs", json=body).json()
    job = wait_for(client.jobs, created["jobs"][0]["id"])
    path = client.jobs.job_dir(job["id"]) / "peaks" / f"{lane}.json"
    url = f"/api/jobs/{job['id']}/peaks/{lane}"

    data = json.dumps({"peak": [0.1234] * 2400, "rms": [0.0123] * 2400}).encode()
    path.write_bytes(data)
    expected = server.FileResponse(path, stat_result=path.stat(), media_type="application/json")
    full = client.get(url)
    assert full.content == data
    assert {key: value for key, value in full.headers.items() if key not in {"etag", "cache-control"}} == {
        key: value for key, value in expected.headers.items() if key != "etag"
    }
    assert full.headers["cache-control"] == "private, no-cache"
    tag = full.headers["etag"]
    part = client.get(url, headers={"Range": "bytes=4-10", "If-Range": tag})
    assert part.status_code == 206 and part.content == data[4:11]
    assert client.get(url, headers={"Range": "bytes=-12"}).content == data[-12:]
    assert client.get(url, headers={"Range": f"bytes={len(data)}-"}).status_code == 416

    larger = data + b" " * server.FileResponse.chunk_size
    path.write_bytes(larger)
    assert client.get(url).content == larger
    stale = client.get(url, headers={"Range": "bytes=0-9", "If-Range": tag})
    assert stale.status_code == 200 and stale.content == larger
    assert stale.headers["etag"] != tag
    path.unlink()
    assert client.get(url).status_code == 404
    path.mkdir()
    assert client.get(url).status_code == 404


@pytest.mark.parametrize("lane", ["stems/vocals", "original", "peaks/vocals", "peaks/original"])
def test_preview_revalidates_unchanged_files_without_serving_the_body(client, tmp_path, monkeypatch, lane):
    body = {"paths": [str(song_in(tmp_path, "song.wav"))], "task": "vocals"}
    created = authed(client, "POST", "/api/jobs", json=body).json()
    job = wait_for(client.jobs, created["jobs"][0]["id"])
    folder = client.jobs.job_dir(job["id"])
    if lane.startswith("peaks"):
        path = folder / "peaks" / f"{lane.split('/')[1]}.json"
    elif lane == "original":
        path = folder / job["original"]
    else:
        path = folder / job["outputs"]["vocals"]
    url = f"/api/jobs/{job['id']}/{lane}"
    unchanged, changed = b'{"peak":[0.125],"rms":[0.075]}', b'{"peak":[0.375],"rms":[0.025]}'
    path.write_bytes(unchanged)
    chunks = _observe_file_chunks(monkeypatch)
    first = client.get(url)
    assert first.status_code == 200 and first.content == unchanged
    assert first.headers["cache-control"] == "private, no-cache"
    tag = first.headers["etag"]

    chunks.clear()
    response = client.get(url, headers={"If-None-Match": f'"not,the,tag", W/{tag}'})
    assert response.status_code == 304 and response.content == b"" and not chunks
    assert response.headers["etag"] == tag
    assert response.headers["last-modified"] == first.headers["last-modified"]
    assert response.headers["cache-control"] == first.headers["cache-control"]
    assert "content-length" not in response.headers
    assert client.get(url, headers={"If-None-Match": "*"}).status_code == 304
    assert client.head(url).status_code in (404, 405)
    assert client.get(url, headers={"If-None-Match": '"different"'}).content == unchanged
    assert client.get(url, headers={"If-None-Match": f"junk, {tag}"}).status_code == 200
    part = client.get(url, headers={"Range": "bytes=3-9", "If-Range": tag, "If-None-Match": tag})
    assert part.status_code == 206 and part.content == unchanged[3:10]
    assert part.headers["etag"] == tag

    # An external edit can leave the file at the same size and restore its mtime.
    original_stat = path.stat()
    path.write_bytes(changed)
    os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    stale = client.get(url, headers={"If-None-Match": tag})
    assert stale.status_code == 200 and stale.content == changed
    assert stale.headers["etag"] != tag
    assert client.get(url, headers={"If-Range": tag, "Range": "bytes=0-8"}).content == changed
    assert client.get(url, headers={"If-None-Match": stale.headers["etag"]}).status_code == 304

    path.unlink()
    assert client.get(url, headers={"If-None-Match": "*"}).status_code == 404


def test_preview_does_not_revalidate_without_a_reliable_change_time(client, tmp_path, monkeypatch):
    body = {"paths": [str(song_in(tmp_path, "song.wav"))], "task": "vocals"}
    created = authed(client, "POST", "/api/jobs", json=body).json()
    job = wait_for(client.jobs, created["jobs"][0]["id"])
    url = f"/api/jobs/{job['id']}/original"
    first = client.get(url)
    monkeypatch.setattr(server.preview_cache, "_change_time", lambda *_: None)
    response = client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert response.status_code == 200 and response.content == first.content
    assert response.headers["cache-control"] == "private, no-store"


def _observe_file_chunks(monkeypatch):
    chunks = []
    serve = server.FileResponse.__call__

    async def observe(response, scope, receive, send):
        async def record(message):
            if message["type"] == "http.response.body" and message.get("body"):
                chunks.append(len(message["body"]))
            await send(message)

        await serve(response, scope, receive, record)

    monkeypatch.setattr(server.FileResponse, "__call__", observe)
    return chunks


@pytest.mark.parametrize("lane", ["stems/vocals", "original"])
def test_only_whole_tracks_use_larger_reads(client, tmp_path, monkeypatch, lane):
    body = {"paths": [str(song_in(tmp_path, "song.wav"))], "task": "vocals"}
    created = authed(client, "POST", "/api/jobs", json=body).json()
    job = wait_for(client.jobs, created["jobs"][0]["id"])
    filename = job["original"] if lane == "original" else job["outputs"]["vocals"]
    block = 256 * 1024
    contents = bytes(range(256)) * (2 * block // 256) + b"tail"
    (client.jobs.job_dir(job["id"]) / filename).write_bytes(contents)
    url = f"/api/jobs/{job['id']}/{lane}"
    chunks = _observe_file_chunks(monkeypatch)
    full = client.get(url)
    assert full.content == contents
    assert chunks == [block, block, 4]
    chunks.clear()
    part = client.get(url, headers={"Range": "bytes=1-", "If-Range": full.headers["etag"]})
    assert part.status_code == 206 and part.content == contents[1:]
    assert max(chunks) == server.FileResponse.chunk_size < block
    chunks.clear()
    preview = client.get(url + "?preview=true")
    assert preview.content == contents
    assert all(
        preview.headers[key] == full.headers[key]
        for key in ("content-type", "content-length", "last-modified", "accept-ranges")
    )
    assert "cache-control" not in preview.headers
    assert max(chunks) == server.FileResponse.chunk_size


@pytest.mark.parametrize("path", ["zip", "mixdown?gains=vocals:1"])
def test_zip_and_mixdown_downloads_keep_ranges_small(client, tmp_path, monkeypatch, path):
    spec = {"paths": [str(song_in(tmp_path, "song.wav"))], "task": "vocals"}
    job = wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    folder = client.jobs.job_dir(job["id"])
    sf.write(folder / job["outputs"]["vocals"], np.zeros((100000, 2)), 44100, subtype="FLOAT")
    url = f"/api/jobs/{job['id']}/{path}"
    chunks = _observe_file_chunks(monkeypatch)
    full = client.get(url)
    assert full.status_code == 200 and max(chunks) == 256 * 1024
    chunks.clear()
    part = client.get(url, headers={"Range": "bytes=17-"})
    assert part.status_code == 206 and part.content == full.content[17:]
    assert max(chunks) == server.FileResponse.chunk_size
    assert not list(folder.glob("mix.*"))


@pytest.mark.parametrize("lane", ["stems/vocals", "original"])
def test_streamed_preview_ranges_take_turns_without_truncating_the_file(client, tmp_path, lane):
    body = {"paths": [str(song_in(tmp_path, "song.wav"))], "task": "vocals"}
    created = authed(client, "POST", "/api/jobs", json=body).json()
    job = wait_for(client.jobs, created["jobs"][0]["id"])
    filename = job["original"] if lane == "original" else job["outputs"]["vocals"]
    limit = server._PREVIEW_BYTES
    contents = bytes(range(251)) * (2 * limit // 251 + 1)
    (client.jobs.job_dir(job["id"]) / filename).write_bytes(contents)
    url = f"/api/jobs/{job['id']}/{lane}"
    preview = url + "?preview=true"
    first = client.get(preview, headers={"Range": "bytes=0-"})
    assert first.status_code == 206
    assert first.headers["content-range"] == f"bytes 0-{limit - 1}/{len(contents)}"
    assert first.content == contents[:limit]
    tag = first.headers["etag"]
    second = client.get(preview, headers={"Range": f"bytes={limit}-{len(contents) - 1}", "If-Range": tag})
    assert second.status_code == 206
    assert second.headers["content-range"] == f"bytes {limit}-{2 * limit - 1}/{len(contents)}"
    last = client.get(preview, headers={"Range": f"bytes={2 * limit}-"})
    assert last.status_code == 206
    assert first.content + second.content + last.content == contents

    assert client.get(preview, headers={"Range": "bytes=7-12"}).content == contents[7:13]
    assert client.get(preview, headers={"Range": "bytes=-12"}).content == contents[-12:]
    assert client.get(preview, headers={"Range": f"bytes={len(contents)}-"}).status_code == 416
    stale = client.get(preview, headers={"Range": "bytes=0-", "If-Range": '"stale"'})
    assert stale.status_code == 200 and stale.content == contents
    assert client.get(preview).content == contents
    assert client.get(url, headers={"Range": "bytes=0-"}).content == contents
    if lane != "original":
        download = client.get(preview + "&download=true", headers={"Range": "bytes=0-"})
        assert download.headers["content-disposition"].startswith("attachment")
        assert download.content == contents


def test_clearing_history_keeps_active_jobs(make_jobs, tmp_path):
    jobs = make_jobs("hang")
    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as hung:
        song = song_in(tmp_path, "a.wav")
        body = {"paths": [str(song)], "task": "vocals"}
        first = authed(hung, "POST", "/api/jobs", json=body).json()["jobs"][0]
        second = authed(hung, "POST", "/api/jobs", json=body).json()["jobs"][0]
        authed(hung, "POST", f"/api/jobs/{second['id']}/cancel")
        assert authed(hung, "DELETE", "/api/jobs").json() == {"deleted": 1}
        assert [j["id"] for j in hung.get("/api/state").json()["jobs"]] == [first["id"]]


def test_error_log_is_readable(client, make_jobs, tmp_path):
    jobs = make_jobs("fail")
    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as failing:
        song = song_in(tmp_path, "a.wav")
        job = authed(failing, "POST", "/api/jobs", json={"paths": [str(song)], "task": "vocals"}).json()[
            "jobs"
        ][0]
        wait_for(jobs, job["id"])
        assert failing.get(f"/api/jobs/{job['id']}/log").status_code == 404
        (jobs.job_dir(job["id"]) / "error.log").write_text("Traceback: boom", encoding="utf-8")
        assert failing.get(f"/api/jobs/{job['id']}/log").json() == {"log": "Traceback: boom"}


def test_unused_weights_are_listed_and_removed(client):
    from split import paths

    models = paths.models_dir()
    (models / "old_model.ckpt").write_bytes(b"x" * 1000)
    (models / "BS-Roformer-SW.ckpt.part").write_bytes(b"x" * 10)
    (models / "BS-Roformer-SW.yaml").write_bytes(b"kept")
    assert client.get("/api/catalog").json()["unused"] == {"count": 1, "size": 1000}
    assert authed(client, "DELETE", "/api/models/unused").json() == {"freed": 1000}
    assert sorted(p.name for p in models.iterdir()) == ["BS-Roformer-SW.ckpt.part", "BS-Roformer-SW.yaml"]


def test_malformed_bodies_are_refused_cleanly(client):
    bad = client.post(
        "/api/jobs", content=b"{nope", headers={"x-split-token": TOKEN, "content-type": "application/json"}
    )
    assert bad.status_code == 400
    assert authed(client, "POST", "/api/scan", json=["a"]).status_code == 400


def test_a_mixdown_sums_the_lanes_at_their_gains(client, tmp_path):
    song = song_in(tmp_path, "Song.wav")
    spec = {"paths": [str(song)], "task": "vocals", "stems": ["vocals", "instrumental"]}
    job = wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    job_dir = client.jobs.job_dir(job["id"])
    rng = np.random.default_rng(3)
    lanes = {stem: rng.uniform(-0.4, 0.4, (4410, 2)).astype("float32") for stem in job["outputs"]}
    for stem, data in lanes.items():
        sf.write(job_dir / job["outputs"][stem], data, 44100, subtype="FLOAT")
    url = f"/api/jobs/{job['id']}/mixdown"

    both = client.get(url, params={"gains": "vocals:1,instrumental:1"})
    assert both.status_code == 200
    assert unquote(both.headers["content-disposition"]).endswith("Song - mix.wav")
    summed, rate = sf.read(io.BytesIO(both.content), dtype="float32")
    assert rate == 44100
    assert np.abs(summed - (lanes["vocals"] + lanes["instrumental"])).max() < 1e-5

    alone, _ = sf.read(io.BytesIO(client.get(url, params={"gains": "vocals:0.5,instrumental:0"}).content))
    assert np.abs(alone - lanes["vocals"] * 0.5).max() < 1e-5
    assert not [p for p in job_dir.iterdir() if p.name.startswith("mix")]

    for gains in ["vocals:loud", "drums:1", "vocals:-1", "vocals:nan", "vocals:3", "vocals:0", ""]:
        assert client.get(url, params={"gains": gains}).status_code == 400, gains


@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError, server.media.MediaError])
def test_failed_mixdowns_remove_only_their_own_temporary_audio(client, tmp_path, monkeypatch, failure):
    spec = {"paths": [str(song_in(tmp_path, "Song.wav"))], "task": "vocals"}
    job = wait_for(client.jobs, authed(client, "POST", "/api/jobs", json=spec).json()["jobs"][0]["id"])
    folder = client.jobs.job_dir(job["id"])
    before = set(folder.iterdir())
    endpoint = next(route.endpoint for route in client.app.routes if route.path.endswith("/mixdown"))

    def mix(sources, work, gains):
        work.write_bytes(b"work")
        return None, 1

    def encode(work, dest, *args):
        dest.write_bytes(b"mix" * 32768)

    monkeypatch.setattr(server.media, "mixdown", mix)
    monkeypatch.setattr(server.media, "encode", encode)
    other = endpoint(job["id"], "vocals:1")
    expected = other.path.read_bytes()
    assert not list(other.path.parent.glob("work.wav"))

    async def interrupt(message):
        if message["type"] == "http.response.body":
            raise failure("interrupted")

    scope = {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}}
    receive = AsyncMock(side_effect=AssertionError("unexpected receive"))
    if failure is not server.media.MediaError:
        response = endpoint(job["id"], "vocals:1")
        with pytest.raises(failure, match="interrupted"):
            asyncio.run(response(scope, receive, interrupt))
        assert not response.path.exists()

    def failed_encode(work, dest, *args):
        dest.write_bytes(b"incomplete")
        raise failure("encoder stopped")

    monkeypatch.setattr(server.media, "encode", failed_encode)
    if failure is server.media.MediaError:
        error = client.get(f"/api/jobs/{job['id']}/mixdown", params={"gains": "vocals:1"})
        assert error.status_code == 500 and error.json()["detail"] == "encoder stopped"
    else:
        with pytest.raises(failure, match="encoder stopped"):
            endpoint(job["id"], "vocals:1")
    assert other.path.read_bytes() == expected
    asyncio.run(other(scope, receive, AsyncMock()))
    assert set(folder.iterdir()) == before


def test_catalog_refresh_checks_disk_and_invalidates_across_restarts(client, make_jobs):
    from split import paths

    url = "/api/catalog"
    original = client.get(url).json()
    tag = original["revision"]
    matched = client.get(url, params={"known": tag})
    assert matched.json() == {"revision": tag}
    assert matched.headers["cache-control"] == "no-store"

    folder = paths.models_dir()
    part = folder / "BS-Roformer-SW.ckpt.part"
    part.write_bytes(b"partial")
    partial = client.get(url, params={"known": tag}).json()
    assert partial["models"]["sw"]["stored"] == len(b"partial")
    assert partial["revision"] != tag

    (folder / "leftover.ckpt").write_bytes(b"old")
    changed = client.get(url, params={"known": partial["revision"]}).json()
    assert changed["unused"] == {"count": 1, "size": 3}
    assert changed["revision"] != partial["revision"]
    assert client.get(url).json() == changed

    with TestClient(create_app(jobs=make_jobs()), base_url="http://127.0.0.1") as restarted:
        fresh = restarted.get(url, params={"known": changed["revision"]}).json()
    assert fresh["revision"] != changed["revision"]
    assert fresh["tasks"] == changed["tasks"]
    assert fresh["models"] == changed["models"]


def test_failed_metadata_drops_only_the_unqueued_upload(make_jobs, monkeypatch):
    jobs = make_jobs()
    monkeypatch.setattr(jobs, "start", lambda: None)
    replace = Path.replace

    def fail_second(path, target):
        if path.name == "job.json.tmp" and jobs.pending:
            raise OSError("metadata write failed")
        return replace(path, target)

    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as client:
        files = [("files", ("first.wav", b"first")), ("files", ("second.flac", b"second"))]
        with monkeypatch.context() as patch:
            patch.setattr(Path, "replace", fail_second)
            with pytest.raises(OSError, match="metadata write failed"):
                authed(client, "POST", "/api/jobs?receipt=true", data={"task": "vocals"}, files=files)
        [first] = client.get("/api/state").json()["jobs"]
        assert list(jobs.pending) == [("job", first["id"])]
        assert {p.name for p in jobs.root.iterdir()} == {"uploads", first["id"]}
        [uploaded] = (jobs.root / "uploads").iterdir()
        assert uploaded == Path(first["source"])
        assert uploaded.read_bytes() == b"first"
        next_job = authed(client, "POST", "/api/jobs", data={"task": "vocals"}, files=files[1:]).json()
        assert len(jobs.pending) == 2
        assert Path(next_job["jobs"][0]["source"]).read_bytes() == b"second"


def test_job_activity_probe_skips_history_and_does_not_count_downloads(make_jobs, monkeypatch):
    jobs = make_jobs()
    monkeypatch.setattr(jobs, "start", lambda: None)
    jobs.records["song"] = {"status": "done", "created": 1}
    jobs.downloads["sw"] = {"status": "running"}
    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as client:
        full = client.get("/api/state").json()
        assert full["jobs"] == [jobs.records["song"]]
        assert full["downloads"] == jobs.downloads
        assert client.get("/api/state?job_activity=false").json() == full
        assert jobs.busy()  # installing an update must still wait for the download
        monkeypatch.setattr(jobs, "snapshot", lambda *_: pytest.fail("the CLI does not need a snapshot"))
        for status in ("done", "queued", "running", "cancelled", "error"):
            jobs.records["song"]["status"] = status
            result = client.get("/api/state?job_activity=true")
            assert result.json() == {"jobs_active": status in ("queued", "running")}
        jobs.records.clear()
        assert client.get("/api/state?job_activity=true").json() == {"jobs_active": False}


def test_system_reads_live_worker_status_without_copying_the_queue(make_jobs, monkeypatch):
    jobs = make_jobs()
    monkeypatch.setattr(jobs, "start", lambda: None)
    monkeypatch.setattr(jobs, "snapshot", lambda *_: pytest.fail("system does not need the queue"))
    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as client:
        before = client.get("/api/system").json()
        assert set(before) == {"version", "device", "fatal", "data_dir"}
        assert before["device"] is None and before["fatal"] is None
        jobs._note({"type": "ready", "device": {"kind": "cpu"}})
        assert client.get("/api/system").json() == before | {"device": {"kind": "cpu"}}
        fatal = {"type": "fatal", "message": "worker unavailable"}
        jobs._note(fatal)
        assert client.get("/api/system").json() == before | {"device": {"kind": "cpu"}, "fatal": fatal}


def test_compact_progress_repeats_labels_on_change_and_after_snapshots(make_jobs, monkeypatch, tmp_path):
    jobs = make_jobs()
    monkeypatch.setattr(jobs, "start", lambda: None)
    with TestClient(create_app(jobs=jobs, token=TOKEN), base_url="http://127.0.0.1") as client:
        song = song_in(tmp_path, "Song.wav")
        body = {"paths": [str(song)], "task": "vocals"}
        job = authed(client, "POST", "/api/jobs", json=body).json()["jobs"][0]
        key = job["id"]
        jobs.current = key
        row = jobs.records[key]
        row.update(status="running", phase="separate", detail="Separating", duration=132, device="cpu")
        events = next(route.endpoint for route in client.app.routes if route.path == "/api/events")
        request = AsyncMock()
        request.is_disconnected.return_value = False

        async def exercise():
            plain = (await events(request, compact=True)).body_iterator
            reduced = (await events(request, compact_progress=True)).body_iterator
            prefix = "event: progress\ndata: "

            async def tick(compact, **changes):
                with jobs.lock:
                    row.update(changes)
                    jobs._progressed()
                full = json.loads((await anext(plain)).removeprefix(prefix))
                delta = json.loads((await anext(reduced)).removeprefix(prefix))
                assert full == jobs.progress()
                if compact:
                    assert delta == {
                        "jobs": {key: {"fraction": row["fraction"], "phase_fraction": row["phase_fraction"]}},
                        "downloads": {},
                    }
                else:
                    assert delta == full

            async with aclosing(plain), aclosing(reduced):
                assert await anext(plain) == await anext(reduced)
                await tick(False, fraction=0.1, phase_fraction=0.2)
                await tick(True, fraction=0.2, phase_fraction=0.4)
                await tick(False, detail="Another pass")
                await tick(False, device=None)
                await tick(False, duration=135)
                await tick(False, phase="encode", phase_fraction=None)
                await tick(True, fraction=0.9)
                jobs.touch()
                assert await anext(plain) == await anext(reduced)
                await tick(False, fraction=0.99)

        asyncio.run(exercise())


def test_disconnected_idle_stream_releases_its_waiter(client, monkeypatch):
    jobs = client.jobs
    with jobs.lock:
        assert jobs.lock.wait_for(lambda: jobs.supervisor.device is not None, timeout=5)
    monkeypatch.setattr(jobs, "wait", lambda *_: pytest.fail("idle streams must not occupy executor threads"))
    waits = []
    wait_async = jobs.wait_async

    def recorded(seen, timeout):
        waits.append(timeout)
        return wait_async(seen, timeout)

    monkeypatch.setattr(jobs, "wait_async", recorded)
    request = AsyncMock()
    request.is_disconnected.return_value = False
    events = next(route.endpoint for route in client.app.routes if route.path == "/api/events")

    async def exercise():
        stream = (await events(request, compact=True)).body_iterator
        async with aclosing(stream):
            assert (await anext(stream)).startswith("data: ")
            waiting = asyncio.create_task(anext(stream))
            async with asyncio.timeout(3):
                while not jobs._listeners:
                    await asyncio.sleep(0.01)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert not jobs._listeners
            # an idle stream sleeps until something changes, never on a timer
            assert waits and all(timeout is None for timeout in waits)
        jobs.offer(["another.wav"])
        again = (await events(request, compact=True)).body_iterator
        async with aclosing(again):
            data = json.loads((await anext(again)).removeprefix("data: "))
            assert data["opened"]["paths"] == ["another.wav"]

    asyncio.run(exercise())


def test_http_server_sleeps_until_asked_to_stop(make_jobs, monkeypatch):
    import http.client
    import time
    import types
    from email.utils import parsedate_to_datetime

    quiet = server.http_server(create_app(jobs=make_jobs(), token=TOKEN))
    ticks = []

    async def tick(counter):
        ticks.append(counter)
        return False

    monkeypatch.setattr(quiet, "on_tick", tick)
    runner = threading.Thread(target=quiet.run, daemon=True)
    runner.start()
    deadline = time.monotonic() + 10
    while not quiet.started and time.monotonic() < deadline:
        time.sleep(0.01)
    port = quiet.servers[0].sockets[0].getsockname()[1]
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("GET", "/api/system")
    response = connection.getresponse()
    assert response.status == 200 and json.loads(response.read())["version"]
    assert response.getheader("server") == "uvicorn"
    sent = parsedate_to_datetime(response.getheader("date")).timestamp()
    assert abs(sent - time.time()) < 5
    connection.close()
    time.sleep(0.3)
    assert not ticks
    # a shutdown from another thread wakes the loop at once, not on a timer
    quiet.should_exit = True
    runner.join(5)
    assert not runner.is_alive()

    # the Date header follows the clock without a timer refreshing it
    clock = [1_800_000_000.2]
    monkeypatch.setattr(server, "time", types.SimpleNamespace(time=lambda: clock[0]))
    first = quiet.server_state.default_headers
    clock[0] += 0.5
    assert quiet.server_state.default_headers is first
    clock[0] += 1
    later = quiet.server_state.default_headers
    assert later is not first and dict(later)[b"date"] == b"Fri, 15 Jan 2027 08:00:01 GMT"
    assert dict(later)[b"server"] == b"uvicorn"
