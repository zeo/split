"""Separation pipeline. Everything here runs inside the worker process."""

from __future__ import annotations

import errno
import gc
import importlib
import logging
import math
import os
import re
import shutil
import sys
import time
import traceback
import types
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
from operator import attrgetter
from pathlib import Path
from tempfile import TemporaryDirectory

from . import media, paths
from .catalog import MODELS, Model, Step, plan
from .job_control import WorkerPause, WorkerStopped

Emit = Callable[..., None]

_OUTPUT_LABEL = re.compile(r"_\(([^)]+)\)")
ORIGINAL = "original.flac"
SHORTER_CHUNKS = "Ran with shorter chunks to fit in GPU memory"
# a job writes float intermediates per model stem, so leave slack beyond the estimate
SPARE = 256 << 20
# the hungriest models still run on full chunks in this
GPU_FLOOR = 2 << 30
MODEL_MEMORY = 1 << 30
AVERAGE_FRAMES = 1 << 16
PIECE_ROWS = 3072
# whole steps of the matrix and vector kernels, so a piece rounds like the rows it was cut from
KERNEL_ROWS = 12
SPECTRAL_HOP = 1024
SPECTRAL_FRAMES = 512 * SPECTRAL_HOP
SPECTRAL_MIN_FRAMES = 30 * media.WORK_RATE  # avoid chunk setup on short clips
_STREAMING_ARCHES = {"scformer", "subroformer"}
_SELECTIVE_ARCHES = {*_STREAMING_ARCHES, "roformer"}
_WHOLE_SONG_ARCHES = {"mdx23c"}


class _Bar:
    """Stands in for tqdm inside audio-separator so chunk progress reaches the UI."""

    sink: Callable[[float], None] | None = None

    def __init__(self, iterable=None, total=None, *args, **kwargs):
        self.iterable = iterable
        if total is None and iterable is not None and hasattr(iterable, "__len__"):
            total = len(iterable)
        self.total = total
        self.n = 0

    def __iter__(self):
        for item in self.iterable:
            yield item
            self.update()

    def update(self, n=1):
        self.n += n
        if _Bar.sink and self.total:
            _Bar.sink(min(1.0, self.n / self.total))

    def close(self):
        pass

    def set_description(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@contextmanager
def _deferred_signal():
    """Load audio-separator without scipy.signal, which takes longer than all the rest of it.

    Only passes split never runs would call it, and those still get the real one.
    """
    name = "scipy.signal"
    if name in sys.modules:
        yield
        return

    def deferred(function: str):
        return lambda *args, **kwargs: attrgetter(function)(importlib.import_module(name))(*args, **kwargs)

    stand_in = types.ModuleType(name)
    stand_in.correlate = deferred("correlate")
    stand_in.hilbert = deferred("hilbert")
    stand_in.windows = types.SimpleNamespace(hamming=deferred("windows.hamming"))
    sys.modules[name] = stand_in
    try:
        yield
    finally:
        del sys.modules[name]


def _silence_progress_bars() -> None:
    with _deferred_signal():
        from audio_separator.separator import separator
        from audio_separator.separator.architectures import mdxc_separator

    for module in (separator, mdxc_separator):
        module.tqdm = _Bar


def _rotate_fast(rotary_embed, tensor):
    """Rotary embedding in the tensor's own dtype with cached angles.

    audio-separator's version upcasts every query and key to float32, rebuilds cos/sin, and
    concatenates on each call, which costs more than the attention it feeds on a 20 s chunk.
    """
    import torch

    seq_dim = rotary_embed.default_seq_dim
    key = (tensor.shape[seq_dim], tensor.dtype, tensor.device, seq_dim)
    cache = rotary_embed.__dict__.setdefault("_split_angles", {})
    if key not in cache:
        positions = rotary_embed.get_seq_pos(key[0], device=tensor.device, dtype=torch.float32)
        angles = torch.outer(positions, rotary_embed.freqs.detach().to(tensor.device, torch.float32))
        if seq_dim == -3:
            angles = angles[:, None, :]
        cache[key] = (angles.cos().to(tensor.dtype), angles.sin().to(tensor.dtype))
    cos, sin = cache[key]
    even, odd = tensor.unflatten(-1, (-1, 2)).unbind(-1)
    return torch.stack((even * cos - odd * sin, odd * cos + even * sin), dim=-1).flatten(-2)


def _rotate_on_cpu(rotary_embed, tensor):
    """Rotary embedding to the same bits as audio-separator's, in two products and one spare copy."""
    import torch
    from audio_separator.separator.uvr_lib_v5.roformer import rotary

    angles = rotary._float32_frequencies(rotary_embed, seq_len=tensor.shape[-2], device=tensor.device)
    sin = angles.sin()[..., ::2]
    # a single product with cos + i sin fuses its rounding wherever threads split a row, which changes
    # the last bit; with a zero real part both ways of rounding agree
    turn = torch.complex(torch.zeros_like(sin), sin)
    pairs = torch.view_as_complex(tensor.unflatten(-1, (-1, 2)))
    rotated = torch.mul(tensor, angles.cos(), out=torch.empty(tensor.shape))
    return rotated.add_(torch.view_as_real(pairs * turn).flatten(-2))


def _speed_up_roformers() -> None:
    import torch
    from audio_separator.separator.uvr_lib_v5.roformer import attend, rotary

    plain = rotary.rotate_queries_or_keys

    def rotate(rotary_embed, tensor):
        full_width = rotary_embed.freqs.shape[-1] * 2 == tensor.shape[-1]
        if full_width and not rotary_embed.learned_freq:
            if tensor.device.type == "cuda":
                return _rotate_fast(rotary_embed, tensor)
            if tensor.device.type == "cpu" and tensor.dtype == torch.float32:
                return _rotate_on_cpu(rotary_embed, tensor)
        return plain(rotary_embed, tensor)

    # the networks copy this as they are imported; the mel-band one brings numba along, so leave
    # that to the first model that needs it
    rotary.rotate_queries_or_keys = rotate

    # upstream only allows the flash kernel on an a100; every sm80+ card supports it in fp16
    setup = attend.Attend.__init__

    def init(self, *args, **kwargs):
        setup(self, *args, **kwargs)
        if self.flash and torch.cuda.is_available() and torch.cuda.get_device_capability()[0] >= 8:
            self.cuda_config = attend.FlashAttentionConfig(True, True, True)

    attend.Attend.__init__ = init


def _run_in_pieces(network) -> None:
    """Take a RoFormer's bands or frames through each block a few at a time.

    They don't depend on each other, and what a block works on then fits the CPU's cache.
    """
    import torch

    def in_pieces(forward):
        def run(x):
            length = x.shape[1]
            step = KERNEL_ROWS // math.gcd(KERNEL_ROWS, length)
            step *= max(1, round(PIECE_ROWS / (step * length)))
            whole = torch.empty_like(x)
            for piece, done in zip(x.split(step), whole.split(step), strict=True):
                done.copy_(forward(piece))
            return whole

        return run

    for block in network.modules():
        if type(block).__name__ == "Transformer" and "forward" not in vars(block):
            block.forward = in_pieces(block.forward)


def _stream_roformers() -> None:
    from audio_separator.separator.architectures.mdxc_separator import MDXCSeparator

    from . import roformer

    whole_song = MDXCSeparator.separate

    def separate(self, path, names=None):
        if self.is_roformer:
            return roformer.separate(self, Path(path), _Bar)
        return whole_song(self, path, names)

    MDXCSeparator.separate = separate


@contextmanager
def _adopted_weights():
    """Let a new network keep the tensors read from its checkpoint.

    torch fills a new network with random weights, and loading copies the checkpoint over them.
    audio-separator loads strictly, so a weight missing from the file still fails the load.
    """
    from torch import nn

    layers = (nn.Linear, nn.modules.conv._ConvNd)
    resets = [layer.reset_parameters for layer in layers]
    load = nn.Module.load_state_dict

    def adopt(network, weights, strict=True, assign=False):
        for name, own in network.state_dict().items():
            if name in weights:
                # the type and layout a copy into the network would have
                weights[name] = weights[name].to(own.dtype).contiguous()
        return load(network, weights, strict=strict, assign=True)

    nn.Module.load_state_dict = adopt
    for layer in layers:
        layer.reset_parameters = lambda self: None
    try:
        yield
    finally:
        nn.Module.load_state_dict = load
        for layer, reset in zip(layers, resets, strict=True):
            layer.reset_parameters = reset


def _stream_demucs() -> None:
    from audio_separator.separator.architectures.demucs_separator import DemucsSeparator

    from . import demucs

    def separate(self, path, names=None):
        if self.demucs_model_instance is None:
            with _adopted_weights():
                self.demucs_model_instance = demucs.load(self)
        return demucs.separate(self, Path(path), _Bar)

    DemucsSeparator.separate = separate


def _separator_class():
    from audio_separator.separator import Separator

    class CatalogSeparator(Separator):
        force_cpu = False

        def setup_torch_device(self, system_info):
            if not self.force_cpu:
                return super().setup_torch_device(system_info)
            import torch

            self.torch_device_cpu = self.torch_device = torch.device("cpu")
            self.onnx_execution_provider = ["CPUExecutionProvider"]

        # answer from split's pinned catalog so loading never consults the network
        def list_supported_model_files(self):
            grouped = {"MDXC": {}, "Demucs": {}}
            for model in MODELS.values():
                if model.arch not in ("roformer", "mdx23c", "demucs"):
                    continue
                group = "Demucs" if model.arch == "demucs" else "MDXC"
                grouped[group][model.id] = {
                    "filename": model.load_name,
                    "scores": {},
                    "stems": [],
                    "target_stem": None,
                    "download_files": [f.name for f in model.files],
                }
            return grouped

        # the app checked every file against the catalog before the run, so skip upstream's
        # rehash, which deletes a file it disagrees with and downloads it again
        def download_file_from_first_available(self, urls, output_path):
            if not os.path.isfile(output_path):
                raise FileNotFoundError(output_path)

    return CatalogSeparator


def _has_kernels(major: int, minor: int, arch_list: list[str]) -> bool:
    # cubins run on any card with the same major version and an equal or newer minor
    built = [(int(a[3:-1]), int(a[-1])) for a in arch_list if a.startswith("sm_")]
    return any(m == major and n <= minor for m, n in built)


def describe_device() -> dict:
    """Pick the inference device. Must run before anything initializes CUDA."""
    if os.environ.get("SPLIT_DEVICE") == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
    import torch

    cpu = {"kind": "cpu", "name": "CPU", "memory": 0, "note": ""}
    if torch.cuda.is_available():
        props = torch.cuda.get_device_properties(0)
        if not _has_kernels(props.major, props.minor, torch.cuda.get_arch_list()):
            # this torch build carries no kernels for the card; run on the cpu instead of crashing
            return {**cpu, "note": f"{props.name} is too old for this build, using the CPU"}
        return {"kind": "cuda", "name": props.name, "memory": props.total_memory, "note": ""}
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return {"kind": "mps", "name": "Apple GPU", "memory": 0, "note": ""}
    return cpu


def _out_of_memory(exc: BaseException) -> bool:
    text = str(exc)
    return "OutOfMemory" in type(exc).__name__ or "out of memory" in text.lower() or "ALLOC_FAILED" in text


def _shrink(instance) -> bool:
    """Halve the chunk an mdxc model runs on. False when it is already as small as it goes."""
    config = getattr(instance, "model_data_cfgdict", None)
    if config is None:
        return False
    current = instance.segment_size if instance.override_model_segment_size else config.inference.dim_t
    smaller = max(64, int(current) // 2)
    if smaller >= current:
        return False
    instance.override_model_segment_size = True
    instance.segment_size = smaller
    return True


def _free_gpu() -> None:
    import torch

    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def _limit_gpu(floor: int | None) -> None:
    """Keep torch inside the GPU memory Windows offers it now, but never below the floor.

    Windows would otherwise page the excess into system memory, which stalls the whole PC
    instead of raising the out of memory error that makes the chunks shorter.
    """
    import torch

    if not torch.cuda.is_available():
        return
    fraction = 1.0
    if floor is not None:
        torch.cuda.empty_cache()
        free, total = torch.cuda.mem_get_info()
        fraction = min(1.0, max(floor, free + torch.cuda.memory_reserved()) / total)
    torch.cuda.set_per_process_memory_fraction(fraction)


def _needed_stems(step: Step, later: tuple[Step, ...], wanted: list[str]) -> set[str]:
    needed = {stem for stem, final in step.outputs.items() if final in wanted}
    needed.update(s.input for s in later)
    return needed


def _selected_stems(model: Model, step: Step, needed: set[str]) -> set[str] | None:
    if model.arch not in _SELECTIVE_ARCHES or step.keep:
        return None
    outputs = set(model.stems.values())
    selected = outputs & needed
    return selected if selected and selected != outputs else None


def work_bytes(
    recipe: tuple[Step, ...],
    wanted: list[str],
    duration: float,
    rate: int,
    channels: int,
    *,
    work_rate: int = media.WORK_RATE,
) -> int:
    """Disk a job needs at its peak: float wavs for every model stem plus the encoded outputs."""
    float_second = work_rate * 2 * 4
    model_stems = 0
    for index, step in enumerate(recipe):
        needed = _needed_stems(step, recipe[index + 1 :], wanted)
        for model_id in step.models:
            model = MODELS[model_id]
            selected = _selected_stems(model, step, needed)
            model_stems += len(model.stems) if selected is None else len(selected)
    averaged = sum(len(step.outputs) for step in recipe if len(step.models) > 1)
    floats = float_second * (1 + model_stems + averaged + len(wanted))
    encoded = rate * channels * 4 * (len(wanted) + 1)
    return int(duration * (floats + encoded)) + SPARE


def work_memory(recipe: tuple[Step, ...], duration: float, work_rate: int = media.WORK_RATE) -> int:
    """System memory a job takes on top of the idle engine; whole-song models hold every stem twice."""
    stems = max(
        (len(MODELS[m].stems) + 1 for s in recipe for m in s.models if MODELS[m].arch in _WHOLE_SONG_ARCHES),
        default=0,
    )
    return MODEL_MEMORY + int(duration * work_rate * 2 * 4 * stems * 2)


def keep_residue(
    step: Step, merged: dict[str, Path], out: Path, needed: set[str] | None = None
) -> dict[str, Path]:
    import numpy as np
    import soundfile as sf

    target, residue = list(step.outputs)[:2]
    out.mkdir(parents=True, exist_ok=True)
    kept = {key: out / f"{key}.wav" for key in (target, residue) if needed is None or key in needed}
    with TemporaryDirectory(dir=out) as folder:
        staged = {key: Path(folder) / path.name for key, path in kept.items()}
        with ExitStack() as stack:
            source = stack.enter_context(sf.SoundFile(merged[target]))
            residual = stack.enter_context(sf.SoundFile(merged[residue]))

            def writer(stem: str, channels: int):
                # Always read and combine both inputs for the same shape checks and shorter tail.
                # Only stems needed for export or a later step need another full-size float WAV.
                if stem not in kept:
                    return lambda block: None
                stream = sf.SoundFile(staged[stem], "w", source.samplerate, channels, subtype="FLOAT")
                return stack.enter_context(stream).write

            write_signal = writer(target, max(source.channels, residual.channels))
            write_remainder = writer(residue, residual.channels)
            clean_buffer = np.empty((min(AVERAGE_FRAMES, source.frames), source.channels), dtype="float32")
            noise_buffer = np.empty(
                (min(AVERAGE_FRAMES, residual.frames), residual.channels), dtype="float32"
            )
            # Equal-width Mild stems return identical halves of the noise. Keep a distinct
            # sum buffer: adding in place can select the other NaN payload for two NaNs.
            signal_buffer = None
            if step.keep == 0.5 and source.channels == residual.channels:
                size = min(len(clean_buffer), len(noise_buffer))
                signal_buffer = np.empty((size, source.channels), dtype="float32")
            while True:
                clean = source.read(AVERAGE_FRAMES, out=clean_buffer)
                noise = residual.read(AVERAGE_FRAMES, out=noise_buffer)
                # Unlike averaging, mild denoise stops at the shorter input; don't pad the tail.
                frames = min(len(clean), len(noise))
                clean, noise = clean[:frames], noise[:frames]
                if signal_buffer is not None:
                    noise *= 0.5
                    write_signal(np.add(clean, noise, out=signal_buffer[:frames]))
                    write_remainder(noise)
                else:
                    returned = step.keep * noise
                    write_signal(clean + returned)
                    write_remainder(returned if step.keep == 0.5 else (1 - step.keep) * noise)
                if frames < AVERAGE_FRAMES:
                    break
        for key, path in kept.items():
            staged[key].replace(path)
    return {**merged, **kept}


def _average_equal_finite(waves, accumulator, np):
    frames = max(map(len, waves))
    mixed = accumulator[:frames]
    mixed.fill(0)
    # The upstream averages weight each input by 1.0, add in float64, and
    # store the sum in float32 after each member. Cast the final quotient
    # back to float32 here, as writing the float WAV would do anyway.
    for wave in waves:
        target = mixed[: len(wave)]
        np.add(target, wave, out=target, dtype="float64")
    np.divide(mixed, len(waves), out=mixed, dtype="float64")
    return mixed


def _average_stem(sources: list[Path], dest: Path, ensembler, *, equal_weights: bool = False) -> None:
    """Average corresponding samples in bounded blocks, padding shorter members with silence."""
    import numpy as np
    import soundfile as sf

    # A failed block must not leave a truncated stem. Close every handle before renaming.
    with TemporaryDirectory(dir=dest.parent) as folder:
        partial = Path(folder) / dest.name
        with ExitStack() as stack:
            tracks = [stack.enter_context(sf.SoundFile(path)) for path in sources]
            rate, channels = tracks[-1].samplerate, tracks[0].channels
            output = stack.enter_context(sf.SoundFile(partial, "w", rate, channels, subtype="FLOAT"))
            # Each synchronous blend and write consumes the block before the next read.
            readers = [
                (track, np.empty((min(track.frames, AVERAGE_FRAMES), track.channels), dtype="float32"))
                for track in tracks
            ]
            accumulator = None
            if equal_weights and all(track.channels == channels for track in tracks):
                accumulator = np.empty((max(len(buffer) for _, buffer in readers), channels), dtype="float32")
            while True:
                # Keep every member in the average, even after EOF: shorter inputs contribute silence.
                waves = [track.read(AVERAGE_FRAMES, out=buffer) for track, buffer in readers]
                if accumulator is not None and all(np.isfinite(wave).all() for wave in waves):
                    combined = _average_equal_finite(waves, accumulator, np)
                else:
                    # Preserve the library's NaN payloads, shape checks and weighted fallback.
                    combined = ensembler.ensemble([wave.T for wave in waves]).T
                if not combined.size:
                    break
                output.write(combined)
                del combined  # Do not keep the previous output during the next blend.
        partial.replace(dest)


def _spectral_block(tracks, left: int, right: int, ensembler):
    import numpy as np

    waves = []
    for track in tracks:
        if left:
            track.seek(min(left, track.frames))
        waves.append(np.ascontiguousarray(track.read(right - left, dtype="float32", always_2d=True).T))
    # Both UVR modes select each channel independently; only hold one channel's spectra at a time.
    channels = [ensembler.ensemble([wave[i : i + 1] for wave in waves]).T for i in range(2)]
    del waves
    # Interleave once so soundfile can write a contiguous slice directly.
    return np.concatenate(channels, axis=1)


def _spectral_stereo(sources: list[Path], dest: Path, ensembler) -> bool:
    """Bound the spectrograms for long stereo Clear Cut and Deep Extraction blends."""
    import soundfile as sf

    with ExitStack() as staging:
        with ExitStack() as stack:
            tracks = []
            for source in sources:
                track = stack.enter_context(sf.SoundFile(source))
                if track.channels != 2 or not track.seekable():
                    return False
                tracks.append(track)
            length = max(track.frames for track in tracks)
            if length < SPECTRAL_MIN_FRAMES:
                return False
            folder = staging.enter_context(TemporaryDirectory(dir=dest.parent))
            partial = Path(folder) / dest.name
            output = stack.enter_context(
                sf.SoundFile(partial, "w", tracks[-1].samplerate, 2, subtype="FLOAT")
            )

            # UVR uses centered 2048-sample windows at a 1024-sample hop. Stay on that grid
            # and include one extra hop at each edge for analysis and overlap-add.
            for start in range(0, length, SPECTRAL_FRAMES):
                left = max(0, start - SPECTRAL_HOP)
                right = min(length, start + SPECTRAL_FRAMES + SPECTRAL_HOP)
                # Preserve the inverse transform's own handling of the partial final hop.
                offset = start - left
                stop = None if right == length else offset + SPECTRAL_FRAMES
                output.write(_spectral_block(tracks, left, right, ensembler)[offset:stop])
                if right == length:
                    break
        partial.replace(dest)
    return True


def _channel_first(track):
    """Read the whole-track ensembler's input without a second full interleaved copy."""
    import numpy as np

    if track.channels == 1 or track.frames <= AVERAGE_FRAMES:
        return np.ascontiguousarray(track.read(dtype="float32", always_2d=True).T)
    wave = np.empty((track.channels, track.frames), dtype="float32")
    scratch = np.empty((AVERAGE_FRAMES, track.channels), dtype="float32")
    for start in range(0, track.frames, AVERAGE_FRAMES):
        block = scratch[: track.frames - start]
        count = track.buffer_read_into(block, "float32")
        wave[:, start : start + count] = block[:count].T
        if count < len(block):
            # A short read must not expose the unfilled tail or retain the oversized allocation.
            return wave[:, : start + count].copy()
    return wave


def _whole_stem(sources: Iterable[Path], dest: Path, ensembler) -> None:
    """Keep full arrays within one stem, not across the next blend."""
    import soundfile as sf

    waves = []
    for source in sources:
        with sf.SoundFile(source) as track:
            rate = track.samplerate
            waves.append(_channel_first(track))
    combined = ensembler.ensemble(waves)
    del waves  # soundfile may need another interleaved copy while writing
    sf.write(dest, combined.T, rate, subtype="FLOAT")


class Runner:
    def __init__(self) -> None:
        self.device = describe_device()
        _silence_progress_bars()
        _speed_up_roformers()
        _stream_roformers()
        _stream_demucs()
        self.separator = None
        self.notes: list[str] = []

    def _load(self, model: Model, output_dir: Path):
        if self.separator is None:
            separator_class = _separator_class()
            separator_class.force_cpu = self.device["kind"] == "cpu"
            self.separator = separator_class(
                log_level=logging.ERROR,
                model_file_dir=str(paths.models_dir()),
                output_dir=str(output_dir),
                output_format="WAV",
                normalization_threshold=1.0,
                use_soundfile=True,
                sample_rate=media.WORK_RATE,
                use_autocast=self.device["kind"] == "cuda",
                mdxc_params={
                    "segment_size": 256,
                    "override_model_segment_size": False,
                    "batch_size": None,
                    "overlap": None,
                    "pitch_shift": 0,
                },
                demucs_params={
                    "segment_size": "Default",
                    "shifts": 1,
                    "overlap": 0.25,
                    "segments_enabled": True,
                },
            )
        separator = self.separator
        if separator.model_filename != model.load_name:
            # free the last network first, or both take memory while the next one loads
            separator.model_instance = None
            _free_gpu()
        with _adopted_weights():
            separator.load_model(model.load_name)
        separator.output_dir = str(output_dir)
        instance = separator.model_instance
        instance.output_dir = str(output_dir)
        # audio-separator peak-normalizes the mix and every stem on its own, which breaks
        # the stems-sum-to-mix property; float intermediates have the headroom to skip it
        instance.normalization_threshold = math.inf
        if model.overlap:
            instance.overlap = model.overlap
        instance.residual = model.residual
        if self.device["kind"] == "cpu" and model.arch == "roformer":
            _run_in_pieces(instance.model_run)
        return separator

    def _run_model(
        self,
        model: Model,
        source: Path,
        out: Path,
        report: Callable[[float], None],
        *,
        stems: set[str] | None = None,
    ) -> dict[str, Path]:
        out.mkdir(parents=True, exist_ok=True)
        if model.arch in _STREAMING_ARCHES:
            import torch

            from . import compact

            # these can't run on shorter chunks, so a limit would only make them fail
            _limit_gpu(None)
            device = torch.device(self.device["kind"])
            checkpoint, config = (paths.models_dir() / f.name for f in model.files)
            if model.arch == "subroformer":
                from . import subroformer

                network = subroformer.load_model(checkpoint, config, device)
                return compact.separate(
                    network,
                    source,
                    out,
                    device,
                    report,
                    width=subroformer.WIDTH,
                    overlap=subroformer.OVERLAP,
                    rate=subroformer.WORK_RATE,
                    stems=stems,
                )
            network = compact.load_model(checkpoint, config, device)
            return compact.separate(network, source, out, device, report, stems=stems)
        _limit_gpu(GPU_FLOOR)
        separator = self._load(model, out)
        separator.model_instance.unwanted = {
            label for label, stem in model.stems.items() if stems is not None and stem not in stems
        }
        _Bar.sink = report
        try:
            for attempt in range(3):
                try:
                    produced = separator.separate(str(source))
                    break
                except Exception as exc:
                    if attempt == 2 or not _out_of_memory(exc) or not _shrink(separator.model_instance):
                        raise
                # the failed attempt's tensors are only released once the except block has ended
                _free_gpu()
        finally:
            _Bar.sink = None
        # a shrunk chunk sticks to the reused instance, so later jobs run short as well
        shrunk = getattr(separator.model_instance, "override_model_segment_size", False)
        if shrunk and SHORTER_CHUNKS not in self.notes:
            self.notes.append(SHORTER_CHUNKS)
        stems: dict[str, Path] = {}
        for name in produced:
            path = Path(name) if Path(name).is_absolute() else out / Path(name).name
            # audio-separator appends _(stem)_model to the input name, which may carry its own label
            labels = _OUTPUT_LABEL.findall(path.name)
            raw = labels[-1].lower() if labels else ""
            if raw not in model.stems:
                raise RuntimeError(f"{model.label} produced an unexpected stem '{raw}'")
            stems[model.stems[raw]] = path
        return stems

    def separate(self, request: dict, emit: Emit, *, checkpoint: Callable[[], None] = lambda: None) -> dict:
        job_dir = Path(request["job_dir"])
        work = job_dir / "work"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        wanted = request["stems"]
        recipe = plan(
            request["task"],
            request["tier"],
            request.get("isolate", False),
            request.get("lead_back", False),
            request.get("mode", "balanced"),
            wanted,
        )
        fmt = request["format"]
        self.notes = []

        runs = sum(len(step.models) for step in recipe)
        units = 1 + runs + 0.5 + 0.25 * len(wanted)
        done = 0.0

        def progress(phase: str, detail: str, local: float = 0.0, phase_fraction: float | None = None):
            emit(
                phase=phase,
                detail=detail,
                fraction=min(0.999, (done + local) / units),
                phase_fraction=phase_fraction,
            )

        progress("decode", "Reading audio")
        checkpoint()
        mix = work / "mix.wav"
        rates = {MODELS[m].work_rate for s in recipe for m in s.models}
        if len(rates) != 1:
            raise ValueError("A separation recipe must use a single model sample rate")
        (work_rate,) = rates
        source = media.decode(Path(request["source"]), mix, work_rate=work_rate)
        paths.require_space(
            job_dir,
            work_bytes(
                recipe, wanted, source.duration, source.sample_rate, source.channels, work_rate=work_rate
            ),
            "Separating this song",
        )
        paths.require_memory(work_memory(recipe, source.duration, work_rate), "Separating this song")
        done += 1
        emit(duration=source.duration, device=self.device["kind"])
        checkpoint()

        available: dict[str, Path] = {"mix": mix}
        finals: dict[str, list[Path]] = {}
        run_index = 0
        for step_index, step in enumerate(recipe):
            step_dir = work / f"step{step_index}"
            results = []
            # Keep downstream inputs even when the user isn't exporting them.
            needed = _needed_stems(step, recipe[step_index + 1 :], wanted)
            for model_id in step.models:
                model = MODELS[model_id]
                run_index += 1
                self._check_weights(model)
                position = f" ({run_index}/{runs})" if runs > 1 else ""
                label = f"Separating with {model.label}{position}"
                progress("separate", label, 0.0, 0.0)
                # Weight downloads may hold a shared file lock; pause only once they return.
                checkpoint()

                def chunk(fraction: float, detail: str = label) -> None:
                    progress("separate", detail, fraction, fraction)
                    checkpoint()

                out = step_dir / model.id
                selected = _selected_stems(model, step, needed)
                run_options = {"stems": selected} if selected is not None else {}
                results.append(
                    self._run_model(
                        model,
                        available[step.input],
                        out,
                        chunk,
                        **run_options,
                    )
                )
                done += 1
                checkpoint()
            if len(results) > 1 and not step.keep:
                results = [{key: path for key, path in result.items() if key in needed} for result in results]
            merged = self._combine(step, results, work / f"blend{step_index}")
            if len(results) > 1:
                # The blend now owns every stem used downstream. Retire only our scratch directory,
                # never a path returned by the separator. Single-model steps still use their files.
                shutil.rmtree(step_dir, ignore_errors=True)
            if step.keep:
                merged = keep_residue(step, merged, step_dir / "kept", needed)
            checkpoint()
            available.update(merged)
            for stem, final in step.outputs.items():
                if final in wanted:
                    finals.setdefault(final, []).append(merged[stem])

        progress("encode", "Finishing stems")
        checkpoint()
        peaks_dir = job_dir / "peaks"
        peaks_dir.mkdir(exist_ok=True)
        sources: dict[str, Path] = {}
        for stem in wanted:
            parts = finals[stem]
            sources[stem] = parts[0]
            if len(parts) > 1:
                sources[stem] = work / f"{stem}.wav"
                media.mix(parts, sources[stem])
                checkpoint()
        keep_original = request.get("original", True)
        outputs = {stem: f"{stem}.{fmt}" for stem in sources}
        writes = {stem: (wav, outputs[stem], fmt) for stem, wav in sources.items()}
        original = None
        if keep_original:
            # the mix at the same trim, so switching to it in the player is level-matched and sample-aligned
            original = ORIGINAL
            writes["original"] = (mix, original, "flac")
        # The original shares the trim. Measure all channels during the waveform
        # scan instead of reading each input twice. Serialize previews after encoding.
        gain, previews = media.waveform_gain({key: wav for key, (wav, _, _) in writes.items()})
        # chaining an mp3 stem into another job reads this copy, so it is not encoded lossy twice
        lossless = job_dir / "lossless" if fmt == "mp3" else None
        if lossless:
            lossless.mkdir(exist_ok=True)

        parallel = len(writes) > 1

        def write(key: str, wav: Path, name: str, codec: str) -> str:
            companion = lossless / f"{key}.flac" if lossless and key in outputs else None
            media.encode(wav, job_dir / name, codec, source, gain, also_flac=companion, parallel=parallel)
            media.write_peaks(wav, peaks_dir / f"{key}.json", preview=previews[key])
            return key

        # Pause before or after the group, not while its encoders are still running.
        checkpoint()
        # Encoders run independently; one small filter pool per graph is enough for concurrent exports.
        with ThreadPoolExecutor() as pool:
            for finished in as_completed([pool.submit(write, key, *args) for key, args in writes.items()]):
                stem = finished.result()
                if stem in outputs:
                    done += 0.25
                    progress("encode", f"Wrote {stem}")
        checkpoint()
        shutil.rmtree(work, ignore_errors=True)
        return {
            "outputs": outputs,
            "original": original,
            "duration": source.duration,
            "trim_db": round(20 * math.log10(gain), 2),
            "notes": list(self.notes),
        }

    def _combine(self, step: Step, results: list[dict[str, Path]], out: Path) -> dict[str, Path]:
        if len(results) == 1:
            return results[0]
        from audio_separator.separator.ensembler import Ensembler

        out.mkdir(parents=True, exist_ok=True)
        ensembler = Ensembler(logging.getLogger("split.ensemble"), algorithm=step.algorithm)
        merged = {}
        for stem in results[0]:
            if step.algorithm == "avg_wave":
                path = out / f"{stem}.wav"
                _average_stem([result[stem] for result in results], path, ensembler, equal_weights=True)
                merged[stem] = path
                continue
            if step.algorithm in ("uvr_min_spec", "uvr_max_spec"):
                path = out / f"{stem}.wav"
                if _spectral_stereo([result[stem] for result in results], path, ensembler):
                    merged[stem] = path
                    continue
            path = out / f"{stem}.wav"
            _whole_stem((result[stem] for result in results), path, ensembler)
            merged[stem] = path
        return merged

    def _check_weights(self, model: Model) -> None:
        # the app downloads and verifies weights before it sends a job
        missing = [f.name for f in model.files if not (paths.models_dir() / f.name).is_file()]
        if missing:
            raise MissingWeights(f"{model.label} is not downloaded, try again")


class MissingWeights(RuntimeError):
    pass


def classify_error(exc: BaseException) -> tuple[str, str]:
    name = type(exc).__name__
    if _out_of_memory(exc):
        return "oom", "The GPU ran out of memory. Close other GPU-heavy apps or pick a lighter quality tier."
    if isinstance(exc, paths.NoMemory):
        return "memory", f"{exc}. Close some apps or use a shorter song, then try again."
    if isinstance(exc, MemoryError) or "not enough memory" in str(exc):
        return "memory", "This PC ran out of memory. Close some apps, then try again."
    if isinstance(exc, paths.NoSpace):
        return "disk", f"{exc}. Free some space or remove old jobs, then try again."
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return "disk", "The disk filled up while writing. Free some space, then try again."
    if isinstance(exc, SystemExit):
        # audio-separator exits the process when a checkpoint fails to load
        return "model", "A model failed to load. Remove it under Models, download it again, then retry."
    if isinstance(exc, media.MediaError):
        return "input", str(exc)
    if isinstance(exc, MissingWeights):
        return "model", str(exc)
    if isinstance(exc, FileNotFoundError) and "ffmpeg" in str(exc):
        return "setup", str(exc)
    return "internal", f"{name}: {exc}"


def _emitter(outbox, key: str) -> Emit:
    last, phase = 0.0, None

    def emit(**event) -> None:
        nonlocal last, phase
        now = time.monotonic()
        # phase changes and boundaries always go through; chunk ticks are capped at ten a second
        current = event.get("phase")
        boundary = current is None or current != phase or event.get("phase_fraction") in (0.0, 1.0)
        if boundary or now - last > 0.1:
            last, phase = now, current
            outbox.put({"type": "progress", "key": key, **event})

    return emit


def _drain_device(kind: str) -> None:
    # Accelerator calls may return before their last kernel finishes. Only
    # synchronize when a pause is actually requested, never on normal runs.
    if kind in ("cuda", "mps"):
        import torch

        if kind == "cuda":
            torch.cuda.synchronize()
        else:
            torch.mps.synchronize()


def worker_main(inbox, outbox) -> None:
    """Serve separation requests one at a time until told to stop."""
    paths.expose_ffmpeg()
    logging.basicConfig(level=logging.WARNING)
    try:
        runner = Runner()
    except BaseException as exc:
        kind, message = classify_error(exc)
        outbox.put({"type": "fatal", "kind": kind, "message": message})
        return
    outbox.put({"type": "ready", "device": runner.device})
    while (request := inbox.get()) is not None:
        if request.get("kind") == "pause":
            # The request can arrive just after the previous song finished.
            continue
        key = request["key"]
        emit = _emitter(outbox, key)
        try:
            control = WorkerPause(key, inbox, outbox, lambda: _drain_device(runner.device["kind"]))
            result = runner.separate(request, emit, checkpoint=control.checkpoint)
            outbox.put({"type": "done", "key": key, **result})
        except WorkerStopped:
            break
        except BaseException as exc:
            kind, message = classify_error(exc)
            outbox.put(
                {
                    "type": "error",
                    "key": key,
                    "kind": kind,
                    "message": message,
                    "trace": "".join(traceback.format_exception(exc))[-4000:],
                }
            )
            if isinstance(exc, KeyboardInterrupt):
                break
    sys.exit(0)
