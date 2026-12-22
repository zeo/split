import errno
import types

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
    import numpy as np

    class Separator:
        def __init__(self, **options):
            pass

        def load_model(self, name):
            waves = {"Vocals": np.full((2, 4), 0.25), "Instrumental": np.zeros((2, 4))}
            self.model_instance = types.SimpleNamespace(overlap=4, demix=lambda mix, **options: dict(waves))

    monkeypatch.setattr(engine, "_separator_class", lambda: Separator)
    runner = engine.Runner.__new__(engine.Runner)
    runner.device, runner.separator = {"kind": "cpu"}, None
    mix = np.ones((2, 4))
    stems = runner._load(catalog.MODELS["deux"], tmp_path).model_instance.demix(
        mix=mix, override_model_segment_size=False
    )
    assert np.array_equal(stems["Vocals"] + stems["Instrumental"], mix)
    assert runner._load(catalog.MODELS["deux"], tmp_path).model_instance.overlap == 4
    ft1 = runner._load(catalog.MODELS["anvuew-ft1"], tmp_path).model_instance
    assert ft1.overlap == 2 and not ft1.demix(mix=mix)["Instrumental"].any()


def test_every_phase_change_is_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(engine.time, "monotonic", lambda: 5.0)
    emit = engine._emitter(types.SimpleNamespace(put=sent.append), "job")
    for phase in ("decode", "decode", "separate", "encode"):
        emit(phase=phase, phase_fraction=0.5)
    assert [event["phase"] for event in sent] == ["decode", "separate", "encode"]
