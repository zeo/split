"""The files a network's stems are written to while the song is still running through it."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import numpy as np
import soundfile as sf
from audio_separator.separator.exceptions import InvalidAudioDataError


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
