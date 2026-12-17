"""Compare compact streaming overlap with the upstream whole-track accumulation."""

import pytest
import soundfile as sf
import torch
import torch.nn.functional as F

from split import catalog, compact, media, subroformer


def test_compact_is_opt_in():
    (step,) = catalog.plan("band4", "compact")
    assert step.models == ("scformer-small",)
    assert set(step.outputs) == set(compact.STEMS)
    assert catalog.TASKS["band4"].default_tier == "best"
    assert catalog.plan("band4", "fast")[0].models == ("htdemucs",)
    (native,) = catalog.plan("band4", "subroformer")
    assert set(native.outputs) == set(compact.STEMS)
    assert catalog.MODELS[native.models[0]].work_rate == subroformer.WORK_RATE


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


def test_config_does_not_allow_python_objects():
    assert compact.yaml.load("!!python/tuple [1, 2]", Loader=compact.SafeConfig) == [1, 2]
    with pytest.raises(compact.yaml.YAMLError):
        compact.yaml.load("!!python/name:builtins.open ''", Loader=compact.SafeConfig)
