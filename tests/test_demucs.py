"""Compare the streamed HT Demucs with audio-separator's whole-track pass."""

import logging
import math
import random
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
import torch
from audio_separator.separator.architectures import demucs_separator
from audio_separator.separator.architectures.demucs_separator import DemucsSeparator
from audio_separator.separator.exceptions import InvalidAudioDataError
from audio_separator.separator.uvr_lib_v5.demucs.apply import BagOfModels

from split import engine

RATE = 40
SOURCES = ["drums", "bass", "other", "vocals"]


class MockModel(torch.nn.Module):
    sources, samplerate, audio_channels, segment = SOURCES, RATE, 2, Fraction(5, 2)

    def __init__(self):
        super().__init__()
        self.scale = torch.nn.Parameter(torch.arange(2.0, 6.0))
        self.chunks = []

    def valid_length(self, length):
        return int(self.segment * self.samplerate)

    def forward(self, audio):
        self.chunks.append(audio.clone())
        tone = audio + torch.linspace(-1, 1, audio.shape[-1])
        return torch.stack([tone / scale for scale in self.scale], dim=1)


def separator(out, model_path="tiny.yaml"):
    instance = DemucsSeparator.__new__(DemucsSeparator)
    options = {
        "logger": logging.getLogger("test"),
        "model_path": str(model_path),
        "model_name": "tiny",
        "demucs_model_instance": None,
        "demucs_source_map": demucs_separator.DEMUCS_4_SOURCE_MAPPER,
        "segment_size": "Default",
        "segments_enabled": True,
        "shifts": 1,
        "overlap": 0.25,
        "output_single_stem": None,
        "unwanted": set(),
        "torch_device": torch.device("cpu"),
        "normalization_threshold": math.inf,
        "amplification_threshold": 0.0,
        "sample_rate": RATE,
        "use_soundfile": True,
        "output_format": "WAV",
        "output_dir": str(out),
    }
    for name, value in options.items():
        setattr(instance, name, value)
    out.mkdir()
    return instance


@pytest.fixture
def streamed(monkeypatch):
    monkeypatch.setattr(DemucsSeparator, "separate", DemucsSeparator.separate)
    return engine._stream_demucs


def write_song(path, samples):
    sf.write(path, samples, RATE, subtype="FLOAT")
    return path


def stems(out, names):
    waves = {}
    for name in names:
        label = engine._OUTPUT_LABEL.findall(name)[-1].lower()
        waves[label] = sf.read(out / name, dtype="float32")[0].tobytes(), str(sf.info(out / name).subtype)
    return waves


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("frames", [1, 2, 54, 55, 75, 80, 99, 100, 101, 150, 151, 333])
def test_streaming_writes_the_whole_song_samples(tmp_path, monkeypatch, streamed, frames, seed):
    samples = np.random.default_rng(frames).uniform(-1, 1, (frames, 2)).astype(np.float32)
    source = write_song(tmp_path / "mix.wav", samples)
    whole, bounded = MockModel(), MockModel()
    monkeypatch.setattr(demucs_separator, "HDemucs", lambda sources: None)
    monkeypatch.setattr(demucs_separator, "get_demucs_model", lambda name, repo: BagOfModels([whole]))
    random.seed(seed)
    names = separator(tmp_path / "plain").separate(str(source))

    streamed()
    instance = separator(tmp_path / "bounded")
    instance.demucs_model_instance = bounded
    random.seed(seed)
    written = instance.separate(str(source))
    assert stems(tmp_path / "bounded", written) == stems(tmp_path / "plain", names)
    assert torch.equal(torch.cat(bounded.chunks), torch.cat(whole.chunks))


def test_unwanted_stems_are_not_written(tmp_path, streamed):
    samples = np.random.default_rng(1).uniform(-1, 1, (333, 2)).astype(np.float32)
    source = write_song(tmp_path / "mix.wav", samples)
    streamed()
    every, some = separator(tmp_path / "every"), separator(tmp_path / "some")
    some.unwanted = {"drums", "other"}
    written = {}
    for instance in (every, some):
        instance.demucs_model_instance = MockModel()
        random.seed(1)
        written[instance] = stems(Path(instance.output_dir), instance.separate(str(source)))
    assert written[some] == {name: written[every][name] for name in ("bass", "vocals")}
    assert len(list((tmp_path / "some").iterdir())) == 2


@pytest.mark.parametrize("level", [0, 0.25])
def test_a_song_without_any_change_in_level_stays_finite(tmp_path, streamed, level):
    source = write_song(tmp_path / "mix.wav", np.full((150, 2), level, np.float32))
    streamed()
    instance = separator(tmp_path / "out")
    instance.demucs_model_instance = MockModel()
    for name in instance.separate(str(source)):
        assert np.array_equal(sf.read(tmp_path / "out" / name)[0], np.full((150, 2), level))


@pytest.mark.parametrize("place", [0, 149])
def test_samples_that_are_not_finite_are_refused(tmp_path, streamed, place):
    samples = np.zeros((150, 2), np.float32)
    samples[place] = np.nan
    source = write_song(tmp_path / "mix.wav", samples)
    streamed()
    instance = separator(tmp_path / "out")
    instance.demucs_model_instance = MockModel()
    with pytest.raises(InvalidAudioDataError):
        instance.separate(str(source))


def test_the_network_is_loaded_once_with_its_own_weights(tmp_path, monkeypatch, streamed):
    monkeypatch.syspath_prepend(Path(demucs_separator.__file__).parents[1] / "uvr_lib_v5")
    from demucs.htdemucs import HTDemucs

    shape = {"sources": SOURCES, "channels": 4, "depth": 2, "nfft": 64, "t_layers": 1, "t_heads": 1}
    shape |= {"samplerate": RATE, "segment": Fraction(10)}
    network = HTDemucs(**shape)
    weights = {name: torch.randn(value.shape).half() for name, value in network.state_dict().items()}
    torch.save({"klass": HTDemucs, "args": (), "kwargs": shape, "state": weights}, tmp_path / "abc.th")
    (tmp_path / "tiny.yaml").write_text("models: ['abc']", encoding="utf-8")
    monkeypatch.setattr(HTDemucs, "forward", lambda self, audio: torch.stack([audio] * 4, dim=1))

    streamed()
    source = write_song(tmp_path / "mix.wav", np.zeros((150, 2), np.float32))
    instance = separator(tmp_path / "out", tmp_path / "tiny.yaml")
    instance.separate(str(source))
    loaded = instance.demucs_model_instance
    assert not loaded.training
    for name, value in loaded.state_dict().items():
        assert value.dtype == torch.float32
        assert torch.equal(value, weights[name].float())
    instance.separate(str(source))
    assert instance.demucs_model_instance is loaded
