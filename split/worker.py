"""The process the desktop app starts for audio work.

Requests and replies are JSON, one object per line. Without arguments it separates songs until its
input closes; `mix` and `zip` answer one request and exit without loading torch.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import zipfile
from pathlib import Path


class Outbox:
    def __init__(self, stream) -> None:
        self._stream = stream

    def put(self, message: dict) -> None:
        self._stream.write(json.dumps(message) + "\n")
        self._stream.flush()


def _point_handles_at_descriptors() -> None:
    """Give child processes the redirected stdin and stdout; the packaged engine keeps the closed ones."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.SetStdHandle.argtypes = [wintypes.DWORD, wintypes.HANDLE]
    for number, fd in ((-10, 0), (-11, 1)):
        kernel32.SetStdHandle(number, msvcrt.get_osfhandle(fd))


def _requests(stream) -> queue.Queue:
    """Queue every request, and end the process when the app closes the pipe or dies."""
    inbox = queue.Queue()

    def read() -> None:
        for line in stream:
            inbox.put(json.loads(line))
        # a job may be on the GPU; nothing is left to hand its result to
        os._exit(0)

    threading.Thread(target=read, name="split-requests", daemon=True).start()
    return inbox


def mix(request: dict) -> None:
    from . import media, paths

    paths.expose_ffmpeg()
    dest, fmt = Path(request["dest"]), request["format"]
    with tempfile.TemporaryDirectory(prefix="mix.", dir=request["work"]) as work:
        wav, encoded = Path(work) / "mix.wav", Path(work) / f"encoded.{fmt}"
        source, gain = media.mixdown([Path(p) for p in request["sources"]], wav, request["gains"])
        media.encode(wav, encoded, fmt, source, gain)
        partial = dest.with_name(dest.name + ".part")
        try:
            shutil.copyfile(encoded, partial)
            partial.replace(dest)
        finally:
            partial.unlink(missing_ok=True)


def zip_stems(request: dict) -> None:
    dest = Path(request["dest"])
    partial = dest.with_name(dest.name + ".part")
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_STORED) as archive:
            for file in request["files"]:
                archive.write(file["path"], file["name"])
        partial.replace(dest)
    finally:
        partial.unlink(missing_ok=True)


def self_test() -> None:
    """Check a packaged engine: every module loaded by name is there, and ffmpeg runs."""
    import importlib
    import pkgutil

    import torch

    from . import engine, media, paths

    paths.expose_ffmpeg()
    engine._silence_progress_bars()
    engine._separator_class()
    engine._speed_up_roformers()
    engine._stream_roformers()
    engine._stream_demucs()
    separator = "audio_separator.separator"
    for name in ("mdxc_separator", "demucs_separator"):
        importlib.import_module(f"{separator}.architectures.{name}")
    for name in ("uvr_lib_v5.roformer", "uvr_lib_v5.demucs", "roformer"):
        package = importlib.import_module(f"{separator}.{name}")
        for module in pkgutil.iter_modules(package.__path__, f"{package.__name__}."):
            if not module.name.endswith(".__main__"):
                importlib.import_module(module.name)
    with tempfile.TemporaryDirectory() as work:
        wav = Path(work) / "tone.wav"
        import numpy as np
        import soundfile as sf

        sf.write(wav, np.zeros((4410, 2)), 44100)
        media.decode(wav, Path(work) / "decoded.wav")
    print(f"torch {torch.__version__}, cuda {torch.version.cuda}, {engine.describe_device()}")


ONE_SHOT = {"mix": mix, "zip": zip_stems}


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else None
    # libraries print to stdout; only replies may reach the app through it
    outbox = Outbox(open(os.dup(1), "w", encoding="utf-8", newline="\n"))  # noqa: SIM115
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    # libraries and ffmpeg inspect stdin as they start, which would wait on the pending read below
    requests = open(os.dup(0), encoding="utf-8")  # noqa: SIM115
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    if sys.platform == "win32":
        _point_handles_at_descriptors()
    if mode == "--self-test":
        self_test()
        return 0
    if mode is None:
        from . import engine

        engine.worker_main(_requests(requests), outbox)
        return 0
    try:
        ONE_SHOT[mode](json.loads(requests.readline()))
        outbox.put({"type": "done"})
    except Exception as exc:
        outbox.put({"type": "error", "message": str(exc) or type(exc).__name__})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
