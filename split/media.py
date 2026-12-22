"""Decoding, encoding, mixdown and waveform peaks around ffmpeg and soundfile."""

from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from .catalog import DEFAULT_WORK_RATE
from .paths import ffmpeg_bin

# zipping stems needs no samples, so the audio libraries load with the first decode or mix
if TYPE_CHECKING:
    import numpy as np
    import soundfile as sf

WORK_RATE = DEFAULT_WORK_RATE
PEAK_BUCKETS = 2400
PEAK_READ_SAMPLES = 1 << 15
MIX_FRAMES = 1 << 16
GAIN_FRAMES = 1 << 15
# -0.1 dBFS, leaving room for overshoot when resampling back to the source rate
CEILING = 0.989

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


@dataclass(frozen=True)
class Source:
    sample_rate: int
    channels: int
    duration: float


class MediaError(RuntimeError):
    pass


def _ffmpeg(*args: str | Path) -> subprocess.CompletedProcess:
    command = [ffmpeg_bin(), "-hide_banner", "-nostdin", "-y", *map(str, args)]
    # ffmpeg writes utf-8 whatever the console code page, and names a non-ascii source in it
    return subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW
    )


def _audio_modules():
    # Keep the same import order and fail before creating output if either is unavailable.
    import numpy as np
    import soundfile as sf

    return np, sf


def decode(source: Path, dest: Path, *, work_rate: int = WORK_RATE) -> Source:
    """Decode any container to stereo float WAV at the active model's sample rate."""
    _, sf = _audio_modules()

    result = _ffmpeg(
        "-i", source, "-map", "0:a:0", "-vn", "-ac", "2", "-ar", work_rate, "-c:a", "pcm_f32le", dest
    )
    if result.returncode != 0 or not dest.is_file():
        reason = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise MediaError(f"Could not read {source.name}: {reason}")
    stream = re.search(r"Audio: [^\n]*?(\d+) Hz, ([^,\n]+)", result.stderr)
    rate = int(stream.group(1)) if stream else work_rate
    layout = stream.group(2).strip() if stream else "stereo"
    # older ffmpeg builds print "1 channels" where newer ones print "mono"
    channels = 1 if layout == "mono" or layout.startswith("1 channel") else 2
    info = sf.info(dest)
    if info.frames == 0:
        raise MediaError(f"{source.name} has no audio")
    return Source(sample_rate=rate, channels=channels, duration=info.duration)


def _encode_args(dest: Path, fmt: str, source: Source, gain: float) -> list[str | Path]:
    codec = {
        "wav": ["-c:a", "pcm_s24le"],
        "flac": "-c:a flac -sample_fmt s32 -bits_per_raw_sample 24 -compression_level 8".split(),
        "mp3": ["-c:a", "libmp3lame", "-b:a", "320k"],
    }[fmt]
    shape = ["-ar", str(source.sample_rate), "-ac", str(source.channels)]
    if fmt == "mp3":
        shape = ["-ar", str(min(source.sample_rate, 48000)), "-ac", str(source.channels)]
    level = ["-af", f"volume={gain:.6f}"] if gain != 1.0 else []
    return [*level, *shape, *codec, dest]


def encode(
    wav: Path,
    dest: Path,
    fmt: str,
    source: Source,
    gain: float = 1.0,
    *,
    also_flac: Path | None = None,
    parallel: bool = False,
) -> None:
    """Encode an export and optional lossless companion from one input read."""
    args = _encode_args(dest, fmt, source, gain)
    if also_flac is not None:
        # Keep each format's own channel count, rate, trim and codec options.
        args.extend(_encode_args(also_flac, "flac", source, gain))
    # FFmpeg defaults to one filter pool per graph, sized to all CPU cores.
    # Split's gain/rate filters are small; when exporting several files, let
    # the independent encoders run in parallel instead of multiplying pools.
    filters = ("-filter_threads", "1") if parallel or also_flac is not None else ()
    result = _ffmpeg(*filters, "-i", wav, *args)
    if result.returncode != 0:
        reason = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
        label = f"{dest.name} and {also_flac.name}" if also_flac is not None else dest.name
        raise MediaError(f"Could not encode {label}: {reason}")


def _mix_blocks(tracks: list[tuple[sf.SoundFile, float]], output: sf.SoundFile, measure: bool) -> float:
    np, _ = _audio_modules()

    # Reuse a scratch block per channel count. Mono broadcasts over stereo as in a full-array sum.
    capacity = min(MIX_FRAMES, max(track.frames for track, _ in tracks)) or 1
    # Read a full-width first lane straight into the accumulator. A narrower first lane
    # still needs a scratch block to broadcast mono over the output channels.
    direct = tracks[0][0].channels == output.channels
    widths = {track.channels for track, _ in (tracks[1:] if direct else tracks)}
    scratch = {n: np.empty((capacity, n), dtype="float32") for n in widths}
    total = np.empty((capacity, output.channels), dtype="float32")
    loudest = 0.0
    while True:
        used = 0
        for index, (track, gain) in enumerate(tracks):
            block = total if index == 0 and direct else scratch[track.channels]
            count = track.buffer_read_into(block, "float32")
            used = max(used, count)
            if gain != 1.0:
                block[:count] *= gain
            if count < capacity:
                block[count:] = 0  # shorter stems contribute silence
            if index:
                total += block
            elif not direct:
                total[:] = block
        if used:
            mixed = total[:used]
            output.write(mixed)
            if measure:
                # The FLOAT samples are on disk and this buffer is overwritten on the next pass.
                loudest = np.maximum(loudest, np.abs(mixed, out=mixed).max())
        if used < capacity:
            return float(loudest)


def mix(sources: list[Path], dest: Path, gains: list[float] | None = None) -> Source:
    """Sum stems sample-by-sample, each scaled by its gain; folds model outputs and renders mixdowns."""
    source, _ = _mix(sources, dest, gains, measure=False)
    return source


def mixdown(sources: list[Path], dest: Path, gains: list[float]) -> tuple[Source, float]:
    """Mix the heard lanes and measure their trim without reading back the whole mix."""
    np, _ = _audio_modules()

    source, loudest = _mix(sources, dest, gains, measure=True)
    # NaN invalidates a whole group in peak(); leave that uncommon case to the existing scanner.
    return source, shared_gain([dest]) if np.isnan(loudest) else _gain(loudest)


def _mix(
    sources: list[Path], dest: Path, gains: list[float] | None, *, measure: bool
) -> tuple[Source, float]:
    _, sf = _audio_modules()

    # Stage beside the destination: a late read/write failure must never publish a partial mix.
    with TemporaryDirectory(dir=dest.parent) as folder:
        partial = Path(folder) / dest.name
        with ExitStack() as stack:
            tracks = [
                (stack.enter_context(sf.SoundFile(path)), gain)
                for path, gain in zip(sources, gains or [1.0] * len(sources), strict=True)
            ]
            channels = max(track.channels for track, _ in tracks)
            rate = tracks[-1][0].samplerate
            output = stack.enter_context(sf.SoundFile(partial, "w", rate, channels, subtype="FLOAT"))
            loudest = _mix_blocks(tracks, output, measure)
            frames = output.frames
        partial.replace(dest)
    return Source(sample_rate=rate, channels=channels, duration=frames / rate), loudest


def peak(wav: Path) -> float:
    np, sf = _audio_modules()

    with sf.SoundFile(wav) as track:
        # Each block is disposable: read into the same scratch space and take its magnitude in place.
        buffer = np.empty((min(track.frames, GAIN_FRAMES), track.channels), dtype="float32")

        def levels():
            while count := track.buffer_read_into(buffer, "float32"):
                block = buffer[:count]
                yield np.abs(block, out=block).max()

        # Preserve the old 2**18-frame reduction boundaries, including how a NaN affects its group.
        return max((float(np.max(group)) for group in batched(levels(), 8, strict=False)), default=0.0)


def shared_gain(wavs: list[Path]) -> float:
    """One gain for every stem, so none clips in a fixed-point format and the stems still sum to the mix."""
    return _gain(max((peak(w) for w in wavs), default=0.0))


def _gain(loudest: float) -> float:
    return min(1.0, CEILING / loudest) if loudest else 1.0


def _waveform_levels(track: sf.SoundFile, buckets: int, *, measure: bool) -> tuple[np.ndarray, float]:
    np, _ = _audio_modules()

    per_bucket = max(1, -(-track.frames // buckets))
    size = -(-track.frames // per_bucket)
    levels = np.empty((2, size), dtype="float64")
    peak, rms = levels
    pos = 0
    loudest = 0.0

    def reduce_rows(rows: np.ndarray) -> None:
        nonlocal pos
        end = pos + len(rows)
        # Keep the original float32 reductions before widening their results.
        np.abs(rows, out=rows)
        peak[pos:end] = rows.max(axis=1)
        np.square(rows, out=rows)
        rms[pos:end] = np.sqrt(rows.mean(axis=1))
        pos = end

    # The combined scan runs one file at a time: use up to 256 KiB of input,
    # 128 KiB for standalone previews, unless one bucket itself needs more.
    samples = PEAK_READ_SAMPLES * 2 if measure else PEAK_READ_SAMPLES
    count = max(1, samples // (track.channels * per_bucket))
    buffer = np.empty((min(track.frames, count * per_bucket), track.channels), dtype="float32")
    # Mono can use the input itself; stereo is the common model-output path.
    scratch = buffer[:, 0] if track.channels == 1 else np.empty(len(buffer), dtype="float32")
    while pos < size:
        frames = track.buffer_read_into(buffer, "float32")
        block = buffer[:frames]
        mono = scratch[:frames]
        if track.channels == 2:
            np.add(block[:, 0], block[:, 1], out=mono)
            mono *= 0.5
        elif track.channels > 2:
            block.mean(axis=1, out=mono)
        # Measure the original channels, not their (possibly cancelling) average.
        if measure and frames:
            loudest = np.maximum(loudest, np.abs(block, out=block).max())
        end = frames - frames % per_bucket
        if end:
            reduce_rows(mono[:end].reshape(-1, per_bucket))
        if end < frames:
            reduce_rows(mono[end:].reshape(1, -1))  # don't dilute the final partial bucket
        if frames < len(buffer):
            break
    return levels[:, :pos], float(loudest)


def _analyse(wav: Path, buckets: int, *, measure: bool) -> tuple[float, np.ndarray, float]:
    _, sf = _audio_modules()
    with sf.SoundFile(wav) as track:
        levels, loudest = _waveform_levels(track, buckets, measure=measure)
        duration = track.frames / track.samplerate
    # Preserve the original 2**18-frame NaN reduction boundaries.
    return duration, levels, peak(wav) if math.isnan(loudest) else loudest


def _preview(duration: float, levels: np.ndarray) -> dict:
    # Every float32 times 10,000 is exact in float64, so ties round to even just
    # as in round(float(value), 4). Rounding float32 directly loses that property.
    levels.round(4, out=levels)
    peak, rms = levels.tolist()
    return {"duration": duration, "peak": peak, "rms": rms}


def peaks(wav: Path, buckets: int = PEAK_BUCKETS) -> dict:
    """Per-bucket peak and RMS of the channel average, for drawing waveforms."""
    duration, levels, _ = _analyse(wav, buckets, measure=False)
    return _preview(duration, levels)


def write_peaks(wav: Path, dest: Path, *, preview: tuple[float, np.ndarray] | None = None) -> None:
    """Reuse the levels from the trim scan when available."""
    data = peaks(wav) if preview is None else _preview(*preview)
    # Waveforms are small local HTTP responses; separator spaces add no data.
    dest.write_text(json.dumps(data, separators=(",", ":")))


def waveform_gain(wavs: dict[str, Path]) -> tuple[float, dict[str, tuple[float, np.ndarray]]]:
    """Collect compact preview levels during the shared trim scan; serialize after each encode."""
    previews = {}
    maxima = []
    for key, wav in wavs.items():
        duration, levels, loudest = _analyse(wav, PEAK_BUCKETS, measure=True)
        previews[key] = duration, levels
        maxima.append(loudest)
    return _gain(max(maxima, default=0.0)), previews
