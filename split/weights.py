"""Model weight files on disk: resumable, hash-pinned downloads."""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import os
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import paths
from .catalog import MODELS, Model, WeightFile, file_names

USER_AGENT = "split-stem-separator"
_LEDGER_NAME = "verified.json"
CHUNK = 1 << 20
DIRECT_CHECK_LIMIT = 8 << 10  # every pinned config fits in one small read
ATTEMPTS = 4
# room for the ledger, configs and a little slack beyond the weights themselves
SPARE = 64 << 20

Progress = Callable[[int, int], None]

_lock = threading.Lock()


def file_path(file: WeightFile) -> Path:
    return paths.models_dir() / file.name


def missing_files(model: Model, deep: bool = True) -> list[WeightFile]:
    return [f for f in model.files if not _trusted(f, deep)]


def cached_files(files: Iterable[WeightFile]) -> set[str]:
    """Verify local files without creating a cache or stamping its ledger."""
    return {file.name for file in files if _trusted(file, read_only=True)}


def status() -> dict[str, dict]:
    # Resolve the shared folder once per refresh, not once per weight and partial.
    # This display-only size check never replaces the worker's deep verification.
    folder = paths.models_dir()

    return _report(lambda name: _regular_size(folder / name))


def _report(disk_size: Callable[[str], int | None]) -> dict[str, dict]:
    report = {}
    for model in MODELS.values():
        size = model.size
        todo = [f for f in model.files if disk_size(f.name) != f.size]
        missing = sum(f.size for f in todo)
        partial = sum(min(disk_size(f.name + ".part") or 0, f.size) for f in todo)
        report[model.id] = {
            "present": missing == 0,
            "size": size,
            "missing": missing,
            "stored": size - missing + partial,
        }
    return report


def _regular_size(path: Path | os.DirEntry[str]) -> int | None:
    """Get file type and size from one snapshot; ignore only unavailable entries."""
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        # ERROR_CANT_RESOLVE_FILENAME is the Windows equivalent for a symlink loop.
        if exc.errno == errno.ELOOP or getattr(exc, "winerror", None) == 1921:
            return None
        raise
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def fetch(model: Model, progress: Progress | None = None) -> None:
    todo = missing_files(model)
    total = sum(f.size for f in todo)
    if todo:
        partial = sum(_partial_size(f) for f in todo)
        paths.require_space(paths.models_dir(), total - partial + SPARE, f"Downloading {model.label}")
    done = 0
    for file in todo:
        # the app prefetches in its own process while the worker may want the same file
        with _claim(file_path(file)):
            if not _trusted(file):
                _download_with_retries(file, lambda n, base=done: progress and progress(base + n, total))
        done += file.size
        if progress:
            progress(done, total)


@contextmanager
def _claim(path: Path) -> Iterator[None]:
    """Lock a weight or the ledger across processes; the OS releases it on exit."""
    lock = path.with_name(path.name + ".lock")
    with lock.open("a+b") as handle:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            # Weight downloads can take minutes. For tiny ledger writes,
            # avoid the one-second retry interval of Windows' blocking lock.
            ledger = path.name == _LEDGER_NAME
            mode = msvcrt.LK_NBLCK if ledger else msvcrt.LK_LOCK
            deadline = time.monotonic() + 10
            while True:
                try:
                    msvcrt.locking(handle.fileno(), mode, 1)
                    break
                except OSError:
                    if not ledger:
                        continue  # LK_LOCK already waited about ten seconds
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def keep_checkpoint(path: Path) -> Iterator[bool]:
    """Protect a mapped checkpoint from file changes made by Split."""
    with ExitStack() as stack:
        try:
            stack.enter_context(_claim(path))
        except OSError as exc:
            # Advanced setups can have readable weights in a read-only directory.
            # In that case keep the old non-mapped load, still weights-only.
            if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
                raise
            yield False
        else:
            yield True


def _kept_names() -> set[str]:
    names = file_names()
    return (
        names
        | {_LEDGER_NAME, _LEDGER_NAME + ".lock"}
        | {f"{name}.{tail}" for name in names for tail in ("part", "lock")}
    )


def unused() -> list[Path]:
    """Files in the models folder that no catalog model names: older checkpoints and caches."""
    keep = _kept_names()
    return sorted(p for p in paths.models_dir().iterdir() if p.name not in keep and p.is_file())


def inventory() -> tuple[dict[str, dict], dict[str, int]]:
    """One live, display-only directory scan for both model sizes and leftovers."""
    folder = paths.models_dir()
    keep = _kept_names()
    spellings = None
    sizes = {}
    count = total = 0
    try:
        scan = os.scandir(folder)
    except FileNotFoundError:
        # Another process can remove the directory after models_dir resolves it.
        return _report(sizes.get), {"count": 0, "size": 0}
    with scan as entries:
        for entry in entries:
            name = entry.name
            if name in keep and (name.endswith(".lock") or name == _LEDGER_NAME):
                continue
            size = _regular_size(entry)
            if size is None:
                continue
            if name in keep:
                sizes[name] = size
            else:
                count += 1
                total += size
                # Preserve exact leftover names. For the model status only,
                # let the filesystem decide if a different spelling is an alias.
                if spellings is None:
                    spellings = {item.casefold(): item for item in keep}
                canonical = spellings.get(name.casefold())
                if canonical and canonical not in sizes:
                    size = _regular_size(folder / canonical)
                    if size is not None:
                        sizes[canonical] = size
    return _report(sizes.get), {"count": count, "size": total}


def remove_unused() -> int:
    freed = 0
    for path in unused():
        size = path.stat().st_size
        path.unlink(missing_ok=True)
        freed += size
    return freed


def remove(model: Model) -> None:
    keep = {
        f.name
        for m in MODELS.values()
        if m.id != model.id and not missing_files(m, deep=False)
        for f in m.files
    }
    for file in model.files:
        if file.name not in keep:
            with _claim(file_path(file)):
                file_path(file).unlink(missing_ok=True)
                file_path(file).with_name(file.name + ".part").unlink(missing_ok=True)
                _forget(file)


def _partial_size(file: WeightFile) -> int:
    part = file_path(file).with_name(file.name + ".part")
    return min(part.stat().st_size, file.size) if part.is_file() else 0


def _transient(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(exc, urllib.error.URLError | TimeoutError | ConnectionError | http.client.HTTPException)


def _download_with_retries(file: WeightFile, progress: Callable[[int], None]) -> None:
    # each attempt resumes from the .part file, so a dropped connection costs only the lost chunk
    for attempt in range(ATTEMPTS):
        try:
            return _download(file, progress)
        except Exception as exc:
            if attempt == ATTEMPTS - 1 or not _transient(exc):
                raise
            time.sleep(2 * 2**attempt)


def _download(file: WeightFile, progress: Callable[[int], None]) -> None:
    target = file_path(file)
    part = target.with_name(target.name + ".part")
    offset = part.stat().st_size if part.exists() else 0
    if offset >= file.size:
        # A stopped worker may have finished writing but not yet published the file.
        # Size alone is never enough, even when resuming under the download lock.
        if offset == file.size and _verified_partial(part, file):
            part.replace(target)
            _remember(file)
            progress(offset)
            return
        part.unlink()
        offset = 0
    request = urllib.request.Request(file.url, headers={"User-Agent": USER_AGENT})
    if offset:
        request.add_header("Range", f"bytes={offset}-")
    with urllib.request.urlopen(request, timeout=60) as response:
        if offset and response.status != 206:
            offset = 0
        digest = _sha256(part) if offset else hashlib.sha256()
        with part.open("ab" if offset else "wb") as out:
            written = offset
            for chunk in _download_chunks(response, file.size - offset):
                written += len(chunk)
                if written > file.size:
                    raise OSError(f"{file.name} is larger than expected")
                out.write(chunk)
                digest.update(chunk)
                progress(written)
        # HTTPResponse.read(n) can signal early EOF with an empty chunk, not
        # an exception. Only resume a response that promised the exact remainder.
        if written < file.size and _expected_body(response, offset, file.size):
            raise ConnectionError(f"{file.name} stopped after {written} of {file.size} bytes")
    if written != file.size or digest.hexdigest() != file.sha256:
        part.unlink(missing_ok=True)
        raise OSError(f"{file.name} failed its integrity check, try downloading again")
    part.replace(target)
    _remember(file)


def _download_chunks(response, remaining: int) -> Iterator[bytes | memoryview]:
    # Small configs and short tails don't need a full reusable block.
    if remaining < 2 * CHUNK or not hasattr(response, "readinto"):
        while chunk := response.read(CHUNK):
            yield chunk
        return
    # The caller writes and hashes each view before the next read overwrites it.
    block = memoryview(bytearray(CHUNK))
    while count := response.readinto(block):
        yield block[:count]


def _expected_body(response, offset: int, size: int) -> bool:
    headers = getattr(response, "headers", {})
    if headers.get("Content-Length") != str(size - offset) or headers.get("Transfer-Encoding"):
        return False
    if response.status == 200:
        return offset == 0
    return response.status == 206 and headers.get("Content-Range") == f"bytes {offset}-{size - 1}/{size}"


def _verified_partial(part: Path, file: WeightFile) -> bool:
    before = part.stat(follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        return False
    valid = _sha256(part).hexdigest() == file.sha256
    # Another process may have replaced the path while we read the previous file.
    after = part.stat(follow_symlinks=False)
    if (
        not os.path.samestat(before, after)
        or before.st_size != file.size
        or after.st_size != file.size
        or before.st_mtime_ns != after.st_mtime_ns
    ):
        raise OSError(f"{file.name} changed during its integrity check, try downloading again")
    return valid


def _sha256(path: Path):
    # file_digest reuses a bounded buffer, including for large resumed downloads.
    with path.open("rb", buffering=0) as fh:
        return hashlib.file_digest(fh, "sha256")


def _ledger_path() -> Path:
    return paths.models_dir() / _LEDGER_NAME


def _ledger(path: Path | None = None) -> dict[str, list]:
    try:
        data = json.loads((path if path is not None else _ledger_path()).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _stamp(path: Path) -> list:
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def _save_ledger(ledger: dict[str, list]) -> None:
    # the app and the worker both record verified files, so each writes its own temporary
    temporary = _ledger_path().with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(ledger))
    temporary.replace(_ledger_path())


def _remember(file: WeightFile) -> None:
    # Parent prefetch and worker downloads can finish different files
    # together. Atomic replace alone would lose one verified stamp.
    path = file_path(file)
    stamp = _stamp(path)
    with _lock, _claim(_ledger_path()):
        ledger = _ledger()
        if _stamp(path) != stamp:
            raise OSError(f"{file.name} changed during its integrity check, try downloading again")
        ledger[file.name] = [*stamp, file.sha256]
        _save_ledger(ledger)


def _forget(file: WeightFile) -> None:
    with _lock, _claim(_ledger_path()):
        ledger = _ledger()
        if ledger.pop(file.name, None) is not None:
            _save_ledger(ledger)


def _trusted(file: WeightFile, deep: bool = True, *, read_only: bool = False) -> bool:
    path = paths.models_dir(create=False) / file.name if read_only else file_path(file)
    if not path.is_file() or path.stat().st_size != file.size:
        return False
    if not deep:
        return True
    if file.size <= DIRECT_CHECK_LIMIT:
        # Same-size edits can share a write timestamp. For small files checking
        # the actual bytes is cheap, so don't accept a cached stamp.
        with path.open("rb") as source:
            data = source.read(file.size + 1)
        return len(data) == file.size and hashlib.sha256(data).hexdigest() == file.sha256
    ledger = _ledger(path.parent / _LEDGER_NAME) if read_only else _ledger()
    if ledger.get(file.name) == [*_stamp(path), file.sha256]:
        return True
    # Files from older builds may have no ledger entry.
    if _sha256(path).hexdigest() != file.sha256:
        return False
    if not read_only:
        _remember(file)
    return True
