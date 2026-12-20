"""Where Split reads bundled files and keeps models, jobs and logs."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sys
from contextlib import ExitStack, suppress
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> Path:
    if frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return PACKAGE_DIR.parent


def web_dir() -> Path:
    for candidate in (bundle_dir() / "web", PACKAGE_DIR / "web"):
        if (candidate / "index.html").is_file():
            return candidate
    raise FileNotFoundError("web ui files are missing from this installation")


def data_root() -> Path:
    if override := os.environ.get("SPLIT_HOME"):
        return Path(override)
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Split"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Split"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "split"


def instance_file() -> Path:
    """Where the open desktop app leaves its port and token."""
    return data_root() / "instance.json"


def read_instance_endpoint() -> tuple[int, str | None] | None:
    """Read one desktop instance snapshot, ignoring missing or malformed records."""
    try:
        info = json.loads(instance_file().read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict):
        return None
    port = info.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        return None
    token = info.get("token")
    return port, token if isinstance(token, str) and token else None


def models_dir(*, create: bool = True) -> Path:
    folder = data_root() / "models"
    return _ensure(folder) if create else folder


def jobs_dir() -> Path:
    return _ensure(data_root() / "jobs")


def logs_dir() -> Path:
    return _ensure(data_root() / "logs")


def _ensure(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_to_file_if_headless(name: str) -> None:
    """Windowed builds start without stdout/stderr; give library logging somewhere to go."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log = logs_dir() / f"{name}.log"
    if log.exists() and log.stat().st_size > 5_000_000:
        log.unlink()
    stream = open(log, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    sys.stdout = sys.stdout or stream
    sys.stderr = sys.stderr or stream


def legacy_model_dirs() -> list[Path]:
    # older builds kept weights next to the exe or in the source checkout
    roots = [Path(sys.executable).resolve().parent] if frozen() else [PACKAGE_DIR.parent]
    return [root / "models_cache" for root in roots if (root / "models_cache").is_dir()]


def migrate_legacy_models(keep: set[str], target: Path | None = None) -> int:
    """Adopt recognized weights and leave anything else in the legacy cache."""
    target = target or models_dir()
    moved = 0
    for legacy in legacy_model_dirs():
        for entry in legacy.iterdir():
            destination = target / entry.name
            if (
                entry.name in keep
                and entry.is_file(follow_symlinks=False)
                and not destination.exists(follow_symlinks=False)
            ):
                shutil.move(entry, destination)
                moved += 1
        # A nonempty cache can still contain custom models or conflicting files.
        with suppress(OSError):
            legacy.rmdir()
    return moved


def ffmpeg_bin() -> str:
    name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    for candidate in (bundle_dir() / name, bundle_dir() / "tools" / name):
        if candidate.is_file():
            return str(candidate)
    if found := shutil.which("ffmpeg"):
        return found
    raise FileNotFoundError("ffmpeg was not found. Install it and make sure it is on PATH.")


def expose_ffmpeg() -> None:
    # audio-separator and pydub shell out to whatever ffmpeg PATH resolves first
    try:
        folder = str(Path(ffmpeg_bin()).parent)
    except FileNotFoundError:
        return
    if folder not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", "")


class NoSpace(OSError):
    pass


def readable_size(size: float) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{max(1, round(size / 1e6))} MB"


def free_stem_names(
    folder: Path, name: str, stems: list[str], fmt: str, numbers: dict | None = None
) -> dict[str, Path]:
    """Where each stem lands as "name - stem.fmt", numbering the name until nothing would be overwritten."""
    number = 1
    if numbers is not None:
        # Only skip suffixes already tried in this export, for this exact set
        # of outputs. A different stem selection can use a lower number.
        key = (folder, name, tuple(stems), fmt)
        number = numbers.get(key, 1)
    while True:
        base = name if number == 1 else f"{name} ({number})"
        targets = {}
        for stem in stems:
            target = folder / f"{base} - {stem}.{fmt}"
            if target.exists(follow_symlinks=False):
                break
            targets[stem] = target
        else:
            if numbers is not None:
                numbers[key] = number + 1
            return targets
        number += 1


def copy_audio(source, dest) -> None:
    """Bound each simultaneous upload or stem export to one 256 KiB read."""
    while block := source.read(256 << 10):
        dest.write(block)
        del block  # don't hold the previous block during the next read


def _copy_export(source, dest) -> None:
    # Only freshly opened export files reach here. Do not call fileno() on an
    # upload spool: it would make an in-memory upload spill to disk.
    copy_range = getattr(os, "copy_file_range", None)
    if copy_range is not None:
        src, dst = source.fileno(), dest.fileno()
        try:
            while copy_range(src, dst, 16 << 20):
                pass
        except OSError as exc:
            if exc.errno not in (errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise
    # Cross-device or unsupported copies may already have copied a prefix.
    # Both descriptors are at its end. Also handle filesystems reporting
    # zero bytes without reaching EOF.
    copy_audio(source, dest)


def export_stems(
    source_dir: Path,
    outputs: dict[str, str],
    folder: Path,
    name: str,
    fmt: str,
    *,
    temporary: bool = False,
    numbers: dict | None = None,
) -> dict[str, Path]:
    """Claim each filename exclusively. On a collision, retry the whole song with the next free number."""
    while True:
        targets = free_stem_names(folder, name, list(outputs), fmt, numbers)
        with ExitStack() as rollback:
            for stem, target in targets.items():
                source = source_dir / outputs[stem]
                if temporary:
                    # The CLI discards its work folder, so a link saves a full copy on the same drive.
                    # Desktop exports must stay independent of the stems in the session.
                    try:
                        target.hardlink_to(source)
                    except FileExistsError:
                        break
                    except OSError:
                        pass  # another drive or a filesystem without hard links
                    else:
                        rollback.callback(target.unlink, missing_ok=True)
                        continue
                try:
                    dest = target.open("xb")
                except FileExistsError:
                    break
                rollback.callback(target.unlink, missing_ok=True)
                with dest, source.open("rb") as src:
                    _copy_export(src, dest)
            else:
                rollback.pop_all()
                return targets


def require_space(folder: Path, needed: int, purpose: str) -> None:
    free = shutil.disk_usage(folder).free
    if free < needed:
        raise NoSpace(
            f"{purpose} needs about {readable_size(needed)} free on {folder.anchor or folder}, "
            f"and only {readable_size(free)} is left"
        )
