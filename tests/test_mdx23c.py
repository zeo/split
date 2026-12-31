"""Compare the streamed MDX23C with audio-separator's whole-track pass."""

import logging
import math
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
import torch
from audio_separator.separator.architectures.mdxc_separator import MDXCSeparator
from audio_separator.separator.exceptions import InvalidAudioDataError
from ml_collections import ConfigDict

from split import engine

RATE = 10
STEMS = ["kick", "snare", "hh"]
WIDTH, SHORT_WIDTH = 80, 40


class MockModel(torch.nn.Module):
    num_target_instruments = len(STEMS)

    def __init__(self):
        super().__init__()
        self.batches = []

    def forward(self, audio):
        self.batches.append(audio.clone())
        tone = audio * torch.linspace(1, 2, audio.shape[-1])
        return torch.stack([tone / scale for scale in range(2, 2 + len(STEMS))], dim=1)


def separator(out, overlap=4, batch_size=1):
    instance = MDXCSeparator.__new__(MDXCSeparator)
    options = {
        "logger": logging.getLogger("test"),
        "model_name": "tiny",
        "model_run": MockModel(),
        "model_data_cfgdict": ConfigDict(
            {
                "audio": {"hop_length": 8},
                "inference": {"dim_t": WIDTH // 8 + 1},
                "training": {"instruments": STEMS, "target_instrument": None},
            }
        ),
        "is_roformer": False,
        "is_primary_stem_main_target": False,
        "process_all_stems": True,
        "override_model_segment_size": False,
        "segment_size": SHORT_WIDTH // 8 + 1,
        "overlap": overlap,
        "batch_size": batch_size,
        "pitch_shift": 0,
        "torch_device": torch.device("cpu"),
        "normalization_threshold": math.inf,
        "amplification_threshold": 0.0,
        "sample_rate": RATE,
        "use_soundfile": True,
        "output_single_stem": None,
        "unwanted": set(),
        "output_format": "WAV",
        "output_dir": str(out),
    }
    for name, value in options.items():
        setattr(instance, name, value)
    out.mkdir()
    return instance


@pytest.fixture
def streamed(monkeypatch):
    monkeypatch.setattr(MDXCSeparator, "separate", MDXCSeparator.separate)
    return engine._stream_mdxc


def write_song(path, samples):
    sf.write(path, samples, RATE, subtype="FLOAT")
    return path


def stems(out, names):
    waves = {}
    for name in names:
        label = engine._OUTPUT_LABEL.findall(name)[-1].lower()
        waves[label] = sf.read(out / name, dtype="float32")[0].tobytes(), sf.info(out / name).subtype
    return waves


@pytest.mark.parametrize("batch_size", [1, 3])
@pytest.mark.parametrize("overlap", [1, 2, 4, 8])
@pytest.mark.parametrize("frames", [1, 2, 39, 40, 41, 99, 100, 101, 119, 120, 121, 160, 333])
def test_streaming_writes_the_whole_song_samples(tmp_path, streamed, frames, overlap, batch_size):
    samples = np.random.default_rng(frames).uniform(-1, 1, (frames, 2)).astype(np.float32)
    samples[::7] = -0.0
    source = write_song(tmp_path / "mix.wav", samples)
    whole = separator(tmp_path / "plain", overlap, batch_size)
    names = whole.separate(str(source))

    streamed()
    bounded = separator(tmp_path / "bounded", overlap, batch_size)
    written = bounded.separate(str(source))
    assert stems(tmp_path / "bounded", written) == stems(tmp_path / "plain", names)
    fed, expected = (torch.cat(instance.model_run.batches) for instance in (bounded, whole))
    # the whole-song pass may end on a chunk of nothing but padding
    assert torch.equal(fed, expected[: len(fed)])
    assert not expected[len(fed) :].any()
    assert {len(batch) for batch in bounded.model_run.batches[:-1]} <= {batch_size}
    assert fed.shape[-1] == (SHORT_WIDTH if frames < 100 else WIDTH)


@pytest.mark.parametrize("batch_size", [1, 2])
def test_a_silent_chunk_is_separated_once(tmp_path, streamed, batch_size):
    samples = np.random.default_rng(1).uniform(-1, 1, (800, 2)).astype(np.float32)
    samples[200:600] = 0
    source = write_song(tmp_path / "mix.wav", samples)
    whole = separator(tmp_path / "plain", 2, batch_size)
    names = whole.separate(str(source))
    streamed()
    bounded = separator(tmp_path / "bounded", 2, batch_size)
    assert stems(tmp_path / "bounded", bounded.separate(str(source))) == stems(tmp_path / "plain", names)
    assert sum(not batch.any() for batch in bounded.model_run.batches) == 1


def test_unwanted_stems_are_not_written(tmp_path, streamed):
    samples = np.random.default_rng(1).uniform(-1, 1, (333, 2)).astype(np.float32)
    source = write_song(tmp_path / "mix.wav", samples)
    streamed()
    every, some = separator(tmp_path / "every"), separator(tmp_path / "some", batch_size=3)
    some.unwanted = {"snare"}
    written = [stems(Path(each.output_dir), each.separate(str(source))) for each in (every, some)]
    assert written[1] == {name: written[0][name] for name in ("kick", "hh")}
    assert len(list((tmp_path / "some").iterdir())) == 2


@pytest.mark.parametrize("place", [0, 149])
def test_samples_that_are_not_finite_are_refused(tmp_path, streamed, place):
    samples = np.zeros((150, 2), np.float32)
    samples[place] = np.nan
    source = write_song(tmp_path / "mix.wav", samples)
    streamed()
    with pytest.raises(InvalidAudioDataError):
        separator(tmp_path / "out").separate(str(source))
