import errno
import sys
import types

import pytest

from split import catalog, engine, media, paths


def test_job_disk_estimate_grows_with_models_and_length():
    vocals = catalog.plan("vocals", "best", False)
    ultra = catalog.plan("vocals", "ultra", False)
    stems = ["vocals", "instrumental"]
    short = engine.work_bytes(vocals, stems, 60, 44100, 2)
    assert engine.work_bytes(vocals, stems, 240, 44100, 2) > 3 * (short - engine.SPARE)
    assert engine.work_bytes(ultra, stems, 60, 44100, 2) > short


def test_mild_blend_still_sums_to_the_input(tmp_path):
    import numpy as np
    import soundfile as sf

    rng = np.random.default_rng(0)
    clean, noise = rng.standard_normal((2, 4800, 2)).astype("float32") * 0.1
    sf.write(tmp_path / "clean.wav", clean, 48000, subtype="FLOAT")
    sf.write(tmp_path / "noise.wav", noise, 48000, subtype="FLOAT")
    (step,) = catalog.plan("denoise", "mild")
    merged = engine.keep_residue(
        step, {"clean": tmp_path / "clean.wav", "noise": tmp_path / "noise.wav"}, tmp_path / "kept"
    )
    kept, _ = sf.read(merged["clean"], dtype="float32")
    rest, _ = sf.read(merged["noise"], dtype="float32")
    assert np.allclose(kept, clean + 0.5 * noise, atol=1e-6)
    assert np.allclose(kept + rest, clean + noise, atol=1e-6)


def test_errors_are_classified_for_people():
    assert engine.classify_error(OSError(errno.ENOSPC, "No space left on device"))[0] == "disk"
    assert engine.classify_error(paths.NoSpace("x"))[0] == "disk"
    assert engine.classify_error(SystemExit(1))[0] == "model"
    assert engine.classify_error(RuntimeError("CUDA out of memory. Tried to allocate"))[0] == "oom"
    assert engine.classify_error(media.MediaError("bad file")) == ("input", "bad file")


def test_out_of_memory_halves_the_chunk_until_the_floor():
    instance = types.SimpleNamespace(
        model_data_cfgdict=types.SimpleNamespace(inference=types.SimpleNamespace(dim_t=256)),
        override_model_segment_size=False,
        segment_size=256,
    )
    sizes = []
    while engine._shrink(instance):
        sizes.append(instance.segment_size)
    assert sizes == [128, 64]
    assert instance.override_model_segment_size is True
    assert engine._shrink(types.SimpleNamespace()) is False


def test_the_gpu_limit_follows_free_memory_down_to_the_floor(monkeypatch):
    import torch

    gib = 1 << 30
    limits = []
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "empty_cache", lambda: None)
    monkeypatch.setattr(torch.cuda, "memory_reserved", lambda: gib)
    monkeypatch.setattr(torch.cuda, "set_per_process_memory_fraction", limits.append)
    for free in (15, 3, 0):
        monkeypatch.setattr(torch.cuda, "mem_get_info", lambda free=free: (free * gib, 16 * gib))
        engine._limit_gpu(engine.GPU_FLOOR)
    engine._limit_gpu(None)
    assert limits == [1.0, 4 / 16, 2 / 16, 1.0]


def test_a_song_too_big_for_the_free_memory_is_refused(monkeypatch):
    kit = catalog.plan("drums", "best")
    assert engine.work_memory(kit, 3600) > 4 * engine.work_memory(kit, 240)
    for streamed in (catalog.plan("band6", "best"), catalog.plan("band4", "fast")):
        assert engine.work_memory(streamed, 3600) == engine.MODEL_MEMORY
    monkeypatch.setattr(paths, "free_memory", lambda: 2 << 30)
    paths.require_memory(1 << 30, "Separating this song")
    with pytest.raises(paths.NoMemory) as refused:
        paths.require_memory(engine.work_memory(kit, 3600), "Separating this song")
    kind, message = engine.classify_error(refused.value)
    assert kind == "memory"
    assert "only 2.1 GB is left. Close some apps" in message
    assert engine.classify_error(MemoryError())[0] == "memory"


@pytest.mark.skipif(sys.platform != "win32", reason="reads the Windows memory counters")
def test_free_memory_is_a_plausible_amount():
    assert 1 << 20 < paths.free_memory() < 1 << 44


def test_a_reused_shrunk_model_keeps_its_note(tmp_path, monkeypatch):
    model = catalog.Model("tiny", "Tiny", "me", "roformer", (), {"vocals": "vocals"}, "MIT", "https://x")
    separator = types.SimpleNamespace(
        model_instance=types.SimpleNamespace(override_model_segment_size=True),
        separate=lambda source: ["in_(Vocals)_tiny.wav"],
    )
    runner = engine.Runner.__new__(engine.Runner)
    runner.notes = []
    monkeypatch.setattr(runner, "_load", lambda model, out: separator)
    assert runner._run_model(model, tmp_path / "in.wav", tmp_path, lambda n: None) == {
        "vocals": tmp_path / "in_(Vocals)_tiny.wav"
    }
    assert runner.notes == [engine.SHORTER_CHUNKS]


def test_load_applies_the_catalog_overlap_and_residual(tmp_path, monkeypatch):
    import torch

    class Separator:
        model_filename = model_instance = None

        def __init__(self, **options):
            pass

        def load_model(self, name):
            assert self.model_instance is None
            self.model_filename = name
            self.model_instance = types.SimpleNamespace(overlap=4, model_run=torch.nn.Identity())

    monkeypatch.setattr(engine, "_separator_class", lambda: Separator)
    runner = engine.Runner.__new__(engine.Runner)
    runner.device, runner.separator = {"kind": "cpu"}, None
    deux = runner._load(catalog.MODELS["deux"], tmp_path).model_instance
    assert (deux.overlap, deux.residual) == (4, "instrumental")
    ft1 = runner._load(catalog.MODELS["anvuew-ft1"], tmp_path).model_instance
    assert (ft1.overlap, ft1.residual) == (2, "")


def test_a_network_adopts_the_weights_a_copy_would_give_it():
    import torch
    from torch import nn

    def network():
        return nn.Sequential(nn.Linear(4, 3), nn.Conv1d(3, 2, 2), nn.LayerNorm(2))

    weights = network().state_dict()
    weights["0.weight"] = weights["0.weight"].half().T.contiguous().T
    copied = network()
    copied.load_state_dict(weights)
    reset, seed = nn.Linear.reset_parameters, torch.get_rng_state()
    with engine._adopted_weights():
        adopted = network()
        with pytest.raises(RuntimeError, match="Missing key"):
            adopted.load_state_dict({})
        adopted.load_state_dict(weights)
    assert torch.equal(torch.get_rng_state(), seed)
    assert nn.Linear.reset_parameters is reset
    assert adopted[1].weight.data_ptr() == weights["1.weight"].data_ptr()
    for own, other in zip(adopted.parameters(), copied.parameters(), strict=True):
        assert (own.dtype, own.stride(), own.requires_grad) == (other.dtype, other.stride(), True)
        assert torch.equal(own, other)


def test_every_phase_change_is_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(engine.time, "monotonic", lambda: 5.0)
    emit = engine._emitter(types.SimpleNamespace(put=sent.append), "job")
    for phase in ("decode", "decode", "separate", "encode"):
        emit(phase=phase, phase_fraction=0.5)
    assert [event["phase"] for event in sent] == ["decode", "separate", "encode"]
