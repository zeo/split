"""Streaming overlap-add inference for the pinned four-stem backends."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

import soundfile as sf
import torch
import torch.nn.functional as F
import yaml

from . import media, weights

# The upstream checkpoint/config pair is matched to stereo 44.1 kHz.
STEMS = ("vocals", "bass", "drums", "other")
WIDTH = 352800


class SafeConfig(yaml.SafeLoader):
    """Allow the tuple syntax used by the pinned config, not Python objects."""


SafeConfig.add_constructor("tag:yaml.org,2002:python/tuple", yaml.SafeLoader.construct_sequence)


def load_model(checkpoint: Path, config: Path, device: torch.device) -> torch.nn.Module:
    from ._scformer import SCNetRoformer

    with config.open(encoding="utf-8") as handle:
        cfg = yaml.load(handle, Loader=SafeConfig)
    if (
        cfg["audio"]["sample_rate"] != media.WORK_RATE
        or cfg["audio"]["num_channels"] != 2
        or cfg["inference"]["chunk_size"] != WIDTH
        or cfg["inference"]["num_overlap"] != 2
        or tuple(cfg["training"]["instruments"]) != STEMS
        or cfg["training"].get("target_instrument") is not None
    ):
        raise RuntimeError("Unexpected SC-Former configuration")
    return load_checkpoint(SCNetRoformer(**cfg["model"]), checkpoint, device)


def load_checkpoint(model: torch.nn.Module, checkpoint: Path, device: torch.device) -> torch.nn.Module:
    # These pinned archives use torch's ZIP format. Use a file-backed view
    # rather than making an anonymous copy before copying into model tensors.
    # Don't keep the mapped storage around after loading or upload it to CUDA.
    with weights.keep_checkpoint(checkpoint) as mapped:
        state = torch.load(checkpoint, weights_only=True, map_location="cpu", mmap=mapped)
        try:
            model.load_state_dict(state, strict=True)
        finally:
            del state
    return model.eval().to(device)


def _read(track: sf.SoundFile, start: int, n: int) -> torch.Tensor:
    track.seek(start)
    data = track.read(n, dtype="float32", always_2d=True)
    if len(data) != n:
        raise media.MediaError("Unexpected end of decoded audio")
    return torch.from_numpy(data.T)


def _read_reflected(track: sf.SoundFile, left: int, right: int) -> torch.Tensor:
    # Only the first and final overlap touch the reflected borders of the track.
    parts = []
    end = track.frames
    if left < 0:
        parts.append(_read(track, 1, -left).flip(-1))
    start, stop = max(left, 0), min(right, end)
    if start < stop:
        parts.append(_read(track, start, stop - start))
    if right > end:
        n = right - end
        parts.append(_read(track, end - 1 - n, n).flip(-1)[..., max(0, left - end) :])
    return parts[0] if len(parts) == 1 else torch.cat(parts, dim=-1)


@torch.inference_mode()
def separate(
    model: torch.nn.Module,
    source: Path,
    out: Path,
    device: torch.device,
    progress: Callable[[float], None],
    *,
    width: int = WIDTH,
    overlap: int = 2,
    rate: int = media.WORK_RATE,
    stems: set[str] | None = None,
) -> dict[str, Path]:
    """Use model-specific overlap and linear crossfades, one chunk at a time."""
    selected = tuple((index, stem) for index, stem in enumerate(STEMS) if stems is None or stem in stems)
    paths = {stem: out / f"{stem}.wav" for _, stem in selected}
    hop = width // overlap
    fade = width // 10
    size = len(STEMS)
    window = torch.ones(width)
    window[:fade] = torch.linspace(0, 1, fade)
    window[-fade:] = torch.linspace(1, 0, fade)

    with ExitStack() as stack:
        track = stack.enter_context(sf.SoundFile(source))
        if track.channels != 2 or track.samplerate != rate or not track.frames:
            raise media.MediaError(f"Separation requires decoded stereo {rate} Hz audio")
        length = track.frames
        margin = width - hop
        border = margin if length > 2 * margin else 0
        padded_len = length + 2 * border
        writers = [
            stack.enter_context(sf.SoundFile(path, "w", track.samplerate, 2, subtype="FLOAT"))
            for path in paths.values()
        ]
        sums = torch.zeros(size, 2, width)
        counter = torch.zeros(width)
        # Later windows wholly in the trailing reflection cannot touch output.
        for offset in range(0, length + border, hop):
            n = min(width, padded_len - offset)
            audio = _read_reflected(track, offset - border, offset - border + n)
            if n != width:
                audio = F.pad(audio, (0, width - n), mode="reflect" if n > width // 2 else "constant")
            prediction = model(audio.unsqueeze(0).to(device)).to("cpu", torch.float32)
            if prediction.shape != (1, size, 2, width):
                raise RuntimeError(f"Unexpected separator output shape: {tuple(prediction.shape)}")
            weight = window
            if offset == 0 or offset + hop >= padded_len:
                weight = window.clone()
                if offset == 0:
                    weight[:fade] = 1
                if offset + hop >= padded_len:
                    weight[-fade:] = 1
            sums[..., :n] += prediction[0, ..., :n] * weight[:n]
            counter[:n] += weight[:n]
            left = max(0, border - offset)
            right = min(hop, border + length - offset)
            if left < right:
                block = sums[..., left:right] / counter[left:right]
                if not torch.isfinite(block).all():
                    raise RuntimeError("The separator produced non-finite audio")
                # Keep the same joint finite check even for stems the user does not export.
                samples = block if stems is None else (block[index] for index, _ in selected)
                for writer, stem in zip(writers, samples, strict=True):
                    writer.write(stem.T.contiguous().numpy())
                progress((offset + right - border) / length)

            # Shift unfinished overlap into the next window. At 2x overlap the
            # views don't overlap; larger overlaps need a temporary copy.
            retained = sums[..., hop:]
            counts = counter[hop:]
            if width > 2 * hop:
                retained = retained.clone()
                counts = counts.clone()
            sums[..., :-hop].copy_(retained)
            sums[..., -hop:].zero_()
            counter[:-hop].copy_(counts)
            counter[-hop:].zero_()
    return paths
