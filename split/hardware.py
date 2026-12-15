"""Name the inference device at launch without importing torch.

Only the worker can tell for sure which device torch will use: it imports torch (about
490 MiB and a few seconds of CPU) and asks CUDA. The app remembers the worker's last
answer next to a fingerprint of everything that could change it (graphics adapters and
driver versions, the installed torch build, the app version and the device overrides)
and shows that answer on later launches while the fingerprint still matches, so the
worker can wait until a file is staged. Reading the fingerprint loads no GPU library.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

from . import __version__, paths

CPU = {"kind": "cpu", "name": "CPU", "memory": 0, "note": ""}
_DISPLAY_CLASS = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"


def _adapters() -> list[str]:
    """Graphics adapters and their driver versions, from places that need no driver call."""
    found = []
    if sys.platform == "win32":
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _DISPLAY_CLASS) as display:
            index = 0
            while True:
                try:
                    name = winreg.EnumKey(display, index)
                except OSError:
                    break
                index += 1
                with contextlib.suppress(OSError), winreg.OpenKey(display, name) as adapter:
                    values = (winreg.QueryValueEx(adapter, v)[0] for v in ("DriverDesc", "DriverVersion"))
                    found.append(" ".join(map(str, values)))
    elif sys.platform == "darwin":
        import platform

        found.append(f"{platform.machine()} {platform.mac_ver()[0]}")
    else:
        root = Path("/proc/driver/nvidia")
        with contextlib.suppress(OSError):
            found.append((root / "version").read_text().splitlines()[0])
        with contextlib.suppress(OSError):
            for info in sorted((root / "gpus").glob("*/information")):
                found.append(next(line for line in info.read_text().splitlines() if line.startswith("Model")))
        # WSL reaches the Windows driver through this device instead of /proc/driver/nvidia
        if os.path.exists("/dev/dxg"):
            found.append("dxg")
    return sorted(found)


def _torch_build() -> str:
    """torch's version file says which CUDA kernels it carries; read it without importing torch."""
    with contextlib.suppress(Exception):
        spec = importlib.util.find_spec("torch")
        if spec and spec.origin:
            return Path(spec.origin).with_name("version.py").read_text()
    return ""


def fingerprint() -> str:
    try:
        adapters = _adapters()
    except OSError:
        adapters = ["unknown"]
    parts = [
        sys.platform,
        __version__,
        _torch_build(),
        *(f"{name}={os.environ.get(name, '')}" for name in ("SPLIT_DEVICE", "CUDA_VISIBLE_DEVICES")),
        *adapters,
    ]
    return hashlib.blake2b("\n".join(parts).encode(), digest_size=16).hexdigest()


def _cache() -> Path:
    return paths.data_root() / "device.json"


def probe() -> dict | None:
    """The device the worker will report, when it is known without starting the worker."""
    if os.environ.get("SPLIT_DEVICE") == "cpu" and sys.platform != "darwin":
        # engine.describe_device hides every CUDA device; only macOS could still offer MPS
        return dict(CPU)
    try:
        saved = json.loads(_cache().read_text())
        if saved["key"] == fingerprint() and isinstance(saved["device"], dict):
            return saved["device"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def remember(device: dict) -> None:
    """Keep the worker's answer for the next launch; a failed write only costs an early worker."""
    cache = _cache()
    record = json.dumps({"key": fingerprint(), "device": device})
    with contextlib.suppress(OSError):
        if cache.read_text() == record:
            return
    temporary = cache.with_suffix(".tmp")
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(record)
        temporary.replace(cache)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
