# the engine the app downloads on first run: dist/split-engine/split-engine.exe with _internal/
# run through packaging/build.ps1, which fetches the pinned ffmpeg into build/ffmpeg first
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).parent
FFMPEG = ROOT / "build" / "ffmpeg"

a = Analysis(
    [str(ROOT / "packaging" / "engine.py")],
    pathex=[str(ROOT)],
    binaries=[(str(FFMPEG / "ffmpeg.exe"), ".")],
    datas=[
        (str(ROOT / "LICENSE-MIT"), "licenses"),
        (str(ROOT / "LICENSE-APACHE"), "licenses"),
        (str(ROOT / "THIRD_PARTY_NOTICES.md"), "licenses"),
        (str(FFMPEG / "LICENSE"), "licenses/ffmpeg"),
        *collect_data_files("audio_separator", excludes=["**/__pycache__/**"]),
        *copy_metadata("audio-separator"),
    ],
    hiddenimports=[
        "split.engine",
        "audio_separator.separator.architectures.mdxc_separator",
        "audio_separator.separator.architectures.demucs_separator",
        *collect_submodules("audio_separator.separator.uvr_lib_v5.roformer"),
        *collect_submodules("audio_separator.separator.uvr_lib_v5.demucs"),
        *collect_submodules("audio_separator.separator.roformer"),
    ],
    excludes=[
        "audio_separator.separator.architectures.mdx_separator",
        "audio_separator.separator.architectures.vr_separator",
        "onnx",
        "onnx2torch",
        "torchvision",
        "sklearn",
        "PIL",
        "tkinter",
        "matplotlib",
        "IPython",
        "pytest",
    ],
    noarchive=False,
)
# no library in the engine imports or loads these two. a newer torch brings other names, to be checked again
unused = {"cusolverMg64_12.dll", "nvrtc64_130_0.alt.dll"}
a.binaries = [entry for entry in a.binaries if Path(entry[0]).name not in unused]
exe = EXE(
    PYZ(a.pure),
    a.scripts,
    [],
    exclude_binaries=True,
    name="split-engine",
    icon=str(ROOT / "assets" / "icon.ico"),
    console=True,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="split-engine", upx=False)
