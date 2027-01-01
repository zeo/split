"""Compare compact streaming overlap with the upstream whole-track accumulation."""

import gc
import json
import shutil
import weakref
from queue import Queue

import pytest
import soundfile as sf
import torch
import torch.nn.functional as F

from split import _scformer, catalog, compact, engine, media, subroformer
from split._subroformer import sub_roformer


def test_compact_is_opt_in():
    (step,) = catalog.plan("band4", "compact")
    assert step.models == ("scformer-small",)
    assert set(step.outputs) == set(compact.STEMS)
    assert catalog.TASKS["band4"].default_tier == "best"
    assert catalog.plan("band4", "fast")[0].models == ("htdemucs",)
    (native,) = catalog.plan("band4", "subroformer")
    assert set(native.outputs) == set(compact.STEMS)
    assert catalog.MODELS[native.models[0]].work_rate == subroformer.WORK_RATE


@pytest.mark.parametrize("backend", [compact, subroformer])
def test_checkpoint_maps_only_until_weights_are_copied(tmp_path, monkeypatch, backend):
    checkpoint, config = tmp_path / "weights.ckpt", tmp_path / "config.yaml"
    rate = media.WORK_RATE if backend is compact else subroformer.WORK_RATE
    overlap = 2 if backend is compact else subroformer.OVERLAP
    config.write_text(
        json.dumps(
            {
                "audio": {"sample_rate": rate, "num_channels": 2, "chunk_size": backend.WIDTH},
                "inference": {"chunk_size": backend.WIDTH, "num_overlap": overlap},
                "training": {"instruments": compact.STEMS},
                "model": {
                    "audio_channels": 2,
                    "sample_rate": rate,
                    "analysis_type": "stft",
                    "attn_backend": "torch",
                },
            }
        ),
        encoding="utf-8",
    )
    weight = torch.tensor([[0.5, -0.25]], dtype=torch.float16)
    bias = torch.tensor([0.75], dtype=torch.float16)
    torch.save({"weight": weight, "bias": bias}, checkpoint)
    load = torch.load

    def track_load(path, **kwargs):
        assert path == checkpoint
        assert kwargs == {"weights_only": True, "map_location": "cpu", "mmap": True}
        return load(path, **kwargs)

    class Linear(torch.nn.Linear):
        def load_state_dict(self, state_dict, **kwargs):
            assert kwargs == {"strict": True}
            return super().load_state_dict(state_dict, **kwargs)

    monkeypatch.setattr(torch, "load", track_load)
    monkeypatch.setattr(_scformer, "SCNetRoformer", lambda **_: Linear(2, 1))
    monkeypatch.setattr(subroformer, "SBRoformer", lambda **_: Linear(2, 1))
    model = backend.load_model(checkpoint, config, torch.device("cpu"))
    checkpoint.unlink()  # In particular, Windows must not retain an open mapping.
    assert not model.training
    torch.testing.assert_close(model.weight, weight.float(), rtol=0, atol=0)
    torch.testing.assert_close(model.bias, bias.float(), rtol=0, atol=0)
    torch.testing.assert_close(model(torch.tensor([[1.0, 2.0]])), bias.float().view(1, 1))

    torch.save({"weight": weight}, checkpoint)
    with pytest.raises(RuntimeError, match="Missing key"):
        backend.load_model(checkpoint, config, torch.device("cpu"))
    checkpoint.unlink()


def test_decode_keeps_source_shape_at_other_work_rate(tmp_path):
    source, decoded = tmp_path / "source.wav", tmp_path / "decoded.wav"
    sf.write(source, torch.zeros(16000).numpy(), 32000, subtype="FLOAT")
    shape = media.decode(source, decoded, work_rate=48000)
    assert (shape.sample_rate, shape.channels, shape.duration) == (32000, 1, 0.5)
    info = sf.info(decoded)
    assert (info.samplerate, info.channels, info.frames) == (48000, 2, 24000)


class MockModel(torch.nn.Module):
    def forward(self, audio):
        # The chunk-local ramp ensures both contributors matter across a seam.
        tone = audio + torch.linspace(-1, 1, audio.shape[-1])
        return torch.stack([tone / i for i in range(2, 6)], dim=1)


def reference(audio, width, overlap, model):
    hop, fade = width // overlap, width // 10
    size = audio.shape[-1]
    margin = width - hop
    border = margin if size > 2 * margin else 0
    mix = F.pad(audio, (border, border), mode="reflect") if border else audio
    length = mix.shape[-1]
    sums = torch.zeros(4, 2, length)
    weights = torch.zeros(length)
    for start in range(0, length, hop):
        part = mix[..., start : start + width]
        n = part.shape[-1]
        chunk = F.pad(part, (0, width - n), mode="reflect" if n > width // 2 else "constant")
        result = model(chunk[None])[0, ..., :n]
        weight = torch.ones(width)
        if start:
            weight[:fade] = torch.linspace(0, 1, fade)
        if start + hop < length:
            weight[-fade:] = torch.linspace(1, 0, fade)
        sums[..., start : start + n] += result * weight[:n]
        weights[start : start + n] += weight[:n]
    return (sums / weights)[..., border : border + size]


@pytest.mark.parametrize("overlap,rate", [(2, 44100), (4, 48000)])
@pytest.mark.parametrize("size", [1, 9, 10, 11, 19, 20, 21, 39, 40, 41, 59, 60, 61, 199, 300])
def test_streaming_matches_whole_track_at_edges_and_seams(tmp_path, overlap, rate, size):
    width = 40
    audio = torch.rand(2, size, generator=torch.Generator().manual_seed(size)) * 2 - 1
    source = tmp_path / "source.wav"
    sf.write(source, audio.T.contiguous().numpy(), rate, subtype="FLOAT")
    progress = []
    model = MockModel()
    outputs = compact.separate(
        model, source, tmp_path, torch.device("cpu"), progress.append, width=width, overlap=overlap, rate=rate
    )
    expected = reference(audio, width, overlap, model)
    assert progress[-1] == 1
    assert progress == sorted(set(progress))
    for file, samples in zip(outputs.values(), expected, strict=True):
        actual, actual_rate = sf.read(file, dtype="float32")
        assert rate == actual_rate
        assert torch.equal(torch.from_numpy(actual.T), samples)


def test_a_silent_chunk_is_separated_once(tmp_path):
    audio = torch.rand(2, 400, generator=torch.Generator().manual_seed(1))
    audio[:, 100:300] = 0
    source = tmp_path / "source.wav"
    sf.write(source, audio.T.contiguous().numpy(), media.WORK_RATE, subtype="FLOAT")
    model = MockModel()
    expected = reference(audio, 40, 2, model)
    silent = []
    model.register_forward_hook(lambda _, inputs, out: silent.append(not inputs[0].any()))
    outputs = compact.separate(model, source, tmp_path, torch.device("cpu"), lambda _: None, width=40)
    assert sum(silent) == 1
    for file, samples in zip(outputs.values(), expected, strict=True):
        assert torch.equal(torch.from_numpy(sf.read(file, dtype="float32")[0].T), samples)


def test_config_does_not_allow_python_objects():
    assert compact.yaml.load("!!python/tuple [1, 2]", Loader=compact.SafeConfig) == [1, 2]
    with pytest.raises(compact.yaml.YAMLError):
        compact.yaml.load("!!python/name:builtins.open ''", Loader=compact.SafeConfig)


@pytest.mark.parametrize("overlap,rate", [(2, 44100), (4, 48000)])
@pytest.mark.parametrize("stems", [{"drums"}, {"bass", "other"}])
def test_subset_writes_exact_full_model_outputs(tmp_path, overlap, rate, stems):
    audio = torch.rand(2, 241, generator=torch.Generator().manual_seed(7))
    src = tmp_path / "source.wav"
    sf.write(src, audio.T.contiguous().numpy(), rate, subtype="FLOAT")
    full, partial = tmp_path / "full", tmp_path / "partial"
    full.mkdir()
    partial.mkdir()
    model, device = MockModel(), torch.device("cpu")
    full_progress, partial_progress = [], []
    options = {"width": 40, "overlap": overlap, "rate": rate}
    expected = compact.separate(model, src, full, device, full_progress.append, **options)
    actual = compact.separate(model, src, partial, device, partial_progress.append, stems=stems, **options)
    assert actual.keys() == stems
    assert {p.stem for p in partial.iterdir()} == stems
    assert full_progress == partial_progress
    for stem in stems:
        samples, actual_rate = sf.read(actual[stem], dtype="float32")
        reference_samples, expected_rate = sf.read(expected[stem], dtype="float32")
        assert actual_rate == expected_rate == rate
        assert torch.equal(torch.from_numpy(samples), torch.from_numpy(reference_samples))


def test_subset_keeps_joint_finiteness_check(tmp_path):
    class BadModel(MockModel):
        def forward(self, audio):
            result = super().forward(audio)
            result[:, 3] = float("nan")
            return result

    src = tmp_path / "source.wav"
    sf.write(src, torch.zeros(21, 2).numpy(), media.WORK_RATE, subtype="FLOAT")
    with pytest.raises(RuntimeError, match="non-finite"):
        compact.separate(
            BadModel(), src, tmp_path, torch.device("cpu"), lambda _: None, width=40, stems={"vocals"}
        )


@pytest.mark.parametrize("tier", ["fast", "compact", "subroformer"])
def test_subset_scratch_budget_saves_only_unwritten_stems(tier):
    recipe = catalog.plan("band4", tier)
    step = recipe[0]
    model = catalog.MODELS[step.models[0]]
    wanted = ["vocals"]
    assert engine._selected_stems(model, step, engine._needed_stems(step, (), wanted)) == {"vocals"}
    downstream = catalog.Step(("karaoke-anvuew",), {"lead": "lead"}, "drums")
    assert engine._selected_stems(model, step, engine._needed_stems(step, (downstream,), wanted)) == {
        "vocals",
        "drums",
    }
    assert engine._selected_stems(model, step, set(compact.STEMS)) is None
    float_wav = model.work_rate * 2 * 4 * 60
    encoded = 48000 * 2 * 4 * 60
    # the mix, the one model stem and room for its mixdown, then that stem and the original
    needed = engine.work_bytes(recipe, wanted, 60, 48000, 2, work_rate=model.work_rate)
    assert needed == 3 * float_wav + 2 * encoded + engine.SPARE


@torch.inference_mode()
@pytest.mark.parametrize("backend", [_scformer, sub_roformer])
def test_a_block_gives_the_same_audio_in_pieces(monkeypatch, backend):
    monkeypatch.setattr(engine, "PIECE_ROWS", 1000)
    torch.manual_seed(1)
    options = {}
    if backend is _scformer:
        rotary = _scformer.RotaryEmbedding(8)
        block = _scformer.Transformer(dim=16, depth=1, dim_head=8, heads=2, rotary_embed=rotary)
        layer = block.layers[0][1]
    else:
        block = sub_roformer.TransformerBlock(16, 2)
        layer = block.ffn
        options = {"rope": sub_roformer.RoPE(8), "pos": None}
    x = torch.randn(62, 101, 16)
    expected = block(x, **options)
    bands = []
    layer.register_forward_hook(lambda _, inputs, out: bands.append(len(inputs[0])))
    engine._run_in_pieces(block)
    torch.testing.assert_close(block(x, **options), expected, rtol=0, atol=1e-5)
    assert bands == [12, 12, 12, 12, 12, 2]


@pytest.mark.parametrize("fails", [False, True])
def test_a_song_does_not_leave_its_network_to_the_next(monkeypatch, fails):
    networks, kept = [], []

    class Runner:
        def __init__(self):
            self.device = {"kind": "cpu"}

        def separate(self, request, emit, *, checkpoint):
            kept.append(sum(network() is not None for network in networks))
            network = sub_roformer.TransformerBlock(16, 2)
            engine._run_in_pieces(network)
            networks.append(weakref.ref(network))
            if fails:
                raise RuntimeError("the separator produced non-finite audio")
            return {}

    monkeypatch.setattr(engine, "Runner", Runner)
    monkeypatch.setattr(engine.paths, "expose_ffmpeg", lambda: None)
    inbox, outbox = Queue(), Queue()
    for request in ({"key": "first"}, {"key": "second"}, None):
        inbox.put(request)
    gc.disable()
    try:
        with pytest.raises(SystemExit):
            engine.worker_main(inbox, outbox)
    finally:
        gc.enable()
    assert kept == [0, 0]
    ended = "error" if fails else "done"
    assert [outbox.get_nowait()["type"] for _ in range(3)] == ["ready", ended, ended]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
@pytest.mark.parametrize("tier", ["compact", "subroformer"])
def test_worker_preserves_requested_stems_and_preview(tmp_path, monkeypatch, tier):
    runner = engine.Runner.__new__(engine.Runner)
    runner.device = {"kind": "cpu"}
    monkeypatch.setattr(runner, "_check_weights", lambda *_: None)
    monkeypatch.setattr(compact, "load_model", lambda *_: MockModel())
    monkeypatch.setattr(subroformer, "load_model", lambda *_: MockModel())
    in_pieces = []
    monkeypatch.setattr(engine, "_run_in_pieces", in_pieces.append)
    original_separate = compact.separate

    def small_windows(*args, **kwargs):
        return original_separate(*args, **(kwargs | {"width": 40}))

    monkeypatch.setattr(compact, "separate", small_windows)
    source = tmp_path / "source.wav"
    sf.write(source, torch.linspace(-0.2, 0.2, 441).numpy(), media.WORK_RATE, subtype="FLOAT")
    scan = media.waveform_gain

    def check_model_outputs(inputs):
        assert {file.stem for file in (tmp_path / "work" / "step0").glob("*/*.wav")} == {"drums"}
        return scan(inputs)

    monkeypatch.setattr(media, "waveform_gain", check_model_outputs)
    result = runner.separate(
        {
            "job_dir": str(tmp_path),
            "source": str(source),
            "task": "band4",
            "tier": tier,
            "stems": ["drums"],
            "format": "wav",
        },
        lambda **_: None,
    )
    assert result["outputs"] == {"drums": "drums.wav"}
    assert len(in_pieces) == 1
    assert sf.info(tmp_path / "drums.wav").channels == 1
    assert {file.stem for file in (tmp_path / "peaks").iterdir()} == {"drums", "original"}
    assert not (tmp_path / "work").exists()
