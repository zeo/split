"""Compare the streamed RoFormers with audio-separator's whole-track pass."""

import importlib
import logging
import math
import os
import subprocess
import sys

import numpy as np
import pytest
import soundfile as sf
import torch
from audio_separator.separator.architectures.mdxc_separator import MDXCSeparator
from audio_separator.separator.exceptions import InvalidAudioDataError
from audio_separator.separator.uvr_lib_v5.roformer import attend, bs_roformer, mel_band_roformer, rotary
from ml_collections import ConfigDict
from rotary_embedding_torch import RotaryEmbedding
from scipy import signal

from split import engine, roformer

HOP, FRAMES = 8, 6
WIDTH = HOP * (FRAMES - 1)
# ten seconds of audio is where audio-separator stops overriding the chunk length
RATE = 10


class MockModel(torch.nn.Module):
    def __init__(self, stems):
        super().__init__()
        self.scale = torch.nn.Parameter(torch.arange(2.0, 2.0 + stems))
        self.widths = []

    def forward(self, audio):
        size = audio.shape[-1]
        self.widths.append(size)
        # like the inverse transform, drop what does not fill a hop
        tone = (audio + torch.linspace(-1, 1, size))[..., : size - size % HOP or size]
        stems = torch.stack([tone / scale for scale in self.scale], dim=1)
        return stems[:, 0] if len(self.scale) == 1 else stems


def separator(out, instruments, target=None, residual="", overlap=2):
    instance = MDXCSeparator.__new__(MDXCSeparator)
    names = [target, *(name for name in instruments if name != target)] if target else instruments
    options = {
        "is_roformer": True,
        "logger": logging.getLogger("test"),
        "model_run": MockModel(1 if target else len(instruments)).eval(),
        "model_data_cfgdict": ConfigDict(
            {
                "model": {"stft_hop_length": HOP},
                "inference": {"dim_t": FRAMES},
                "training": {"instruments": instruments, "target_instrument": target},
            }
        ),
        "is_primary_stem_main_target": bool(target),
        "primary_stem_name": names[0],
        "secondary_stem_name": names[1],
        "process_all_stems": True,
        "output_single_stem": None,
        "override_model_segment_size": False,
        "segment_size": 4,
        "overlap": overlap,
        "pitch_shift": 0,
        "residual": residual,
        "unwanted": set(),
        "torch_device": torch.device("cpu"),
        "normalization_threshold": math.inf,
        "amplification_threshold": 0.0,
        "sample_rate": RATE,
        "use_soundfile": True,
        "output_format": "WAV",
        "output_dir": str(out),
        "model_name": "tiny",
    }
    for name, value in options.items():
        setattr(instance, name, value)
    out.mkdir()
    return instance


def whole_song(instance, source):
    demix = instance.demix

    def complement(mix, **options):
        stems = demix(mix=mix, **options)
        name = next(name for name in stems if name.lower() == instance.residual)
        stems[name] = mix - sum(wave for key, wave in stems.items() if key != name)
        return stems

    if instance.residual:
        instance.demix = complement
    return MDXCSeparator.separate(instance, str(source))


@pytest.fixture
def streamed(monkeypatch):
    whole = MDXCSeparator.separate

    def run(instance, source):
        with monkeypatch.context() as patch:
            patch.setattr(MDXCSeparator, "separate", whole)
            engine._stream_mdxc()
            return MDXCSeparator.separate(instance, str(source))

    return run


def write_song(path, frames):
    samples = np.random.default_rng(frames).uniform(-1, 1, (frames, 2)).astype(np.float32)
    sf.write(path, samples, RATE, subtype="FLOAT")
    return path


@pytest.mark.parametrize("overlap", [1, 2, 4])
@pytest.mark.parametrize(
    "options",
    [
        {"instruments": ["Vocals", "Instrumental"], "residual": "instrumental"},
        {"instruments": ["crowd", "other"], "target": "other"},
        {"instruments": ["vocals", "drums", "bass"]},
    ],
)
@pytest.mark.parametrize("frames", [1, 23, 24, 25, 99, 100, 119, 120, 121, 333])
def test_streaming_writes_the_whole_song_samples(tmp_path, streamed, frames, options, overlap):
    source = write_song(tmp_path / "mix.wav", frames)
    plain = separator(tmp_path / "plain", overlap=overlap, **options)
    bounded = separator(tmp_path / "bounded", overlap=overlap, **options)
    names = whole_song(plain, source)
    assert sorted(streamed(bounded, source)) == sorted(names)
    assert bounded.model_run.widths == plain.model_run.widths
    assert max(bounded.model_run.widths) <= WIDTH
    for name in names:
        expected, actual = tmp_path / "plain" / name, tmp_path / "bounded" / name
        assert str(sf.info(actual)).replace("bounded", "plain") == str(sf.info(expected))
        assert (
            sf.read(actual, dtype="float32")[0].tobytes() == sf.read(expected, dtype="float32")[0].tobytes()
        )


@torch.no_grad()
@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize(
    ("residual", "unwanted", "estimated"),
    [("", {"vocals", "bass"}, {1}), ("bass", {"vocals", "drums"}, {0, 1, 2}), ("bass", {"bass"}, {0, 1})],
)
def test_unwanted_stems_are_neither_estimated_nor_written(
    tmp_path, streamed, threads, count, residual, unwanted, estimated
):
    threads(count)
    names = ["vocals", "drums", "bass"]
    shape = {"stft_n_fft": 64, "stft_hop_length": HOP, "stft_win_length": 64, "freqs_per_bands": (1, 8, 24)}
    torch.manual_seed(1)
    network = bs_roformer.BSRoformer(dim=16, depth=1, dim_head=16, heads=2, stereo=True, num_stems=3, **shape)
    source = write_song(tmp_path / "mix.wav", 150)
    every = separator(tmp_path / "all", names, residual=residual)
    some = separator(tmp_path / "some", names, residual=residual)
    every.model_run = some.model_run = network.eval()
    streamed(every, source)
    ran = set()
    for index, estimator in enumerate(network.mask_estimators):
        estimator.register_forward_hook(lambda *_, index=index: ran.add(index))
    some.unwanted = unwanted
    estimators = network.mask_estimators
    written = streamed(some, source)
    assert ran == estimated
    assert network.mask_estimators is estimators
    assert len(written) == 3 - len(unwanted)
    assert sorted(path.name for path in (tmp_path / "some").iterdir()) == sorted(written)
    for name in written:
        alone, together = (
            sf.read(tmp_path / folder / name, dtype="float32")[0] for folder in ("some", "all")
        )
        assert alone.tobytes() == together.tobytes()


def test_a_silent_chunk_is_separated_once(tmp_path, streamed):
    source = write_song(tmp_path / "mix.wav", 400)
    samples, _ = sf.read(source, dtype="float32")
    samples[100:300] = 0
    sf.write(source, samples, RATE, subtype="FLOAT")
    plain, bounded = (separator(tmp_path / name, ["vocals", "drums"]) for name in ("plain", "bounded"))
    names = whole_song(plain, source)
    assert sorted(streamed(bounded, source)) == sorted(names)
    # nine windows of 40 samples, 20 apart, fit into the silence
    assert len(bounded.model_run.widths) == len(plain.model_run.widths) - 8
    for name in names:
        written = [sf.read(tmp_path / folder / name, dtype="float32")[0] for folder in ("plain", "bounded")]
        assert written[0].tobytes() == written[1].tobytes()


def test_streaming_reports_each_chunk_and_can_be_stopped(tmp_path, streamed, monkeypatch):
    source = write_song(tmp_path / "mix.wav", 200)
    seen = []
    monkeypatch.setattr(engine._Bar, "sink", seen.append)
    streamed(separator(tmp_path / "all", ["vocals", "other"]), source)
    assert seen == sorted(set(seen)) and seen[-1] == 1

    def stop(fraction):
        raise engine.WorkerStopped

    monkeypatch.setattr(engine._Bar, "sink", stop)
    stopped = separator(tmp_path / "stopped", ["vocals", "other"])
    with pytest.raises(engine.WorkerStopped):
        streamed(stopped, source)
    assert len(stopped.model_run.widths) == 1


@pytest.mark.parametrize("place", ["mix", "prediction"])
def test_streaming_refuses_samples_that_are_not_finite(tmp_path, streamed, place):
    source = write_song(tmp_path / "mix.wav", 200)
    instance = separator(tmp_path / "out", ["vocals", "other"])
    if place == "mix":
        samples, _ = sf.read(source, dtype="float32")
        samples[150] = np.nan
        sf.write(source, samples, RATE, subtype="FLOAT")
    else:
        torch.nn.init.zeros_(instance.model_run.scale)
    with pytest.raises(InvalidAudioDataError, match="finite"):
        streamed(instance, source)


@pytest.fixture
def threads():
    before = torch.get_num_threads()
    yield torch.set_num_threads
    torch.set_num_threads(before)


@torch.no_grad()
@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize(("batch", "length"), [(62, 331), (331, 62)])
def test_rotary_on_the_cpu_is_exact_however_threads_split_it(threads, count, batch, length):
    threads(count)
    mixed = torch.randn(batch, length, 3 * 8 * 64, generator=torch.Generator().manual_seed(1))
    query = mixed.unflatten(-1, (3, 8, 64)).permute(2, 0, 3, 1, 4)[1]
    embed = RotaryEmbedding(dim=64)
    expected = rotary.rotate_queries_or_keys(embed, query)
    actual = engine._rotate_on_cpu(embed, query)
    assert torch.equal(actual, expected)
    assert actual.stride() == expected.stride()


@torch.no_grad()
@pytest.mark.parametrize(
    ("module", "network", "bands"),
    [
        (bs_roformer, "BSRoformer", {"freqs_per_bands": (1, 8, 24)}),
        (mel_band_roformer, "MelBandRoformer", {"num_bands": 4}),
    ],
)
def test_roformers_on_the_cpu_separate_the_same_samples(monkeypatch, threads, module, network, bands):
    threads(1)
    shape = {"stft_n_fft": 64, "stft_hop_length": 16, "stft_win_length": 64, "stereo": True}

    def build(source):
        torch.manual_seed(1)
        return getattr(source, network)(dim=16, depth=1, dim_head=16, heads=2, **shape, **bands).eval()

    audio = torch.randn(1, 2, 1600, generator=torch.Generator().manual_seed(2))
    expected = build(module)(audio)

    # put back what the engine replaces for the whole process
    monkeypatch.setattr(attend.Attend, "__init__", attend.Attend.__init__)
    # nothing may fall back to the version the engine replaces
    monkeypatch.setattr(rotary, "rotate_queries_or_keys", None)
    engine._speed_up_roformers()
    monkeypatch.delitem(sys.modules, module.__name__)
    assert torch.equal(build(importlib.import_module(module.__name__))(audio), expected)


@torch.no_grad()
@pytest.mark.parametrize("frames", [331, 801])
def test_pieces_of_a_block_give_the_same_samples(threads, monkeypatch, frames):
    threads(1)
    monkeypatch.setattr(engine, "PIECE_ROWS", 500)
    shape = {"stft_n_fft": 64, "stft_hop_length": 16, "stft_win_length": 64, "freqs_per_bands": (1, 8, 24)}
    torch.manual_seed(1)
    blocks = {"depth": 1, "time_transformer_depth": 1, "freq_transformer_depth": 1}
    network = bs_roformer.BSRoformer(dim=32, dim_head=16, heads=8, stereo=True, **blocks, **shape).eval()
    audio = torch.randn(1, 2, 16 * (frames - 1))
    expected = network(audio)
    rows = []
    for block in network.modules():
        if isinstance(block, bs_roformer.FeedForward):
            block.register_forward_hook(lambda _, inputs, out: rows.append(inputs[0].shape[:2].numel()))
    engine._run_in_pieces(network)
    engine._run_in_pieces(network)
    assert torch.equal(network(audio), expected)
    assert sum(rows) == 2 * 3 * frames
    assert len(rows) > 2


@pytest.mark.parametrize("width", [2, 7, 409600, 749259])
def test_the_chunk_window_is_scipys(width):
    expected = torch.tensor(signal.windows.hamming(width), dtype=torch.float32)
    assert torch.equal(roformer._hamming(width), expected)


def test_the_engine_starts_without_libraries_most_songs_never_use():
    script = """
import sys
from split import engine
engine.Runner()
print(*{"scipy.signal", "numba"} & sys.modules.keys())
from audio_separator.separator.architectures.mdxc_separator import signal, spec_utils
print(*signal.windows.hamming(3).round(2), *spec_utils.correlate([1, 2], [3]))
from audio_separator.separator.uvr_lib_v5.roformer import bs_roformer, mel_band_roformer
print(*(net._rotate_queries_or_keys.__module__ for net in (bs_roformer, mel_band_roformer)))
"""
    env = {**os.environ, "SPLIT_DEVICE": "cpu"}
    ran = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True)
    assert ran.stdout.splitlines() == ["", "0.08 1.0 0.08 3 6", "split.engine split.engine"]
