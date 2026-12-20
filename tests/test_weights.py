import errno
import hashlib
import http.client
import io
import json
import multiprocessing
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from split import catalog, weights

PAYLOAD = bytes(range(256)) * 40


def pinned(payload=PAYLOAD):
    digest = hashlib.sha256(payload).hexdigest()
    return catalog.WeightFile("tiny.ckpt", "https://example.com/tiny.ckpt", len(payload), digest)


class Response(io.BytesIO):
    def __init__(self, body: bytes, status: int):
        super().__init__(body)
        self.status = status


def serve(monkeypatch, body=PAYLOAD, honour_range=True):
    """Answer urlopen from memory and record the Range header each request carried."""
    ranges = []

    def urlopen(request, timeout=None):
        wanted = request.get_header("Range")
        ranges.append(wanted)
        if wanted and honour_range:
            start = int(wanted.removeprefix("bytes=").rstrip("-"))
            return Response(body[start:], 206)
        return Response(body, 200)

    monkeypatch.setattr(weights.urllib.request, "urlopen", urlopen)
    return ranges


def part_of(file):
    return weights.file_path(file).with_name(file.name + ".part")


def test_download_writes_the_file_and_stamps_the_ledger(monkeypatch):
    file = pinned()
    ranges = serve(monkeypatch)
    seen = []
    weights._download(file, seen.append)

    assert weights.file_path(file).read_bytes() == PAYLOAD
    assert not part_of(file).exists()
    assert ranges == [None]
    assert seen[-1] == len(PAYLOAD)
    ledger = json.loads(weights._ledger_path().read_text())
    assert ledger[file.name][-1] == file.sha256
    assert weights._trusted(file)


def _publish_together(file, ready):
    # The worker has a different threading.Lock from the app's prefetcher.
    ready.wait(timeout=15)
    assert weights._trusted(file)


def test_processes_verifying_different_files_keep_both_stamps(monkeypatch):
    files = [replace(pinned(), name=f"model{i}.ckpt") for i in range(2)]
    for file in files:
        weights.file_path(file).write_bytes(PAYLOAD)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Barrier(len(files))
    workers = [ctx.Process(target=_publish_together, args=(file, ready)) for file in files]
    for worker in workers:
        worker.start()
    try:
        for worker in workers:
            worker.join(timeout=25)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.kill()
                worker.join(timeout=5)
    assert set(weights._ledger()) == {file.name for file in files}
    monkeypatch.setattr(weights, "_sha256", lambda path: pytest.fail("unnecessary rehash"))
    assert all(weights._trusted(file) for file in files)
    weights._forget(files[0])
    assert weights._trusted(files[1])
    assert set(weights._ledger()) == {files[1].name}


def test_changed_file_is_not_stamped_while_waiting_for_ledger(monkeypatch):
    file = pinned()
    path = weights.file_path(file)
    path.write_bytes(PAYLOAD)
    ledger = weights._ledger

    def change_file():
        path.write_bytes(b"replaced")
        return ledger()

    monkeypatch.setattr(weights, "_ledger", change_file)
    with pytest.raises(OSError, match="changed during its integrity check"):
        weights._remember(file)
    assert file.name not in ledger()


def test_small_files_recheck_bytes_when_writes_share_a_timestamp(monkeypatch):
    payload = b"key: a"
    file = pinned(payload)
    # Model a filesystem reporting one write time for these consecutive saves.
    monkeypatch.setattr(weights, "_stamp", lambda path: [path.stat().st_size, 0])
    serve(monkeypatch, payload)
    weights._download(file, lambda n: None)
    assert weights._trusted(file)
    weights.file_path(file).write_bytes(b"key: b")
    assert weights._trusted(file, deep=False)  # display-only size check
    assert not weights._trusted(file)


def test_download_resumes_from_the_partial_file(monkeypatch):
    file = pinned()
    part_of(file).write_bytes(PAYLOAD[:1000])
    ranges = serve(monkeypatch)
    weights._download(file, lambda n: None)

    assert ranges == ["bytes=1000-"]
    assert weights.file_path(file).read_bytes() == PAYLOAD


def test_download_starts_over_when_the_server_ignores_the_range(monkeypatch):
    file = pinned()
    part_of(file).write_bytes(b"\xff" * 1000)
    serve(monkeypatch, honour_range=False)
    weights._download(file, lambda n: None)

    assert weights.file_path(file).read_bytes() == PAYLOAD


def test_download_drops_bytes_that_fail_the_hash(monkeypatch):
    file = pinned()
    serve(monkeypatch, body=bytes(len(PAYLOAD)))
    with pytest.raises(OSError, match="integrity"):
        weights._download(file, lambda n: None)

    assert not part_of(file).exists()
    assert not weights.file_path(file).exists()


def test_download_stops_when_the_server_sends_too_much(monkeypatch):
    file = pinned()
    serve(monkeypatch, body=PAYLOAD + b"extra")
    with pytest.raises(OSError, match="larger than expected"):
        weights._download(file, lambda n: None)
    assert not weights.file_path(file).exists()


def test_free_space_counts_what_is_already_downloaded(monkeypatch):
    file = pinned()
    model = catalog.Model("tiny", "Tiny", "me", "roformer", (file,), {"vocals": "vocals"}, "MIT", "https://x")
    part_of(file).write_bytes(PAYLOAD[:1000])
    asked = []
    monkeypatch.setattr(weights.paths, "require_space", lambda folder, needed, what: asked.append(needed))
    serve(monkeypatch)
    weights.fetch(model)

    assert asked == [len(PAYLOAD) - 1000 + weights.SPARE]
    assert weights.missing_files(model) == []


def test_status_resolves_one_live_model_folder_per_refresh(tmp_path, monkeypatch):
    file = pinned()
    model = catalog.Model("tiny", "Tiny", "me", "roformer", (file,), {"vocals": "vocals"}, "MIT", "https://x")
    monkeypatch.setattr(weights, "MODELS", {"tiny": model})
    folder = tmp_path
    calls = []

    def models_dir():
        calls.append(folder)
        return folder

    monkeypatch.setattr(weights.paths, "models_dir", models_dir)
    part = folder / f"{file.name}.part"
    part.write_bytes(PAYLOAD + b"extra")
    report = weights.status()["tiny"]
    assert report == {"present": False, "size": file.size, "missing": file.size, "stored": file.size}
    (folder / file.name).write_bytes(PAYLOAD)
    assert weights.status()["tiny"] == {"present": True, "size": file.size, "missing": 0, "stored": file.size}
    folder = tmp_path / "other"
    folder.mkdir()
    assert weights.status()["tiny"]["stored"] == 0
    assert calls == [tmp_path, tmp_path, folder]


@pytest.mark.parametrize("which", ["file", "partial", "alias"])
def test_cache_listing_uses_one_snapshot_when_weight_disappears(monkeypatch, which):
    folder = weights.paths.models_dir()
    file = pinned()
    model = catalog.Model("tiny", "Tiny", "me", "roformer", (file,), {"vocals": "vocals"}, "MIT", "https://x")
    monkeypatch.setattr(weights, "MODELS", {"tiny": model})
    monkeypatch.setattr(weights, "file_names", lambda: {file.name})

    watched = folder / (f"{file.name}.part" if which == "partial" else file.name)
    visible = folder / file.name.upper() if which == "alias" else watched
    data = PAYLOAD[:1000] if which == "partial" else PAYLOAD
    visible.write_bytes(data)
    snapshot = visible.stat()
    original_stat = Path.stat
    calls = []

    def disappears(path, *args, **kwargs):
        if path != watched:
            return original_stat(path, *args, **kwargs)
        calls.append(path)
        if len(calls) == 1:
            return snapshot
        raise FileNotFoundError(errno.ENOENT, "removed while checking weight", str(path))

    def report():
        return (weights.inventory()[0] if which == "alias" else weights.status())["tiny"]

    monkeypatch.setattr(Path, "stat", disappears)
    assert report()["stored"] == len(data)
    assert calls == [watched]
    assert report()["stored"] == 0
    assert calls == [watched, watched]


def test_inventory_reports_missing_weights_when_cache_directory_disappears(monkeypatch):
    folder = weights.paths.models_dir()
    file = pinned()
    model = catalog.Model("tiny", "Tiny", "me", "roformer", (file,), {"vocals": "vocals"}, "MIT", "https://x")
    monkeypatch.setattr(weights, "MODELS", {"tiny": model})

    def gone(path):
        assert path == folder
        raise FileNotFoundError(errno.ENOENT, "cache disappeared", str(path))

    monkeypatch.setattr(weights.os, "scandir", gone)
    report, unused = weights.inventory()
    assert report["tiny"] == {"present": False, "size": file.size, "missing": file.size, "stored": 0}
    assert unused == {"count": 0, "size": 0}


def test_inventory_skips_entries_that_disappear_after_enumeration(monkeypatch):
    folder = weights.paths.models_dir()

    def gone():
        raise FileNotFoundError(errno.ENOENT, "entry disappeared")

    @contextmanager
    def scan(path):
        assert path == folder
        yield [SimpleNamespace(name="vanished.ckpt", path=str(folder / "vanished.ckpt"), stat=gone)]

    monkeypatch.setattr(weights.os, "scandir", scan)
    _, unused = weights.inventory()
    assert unused == {"count": 0, "size": 0}


@pytest.mark.parametrize("stage", ["status", "inventory open", "inventory entry"])
@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO])
def test_cache_listing_does_not_hide_access_and_storage_errors(monkeypatch, stage, code):
    folder = weights.paths.models_dir()
    file = pinned()
    model = catalog.Model("tiny", "Tiny", "me", "roformer", (file,), {"vocals": "vocals"}, "MIT", "https://x")
    monkeypatch.setattr(weights, "MODELS", {"tiny": model})
    watched = folder / file.name
    watched.write_bytes(PAYLOAD)
    error = OSError(code, "cache failed", str(watched))
    original_stat = Path.stat

    def fail_stat(path, *args, **kwargs):
        if path == watched:
            raise error
        return original_stat(path, *args, **kwargs)

    def fail(*args):
        raise error

    @contextmanager
    def scan(path):
        assert path == folder
        yield [SimpleNamespace(name=file.name, path=str(watched), stat=fail)]

    if stage == "status":
        monkeypatch.setattr(Path, "stat", fail_stat)
        action = weights.status
    else:
        monkeypatch.setattr(weights.os, "scandir", fail if stage == "inventory open" else scan)
        action = weights.inventory

    with pytest.raises(OSError) as exc:
        action()
    assert exc.value is error


def test_removing_a_stopped_download_drops_its_partial_bytes(monkeypatch):
    file = pinned()
    model = catalog.Model("tiny", "Tiny", "me", "roformer", (file,), {"vocals": "vocals"}, "MIT", "https://x")
    monkeypatch.setattr(weights, "MODELS", {"tiny": model})
    part_of(file).write_bytes(PAYLOAD[:1000])
    assert weights.status()["tiny"]["stored"] == 1000
    weights.remove(model)
    assert not part_of(file).exists()
    assert weights.status()["tiny"]["stored"] == 0


def test_complete_partial_is_verified_and_published_without_another_request(monkeypatch):
    file = pinned()
    part = part_of(file)
    part.write_bytes(PAYLOAD)
    ranges = serve(monkeypatch)
    seen = []
    weights._download(file, seen.append)

    assert ranges == []
    assert seen == [file.size]
    assert not part.exists()
    assert weights.file_path(file).read_bytes() == PAYLOAD
    assert weights._ledger()[file.name][-1] == file.sha256
    assert weights._trusted(file)


@pytest.mark.parametrize("bad", [bytes(len(PAYLOAD)), PAYLOAD + b"extra"], ids=["wrong-hash", "oversized"])
def test_complete_but_invalid_partial_restarts_from_zero(monkeypatch, bad):
    file = pinned()
    part_of(file).write_bytes(bad)
    ranges = serve(monkeypatch)
    weights._download(file, lambda n: None)

    assert ranges == [None]
    assert not part_of(file).exists()
    assert weights.file_path(file).read_bytes() == PAYLOAD
    assert weights._trusted(file)


def test_failed_publish_preserves_the_complete_partial_for_retry(monkeypatch):
    file = pinned()
    part = part_of(file)
    part.write_bytes(PAYLOAD)
    ranges = serve(monkeypatch)

    handles = []
    digest = hashlib.file_digest

    def track(handle, algorithm):
        handles.append(handle)
        return digest(handle, algorithm)

    def fail(source, target):
        assert source == part and handles and handles[-1].closed
        raise PermissionError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(hashlib, "file_digest", track)
        patch.setattr(type(part), "replace", fail)
        with pytest.raises(PermissionError, match="busy"):
            weights._download(file, lambda n: None)
    assert part.read_bytes() == PAYLOAD
    assert not weights.file_path(file).exists()
    assert file.name not in weights._ledger()
    weights._download(file, lambda n: None)
    assert ranges == []
    assert weights.file_path(file).read_bytes() == PAYLOAD


def test_changed_partial_is_not_published_or_stamped(monkeypatch, tmp_path):
    file = pinned()
    part = part_of(file)
    part.write_bytes(PAYLOAD)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(bytes(file.size))
    digest = weights._sha256

    def change_after_read(path):
        result = digest(path)
        # Another writer replaced the path, not the file that was hashed.
        replacement.replace(path)
        return result

    monkeypatch.setattr(weights, "_sha256", change_after_read)
    with pytest.raises(OSError, match="changed during its integrity check"):
        weights._download(file, lambda n: None)
    assert not weights.file_path(file).exists()
    assert file.name not in weights._ledger()
    assert part.read_bytes() == bytes(file.size)


def test_two_fetchers_recover_a_complete_partial_only_once(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    file = pinned()
    model = catalog.Model("tiny", "Tiny", "me", "roformer", (file,), {"vocals": "vocals"}, "MIT", "https://x")
    part_of(file).write_bytes(PAYLOAD)
    ranges = serve(monkeypatch)
    calls = []
    digest = weights._sha256
    start = Barrier(2)

    def ready_to_fetch(folder, needed, label):
        start.wait(timeout=5)

    def count(path):
        calls.append(path)
        return digest(path)

    monkeypatch.setattr(weights.paths, "require_space", ready_to_fetch)
    monkeypatch.setattr(weights, "_sha256", count)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(weights.fetch, [model, model]))
    assert ranges == []
    assert calls == [part_of(file)]
    assert weights._trusted(file)
    assert weights.file_path(file).read_bytes() == PAYLOAD


def interrupted(monkeypatch, ends, *, payload=PAYLOAD):
    """Feed the standard HTTP response parser an in-memory stream that ends early."""
    ranges = []
    pauses = []

    def urlopen(request, timeout=None):
        wanted = request.get_header("Range")
        end = ends[len(ranges)]
        ranges.append(wanted)
        start = int(wanted[6:-1]) if wanted else 0
        size = len(payload)
        headers = ["HTTP/1.1 206 Partial Content" if start else "HTTP/1.1 200 OK"]
        headers.append(f"Content-Length: {size - start}")
        if start:
            headers.append(f"Content-Range: bytes {start}-{size - 1}/{size}")

        class Source:
            def makefile(self, mode):
                return io.BytesIO(("\r\n".join(headers) + "\r\n\r\n").encode() + payload[start:end])

        response = http.client.HTTPResponse(Source())
        response.begin()
        return response

    monkeypatch.setattr(weights.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(weights.time, "sleep", pauses.append)
    return ranges, pauses


def test_early_eof_retries_only_the_missing_suffix(monkeypatch):
    file = pinned()
    ranges, pauses = interrupted(monkeypatch, [1000, 9000, file.size])
    seen = []
    weights._download_with_retries(file, seen.append)

    assert ranges == [None, "bytes=1000-", "bytes=9000-"]
    assert pauses == [2, 4]
    assert seen == [1000, 9000, file.size]
    assert weights.file_path(file).read_bytes() == PAYLOAD
    assert weights._trusted(file)


def test_early_eof_stops_at_attempt_limit_without_losing_the_prefix(monkeypatch):
    file = pinned()
    ranges, pauses = interrupted(monkeypatch, [1000] * weights.ATTEMPTS)
    with pytest.raises(ConnectionError):
        weights._download_with_retries(file, lambda n: None)

    assert ranges == [None, "bytes=1000-", "bytes=1000-", "bytes=1000-"]
    assert pauses == [2, 4, 8]
    assert part_of(file).read_bytes() == PAYLOAD[:1000]
    assert not weights.file_path(file).exists()
    assert file.name not in weights._ledger()


def test_resumed_early_eof_still_requires_the_pinned_digest(monkeypatch):
    file = pinned()
    ranges, _ = interrupted(monkeypatch, [1000, file.size], payload=b"X" + PAYLOAD[1:])
    with pytest.raises(OSError, match="integrity"):
        weights._download_with_retries(file, lambda n: None)

    assert ranges == [None, "bytes=1000-"]
    assert not part_of(file).exists()
    assert not weights.file_path(file).exists()
    assert file.name not in weights._ledger()


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Content-Length": "50"},
        {"Content-Length": str(len(PAYLOAD) - 5)},
        {"Content-Length": str(len(PAYLOAD) - 5), "Content-Range": "bytes 9-10239/10240"},
        {
            "Content-Length": str(len(PAYLOAD) - 5),
            "Content-Range": "bytes 5-10239/10240",
            "Transfer-Encoding": "chunked",
        },
    ],
)
def test_short_or_ambiguous_partial_response_is_not_retried(monkeypatch, headers):
    file = pinned()
    part_of(file).write_bytes(PAYLOAD[:5])
    calls = []

    def short(request, timeout=None):
        calls.append(request.get_header("Range"))
        response = Response(PAYLOAD[5:55], 206)
        response.headers = headers
        return response

    monkeypatch.setattr(weights.urllib.request, "urlopen", short)
    with pytest.raises(OSError, match="integrity"):
        weights._download_with_retries(file, lambda n: None)
    assert calls == ["bytes=5-"]
    assert not part_of(file).exists()


@pytest.mark.parametrize("offset", [0, 743])
def test_large_download_reuses_one_block_for_every_read(monkeypatch, offset):
    file = pinned()
    monkeypatch.setattr(weights, "CHUNK", 1024)
    if offset:
        part_of(file).write_bytes(PAYLOAD[:offset])
    blocks = []

    class Measured(Response):
        def readinto(self, block):
            blocks.append(block)
            return super().readinto(block)

    def serve_blocks(request, timeout=None):
        assert request.get_header("Range") == (f"bytes={offset}-" if offset else None)
        return Measured(PAYLOAD[offset:], 206 if offset else 200)

    seen = []
    monkeypatch.setattr(weights.urllib.request, "urlopen", serve_blocks)
    weights._download(file, seen.append)

    assert len(blocks) > 2
    assert all(buf is blocks[0] and len(buf) == 1024 for buf in blocks)
    assert seen == [*range(offset + 1024, file.size, 1024), file.size]
    assert weights.file_path(file).read_bytes() == PAYLOAD
    assert weights._trusted(file)


def test_large_download_keeps_read_only_response_support(monkeypatch):
    monkeypatch.setattr(weights, "CHUNK", 1024)

    class ReadOnly:
        read = io.BytesIO(PAYLOAD).read

    assert b"".join(weights._download_chunks(ReadOnly(), len(PAYLOAD))) == PAYLOAD


def test_inventory_checks_live_sizes_and_leftovers_with_one_scan(monkeypatch):
    folder = weights.paths.models_dir()
    file = pinned()
    model = catalog.Model("tiny", "Tiny", "me", "roformer", (file,), {"vocals": "vocals"}, "MIT", "https://x")
    monkeypatch.setattr(weights, "MODELS", {"tiny": model})
    monkeypatch.setattr(weights, "file_names", lambda: {file.name})
    (folder / "folder").mkdir()
    (folder / "tiny.ckpt.lock").touch()
    (folder / "verified.json").write_text("{}")
    (folder / "verified.json.lock").touch()
    (folder / "unused.lock").write_bytes(b"old")
    part = part_of(file)
    part.write_bytes(PAYLOAD + b"extra")
    scans = []
    scan = weights.os.scandir

    def track(path):
        scans.append(path)
        return scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(weights.os, "scandir", track)
        report, unused = weights.inventory()
    assert scans == [folder]
    assert report == weights.status()
    assert unused == {"count": 1, "size": 3}
    assert not report["tiny"]["present"] and report["tiny"]["stored"] == len(PAYLOAD)
    part.replace(folder / file.name)
    (folder / file.name).write_bytes(bytes(len(PAYLOAD)))
    assert weights.inventory()[0]["tiny"]["present"]
    # A display-only size match must not mark a same-length corrupt file trusted.
    assert not weights._trusted(file)
    (folder / file.name).unlink()
    (folder / file.name.upper()).write_bytes(PAYLOAD)
    report, unused = weights.inventory()
    assert report == weights.status()
    assert unused == {"count": 2, "size": 3 + len(PAYLOAD)}


def test_inventory_matches_regular_files_and_broken_links():
    folder = weights.paths.models_dir()
    item = folder / "leftover"
    item.write_bytes(b"data")
    try:
        (folder / "link").symlink_to(item)
        (folder / "broken").symlink_to(folder / "missing")
        (folder / "cycle").symlink_to(folder / "cycle")
    except OSError:
        pytest.skip("symlinks unavailable")
    report, unused = weights.inventory()
    assert report == weights.status()
    leftovers = weights.unused()
    assert unused == {"count": len(leftovers), "size": sum(p.stat().st_size for p in leftovers)}
