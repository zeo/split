"""The files a network's stems are written to while the song is still running through it."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from audio_separator.separator.exceptions import InvalidAudioDataError


def once_for_silence(
    network: Callable[[torch.Tensor], torch.Tensor],
) -> Callable[[torch.Tensor], torch.Tensor]:
    """Run a network on the first silent chunk of a song and give the same answer for the others."""
    answers = {}

    def run(audio: torch.Tensor) -> torch.Tensor:
        if audio.any():
            return network(audio)
        if audio.shape not in answers:
            answers[audio.shape] = network(audio)
        return answers[audio.shape]

    return run


@contextmanager
def open_song(
    instance, source: Path, names: list[str]
) -> Iterator[tuple[sf.SoundFile, list[str], Callable[[Iterable[np.ndarray]], None]]]:
    """The song, the names audio-separator gives its stems, and a call that appends to all of them."""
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

        def write(waves: Iterable[np.ndarray]) -> None:
            for writer, wave in zip(writers, waves, strict=True):
                if not np.isfinite(wave).all():
                    raise InvalidAudioDataError("Audio data must contain only finite values")
                writer.write(wave.T)

        yield track, outputs, write
