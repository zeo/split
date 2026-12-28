"""RoFormer inference that holds one chunk of the song where audio-separator holds all of it."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from audio_separator.separator.exceptions import InvalidAudioDataError


def _hamming(width: int) -> torch.Tensor:
    """The window audio-separator takes from scipy.signal, which is slow to import."""
    return torch.tensor(0.54 + (1 - 0.54) * np.cos(np.linspace(-np.pi, np.pi, width)), dtype=torch.float32)


class _NoMask(torch.nn.Module):
    def __init__(self, estimator: torch.nn.Module) -> None:
        super().__init__()
        self.width = sum(estimator.dim_inputs)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return x.new_zeros(*x.shape[:-2], self.width)


@contextmanager
def _without_masks(network: torch.nn.Module, skipped: list[int]):
    """Answer silence for the skipped stems instead of estimating their masks.

    Leaving them out would change the shape of what follows, and with it how the other stems round.
    """
    estimators = network.mask_estimators
    network.mask_estimators = torch.nn.ModuleList(
        _NoMask(estimator) if index in skipped else estimator for index, estimator in enumerate(estimators)
    )
    try:
        yield
    finally:
        network.mask_estimators = estimators


@torch.no_grad()
def separate(instance, source: Path, bar: Callable[[list[int]], Iterable[int]]) -> list[str]:
    """Write the samples MDXCSeparator.separate writes, each block once no later chunk can change it."""
    config = instance.model_data_cfgdict
    target = config.training.target_instrument
    names = (
        [instance.primary_stem_name, instance.secondary_stem_name] if target else config.training.instruments
    )
    wanted = [name for name in names if name.lower() not in instance.unwanted]
    instance.audio_file_base = source.stem
    outputs = [instance.get_stem_output_path(name, None) for name in wanted]
    # a residual is what every other stem leaves of the mix
    estimated = names if target or any(name.lower() == instance.residual for name in wanted) else wanted
    skipped = [index for index, name in enumerate(names) if name not in estimated]

    with ExitStack() as stack:
        if skipped:
            stack.enter_context(_without_masks(instance.model_run, skipped))
        track = stack.enter_context(sf.SoundFile(source))
        writers = [
            stack.enter_context(
                sf.SoundFile(
                    Path(instance.output_dir) / name, "w", track.samplerate, track.channels, subtype="FLOAT"
                )
            )
            for name in outputs
        ]
        override = instance._use_model_segment_override(track.frames / track.samplerate)
        segment = instance.segment_size if override else config.inference.dim_t
        hop = getattr(config.model, "stft_hop_length", None) or config.audio.hop_length
        width = int(hop) * (int(segment) - 1)
        starts = instance._roformer_chunk_starts(track.frames, width, width // instance.overlap)

        device = next(instance.model_run.parameters()).device
        window = _hamming(width)
        sums = torch.zeros(1 if target else len(names), track.channels, width)
        weights = torch.zeros(width)
        for start, following in zip(bar(starts), [*starts[1:], track.frames], strict=True):
            track.seek(start)
            mix = np.ascontiguousarray(track.read(width, dtype="float32", always_2d=True).T)
            if not np.isfinite(mix).all():
                raise InvalidAudioDataError(f"Audio file {source} contains non-finite samples")
            prediction = instance._run_roformer_model(torch.from_numpy(mix).to(device)).cpu()
            instance.overlap_add(sums, prediction, window, 0, mix.shape[1])
            covered = min(mix.shape[1], prediction.shape[-1])
            weights[:covered] += window[:covered]

            done = following - start
            mix = mix[:, :done]
            waves = (sums[..., :done] / weights[:done].clamp(min=1e-10)).numpy()
            if target:
                waves = waves[0], mix - waves[0]
            stems = dict(zip(names, waves, strict=True))
            if instance.residual:
                name = next(name for name in stems if name.lower() == instance.residual)
                stems[name] = mix - sum(wave for key, wave in stems.items() if key != name)
            for writer, wave in zip(writers, (stems[name] for name in wanted), strict=True):
                if not np.isfinite(wave).all():
                    raise InvalidAudioDataError("Audio data must contain only finite values")
                writer.write(wave.T)

            rest = width - done
            sums[..., :rest] = sums[..., done:].clone()
            sums[..., rest:] = 0
            weights[:rest] = weights[done:].clone()
            weights[rest:] = 0
    return outputs
