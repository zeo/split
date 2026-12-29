"""HT Demucs inference that holds one chunk of the song where audio-separator holds all of it."""

from __future__ import annotations

import random
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
import torch.nn.functional as F
from audio_separator.separator.exceptions import InvalidAudioDataError

BLOCK = 1 << 16


def load(instance) -> torch.nn.Module:
    from audio_separator.separator.uvr_lib_v5.demucs.pretrained import get_model

    path = Path(instance.model_path)
    (network,) = get_model(path.stem, path.parent).models
    return network.to(instance.torch_device).eval()


def _level(track: sf.SoundFile) -> tuple[torch.Tensor, torch.Tensor]:
    """Mean and deviation of the song in mono, which the network is fed relative to."""
    mono = torch.empty(track.frames)
    for start in range(0, track.frames, BLOCK):
        block = track.read(BLOCK, dtype="float32", always_2d=True)
        if not np.isfinite(block).all():
            raise InvalidAudioDataError(f"Audio file {track.name} contains non-finite samples")
        mono[start : start + len(block)] = torch.from_numpy(block).mean(1)
    mean, deviation = mono.mean(), mono.std()
    return mean, deviation if deviation.isfinite() else torch.zeros_like(deviation)


def _read(
    track: sf.SoundFile, start: int, width: int, mean: torch.Tensor, scale: torch.Tensor
) -> torch.Tensor:
    left, right = max(start, 0), min(start + width, track.frames)
    track.seek(left)
    samples = torch.from_numpy(track.read(right - left, dtype="float32", always_2d=True).T.copy())
    return F.pad(samples.sub_(mean).div_(scale), (left - start, start + width - right))


@torch.no_grad()
def separate(instance, source: Path, bar: Callable[[list[int]], Iterable[int]]) -> list[str]:
    """Write the samples DemucsSeparator.separate writes, each block once no later chunk can change it."""
    network = instance.demucs_model_instance
    names = network.sources
    instance.audio_file_base = source.stem
    outputs = [instance.get_stem_output_path(name, None) for name in names]

    with ExitStack() as stack:
        track = stack.enter_context(sf.SoundFile(source))
        writers = [
            stack.enter_context(
                sf.SoundFile(
                    Path(instance.output_dir) / name, "w", track.samplerate, track.channels, subtype="FLOAT"
                )
            )
            for name in outputs
        ]
        mean, deviation = _level(track)
        scale = deviation.clamp_min(torch.finfo(torch.float32).eps)

        # audio-separator moves the chunks by a random part of half a second
        most = network.samplerate // 2
        lead = most - random.randint(0, most)
        total = lead + track.frames
        width = int(network.samplerate * network.segment)
        hop = int((1 - instance.overlap) * width)
        window = torch.cat([torch.arange(1, width // 2 + 1), torch.arange(width - width // 2, 0, -1)])
        window = window / window.max()
        sums = torch.zeros(len(names), track.channels, width)
        weights = torch.zeros(width)
        for start in bar(range(0, total, hop)):
            covered = min(width, total - start)
            before = (width - covered) // 2
            mix = _read(track, start - lead - before, width, mean, scale)
            prediction = network(mix[None].to(instance.torch_device))[0].cpu()
            sums[..., :covered] += window[:covered] * prediction[..., before : before + covered]
            weights[:covered] += window[:covered]

            done = min(hop, total - start)
            first = max(lead - start, 0)
            waves = sums[..., first:done] / weights[first:done]
            waves = waves.mul_(deviation).add_(mean).numpy()
            if not np.isfinite(waves).all():
                raise InvalidAudioDataError("Audio data must contain only finite values")
            for writer, wave in zip(writers, waves, strict=True):
                writer.write(wave.T)

            rest = width - done
            sums[..., :rest] = sums[..., done:].clone()
            sums[..., rest:] = 0
            weights[:rest] = weights[done:].clone()
            weights[rest:] = 0
    return outputs
