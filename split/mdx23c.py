"""MDX23C inference that holds one batch of the song where audio-separator holds all of it."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from itertools import batched
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
import torch.nn.functional as F
from audio_separator.separator.exceptions import InvalidAudioDataError

from .stems import once_for_silence, open_song


def _read(track: sf.SoundFile, start: int, width: int) -> torch.Tensor:
    left, right = max(start, 0), min(start + width, track.frames)
    track.seek(left)
    samples = track.read(right - left, dtype="float32", always_2d=True)
    if not np.isfinite(samples).all():
        raise InvalidAudioDataError(f"Audio file {track.name} contains non-finite samples")
    return F.pad(torch.from_numpy(samples.T), (left - start, start + width - right))


@torch.no_grad()
def separate(instance, source: Path, bar: Callable[[list[tuple]], Iterable[tuple]]) -> list[str]:
    """Write the samples MDXCSeparator.separate writes, each block once no later chunk can change it."""
    config = instance.model_data_cfgdict
    instruments = config.training.instruments
    kept = [index for index, name in enumerate(instruments) if name.lower() not in instance.unwanted]
    names = [instruments[index] for index in kept]
    with open_song(instance, source, names) as (track, outputs, write):
        override = instance._use_model_segment_override(track.frames / track.samplerate)
        segment = instance.segment_size if override else config.inference.dim_t
        width = config.audio.hop_length * (segment - 1)
        hop = width // instance.overlap
        starts = range(hop - width, track.frames, hop)
        unfinished = torch.zeros(len(names), track.channels, width - hop)
        estimate = once_for_silence(instance.model_run)
        for batch in bar(list(batched(starts, instance.batch_size, strict=False))):
            mix = torch.stack([_read(track, start, width) for start in batch])
            predictions = estimate(mix.to(instance.torch_device))
            predictions = predictions[:, kept].to("cpu", torch.float32)
            # audio-separator adds onto zeros, which drops the sign of a negative zero
            predictions += 0
            for start, sums in zip(batch, predictions, strict=True):
                sums[..., : width - hop] += unfinished
                unfinished = sums[..., hop:]
                first, done = max(-start, 0), min(hop, track.frames - start)
                if first < done:
                    write((sums[..., first:done] / instance.overlap).numpy())
    return outputs
