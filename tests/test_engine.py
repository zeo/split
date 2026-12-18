import json
import logging
import shutil

import numpy as np
import pytest
import soundfile as sf

from split import cli, engine
from split.catalog import MODELS, Step

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def fake_runner(monkeypatch):
    """A Runner whose models split their input into equal shares, so every output sums to the input."""
    runner = engine.Runner.__new__(engine.Runner)
    runner.device = {"kind": "cpu", "name": "CPU", "memory": 0, "note": ""}
    runner.separator = None
    runner.notes = []

    def run_model(model, source, out, report):
        out.mkdir(parents=True, exist_ok=True)
        data, rate = sf.read(source, dtype="float32", always_2d=True)
        stems = list(dict.fromkeys(model.stems.values()))
        produced = {}
        for stem in stems:
            produced[stem] = out / f"{stem}.wav"
            sf.write(produced[stem], data / len(stems), rate, subtype="FLOAT")
        report(1.0)
        return produced

    monkeypatch.setattr(runner, "_run_model", run_model)
    monkeypatch.setattr(runner, "_ensure_weights", lambda model, report: None)
    return runner


def song(path, amplitude=0.5, rate=48000, channels=1, seconds=1.0, subtype="PCM_16"):
    t = np.arange(int(rate * seconds)) / rate
    wave = amplitude * np.sin(2 * np.pi * 220 * t) * np.linspace(0.2, 1.0, t.size)
    data = np.stack([wave] * channels, axis=1) if channels > 1 else wave
    sf.write(path, data, rate, subtype=subtype)
    return path


def separate(runner, tmp_path, source, task, tier, stems, **extra):
    job_dir = tmp_path / "job"
    job_dir.mkdir(exist_ok=True)
    events = []
    request = {
        "job_dir": str(job_dir),
        "source": str(source),
        "task": task,
        "tier": tier,
        "stems": stems,
        "format": "wav",
        **extra,
    }
    return job_dir, runner.separate(request, lambda **event: events.append(event)), events


def total(job_dir, names):
    return sum(sf.read(job_dir / name, dtype="float64", always_2d=True)[0] for name in names)


@needs_ffmpeg
def test_stems_sum_to_the_original_at_the_source_shape(monkeypatch, tmp_path):
    runner = fake_runner(monkeypatch)
    source = song(tmp_path / "in.wav")
    stems = ["vocals", "drums", "bass", "other"]
    job_dir, result, _ = separate(runner, tmp_path, source, "band4", "best", stems)

    assert set(result["outputs"]) == set(stems)
    assert not (job_dir / "work").exists()
    assert (job_dir / "peaks" / "original.json").is_file()
    for name in result["outputs"].values():
        info = sf.info(job_dir / name)
        assert (info.samplerate, info.channels) == (48000, 1)
        assert (job_dir / "peaks" / f"{name.split('.')[0]}.json").is_file()
    original, _ = sf.read(job_dir / result["original"], dtype="float64", always_2d=True)
    assert np.abs(total(job_dir, result["outputs"].values()) - original).max() < 1e-4


@needs_ffmpeg
def test_cli_exports_audio_without_rendering_waveforms(monkeypatch, tmp_path, capsys):
    runner = fake_runner(monkeypatch)
    monkeypatch.setattr(engine, "Runner", lambda: runner)
    monkeypatch.setattr(engine.media, "write_peaks", lambda *_: pytest.fail("unused CLI waveform"))
    source = song(tmp_path / "in.wav")
    out = tmp_path / "out"

    assert cli.main(["separate", str(source), "-o", str(out), "--stems", "vocals", "--json"]) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    target = out / "in - vocals.wav"
    assert events[-2]["detail"] == "Wrote vocals"
    assert events[-1] == {"file": str(source), "outputs": {"vocals": str(target)}}
    assert list(out.iterdir()) == [target]


@needs_ffmpeg
def test_chained_steps_fold_into_the_wanted_stems(monkeypatch, tmp_path):
    runner = fake_runner(monkeypatch)
    source = song(tmp_path / "in.wav", channels=2, rate=44100)
    stems = ["kick", "snare", "toms", "hihat", "cymbals"]
    job_dir, result, _ = separate(runner, tmp_path, source, "drums", "best", stems)

    drums, _ = sf.read(source, dtype="float64", always_2d=True)
    # the sw step splits six ways and only its drums share feeds the kit model
    expected = drums / len(dict.fromkeys(MODELS["sw"].stems.values()))
    assert np.abs(total(job_dir, result["outputs"].values()) - expected).max() < 1e-3


@needs_ffmpeg
def test_a_subset_of_stems_is_written_alone(monkeypatch, tmp_path):
    runner = fake_runner(monkeypatch)
    source = song(tmp_path / "in.wav")
    job_dir, result, _ = separate(runner, tmp_path, source, "vocals", "best", ["vocals"])

    assert list(result["outputs"]) == ["vocals"]
    assert not (job_dir / "instrumental.wav").exists()


@needs_ffmpeg
@pytest.mark.parametrize(
    ("wanted", "lead_back", "expected"),
    [
        (["vocals"], False, [{"vocals"}]),
        (["instrumental", "vocals"], False, [{"vocals", "instrumental"}]),
        (["lead"], True, [{"vocals"}, {"lead"}]),
        (["instrumental", "back"], True, [{"vocals", "instrumental"}, {"backing"}]),
    ],
)
def test_ultra_blends_only_exports_and_later_inputs(monkeypatch, tmp_path, wanted, lead_back, expected):
    runner = fake_runner(monkeypatch)
    combine = runner._combine
    blends = []

    def track(step, results, out):
        merged = combine(step, results, out)
        blends.append(set(merged))
        return merged

    monkeypatch.setattr(runner, "_combine", track)
    source = song(tmp_path / "in.wav", seconds=0.25)
    _, result, _ = separate(runner, tmp_path, source, "vocals", "ultra", wanted, lead_back=lead_back)
    assert list(result["outputs"]) == wanted
    assert blends == expected


@needs_ffmpeg
def test_ultra_retires_model_files_before_the_next_step_and_encoding(monkeypatch, tmp_path):
    runner = fake_runner(monkeypatch)
    run, scan = runner._run_model, engine.media.waveform_gain
    folders = []
    # A model may also return an absolute path outside its scratch folder.
    external = song(tmp_path / "external.wav", channels=2, rate=44100, seconds=0.25)

    def model(info, source, out, report):
        if len(folders) == 3:
            assert source.is_file() and all(not folder.exists() for folder in folders)
        result = run(info, source, out, report)
        if not folders:
            result["instrumental"] = external
        folders.append(out)
        return result

    def before_encode(inputs):
        assert len(folders) == 6 and all(not folder.exists() for folder in folders)
        assert all(wav.is_file() for wav in inputs.values())
        return scan(inputs)

    monkeypatch.setattr(runner, "_run_model", model)
    monkeypatch.setattr(engine.media, "waveform_gain", before_encode)
    stems = ["instrumental", "lead", "back"]
    song_in = song(tmp_path / "in.wav", channels=2, rate=44100, seconds=0.25)
    folder, result, _ = separate(runner, tmp_path, song_in, "vocals", "ultra", stems, lead_back=True)
    assert list(result["outputs"]) == stems
    assert external.is_file() and not (folder / "work").exists()


@needs_ffmpeg
@pytest.mark.parametrize(
    ("task", "options"), [("vocals", {"lead_back": True}), ("dereverb", {"isolate": True})]
)
def test_instrumental_only_stops_before_processing_the_vocals(monkeypatch, tmp_path, task, options):
    runner = fake_runner(monkeypatch)
    models = []
    monkeypatch.setattr(runner, "_ensure_weights", lambda model, report: models.append(model.id))
    source = song(tmp_path / "in.wav", seconds=0.1, rate=44100)
    folder, result, events = separate(runner, tmp_path, source, task, "best", ["instrumental"], **options)
    assert models == ["leap-xe-voc"]
    assert result["outputs"] == {"instrumental": "instrumental.wav"}
    assert events[-1]["detail"] == "Wrote instrumental"
    original, _ = sf.read(folder / result["original"])
    backing, _ = sf.read(folder / result["outputs"]["instrumental"])
    np.testing.assert_allclose(backing, original / 2, atol=2e-7)


@needs_ffmpeg
def test_a_loud_original_is_trimmed_with_a_subset_of_stems(monkeypatch, tmp_path):
    runner = fake_runner(monkeypatch)
    source = song(tmp_path / "in.wav", amplitude=1.3, channels=2, subtype="FLOAT")
    job_dir, result, _ = separate(runner, tmp_path, source, "vocals", "best", ["vocals"])

    original, _ = sf.read(job_dir / result["original"], dtype="float64", always_2d=True)
    vocals, _ = sf.read(job_dir / result["outputs"]["vocals"], dtype="float64", always_2d=True)
    assert np.abs(original).max() < 1.0
    assert result["trim_db"] < 0
    # the trim is shared, so the stem still sits at its share of the original
    assert np.abs(vocals * 2 - original).max() < 1e-3


@needs_ffmpeg
def test_mp3_jobs_keep_lossless_stems_at_the_same_trim(monkeypatch, tmp_path):
    runner = fake_runner(monkeypatch)
    source = song(tmp_path / "in.wav", amplitude=1.3, channels=2, rate=44100, subtype="FLOAT")
    job_dir, result, _ = separate(runner, tmp_path, source, "vocals", "best", ["vocals"], format="mp3")

    assert result["outputs"] == {"vocals": "vocals.mp3"}
    flac, _ = sf.read(job_dir / "lossless" / "vocals.flac", dtype="float64", always_2d=True)
    original, _ = sf.read(job_dir / result["original"], dtype="float64", always_2d=True)
    assert sf.info(job_dir / "lossless" / "vocals.flac").subtype == "PCM_24"
    assert np.abs(flac * 2 - original).max() < 1e-3
    # the cli keeps only the outputs, so it skips the copies
    (tmp_path / "cli").mkdir()
    cli_dir, _, _ = separate(
        runner, tmp_path / "cli", source, "vocals", "best", ["vocals"], format="mp3", lossless=False
    )
    assert not (cli_dir / "lossless").exists()


def write_members(tmp_path, waves):
    results = []
    for index, wave in enumerate(waves):
        path = tmp_path / f"member{index}.wav"
        sf.write(path, wave, 44100, subtype="FLOAT")
        results.append({"vocals": path})
    return results


@pytest.mark.parametrize(
    ("frames", "keep", "channels"), [((27, 21), 0.5, 1), ((16, 25), 0.2, 1), ((21, 27), 0.5, 2)]
)
@pytest.mark.parametrize("needed", [None, {"clean"}, {"noise"}])
def test_residue_stops_at_shorter_stem_and_broadcasts_mono(
    tmp_path, monkeypatch, frames, keep, channels, needed
):
    rng = np.random.default_rng(42)
    clean = rng.standard_normal((frames[0], channels)).astype("float32")
    noise = rng.standard_normal((frames[1], 2)).astype("float32")
    stems = {"clean": tmp_path / "clean.wav", "noise": tmp_path / "noise.wav"}
    sf.write(stems["clean"], clean, 44100, subtype="FLOAT")
    sf.write(stems["noise"], noise, 48000, subtype="FLOAT")
    step = Step(("denoise",), {"clean": "clean", "noise": "noise"}, keep=keep)
    monkeypatch.setattr(engine, "AVERAGE_FRAMES", 8)
    read = sf.SoundFile.read
    widths = []
    buffers = {}

    def track(self, frames=-1, **kwargs):
        widths.append(frames)
        block = kwargs["out"]
        assert block is buffers.setdefault(self.name, block)
        return read(self, frames, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sf.SoundFile, "read", track)
        result = engine.keep_residue(step, stems, tmp_path / "kept", needed)
    assert widths and all(0 < width <= 8 for width in widths)
    n = min(frames)
    for name, expected in (("clean", clean[:n] + keep * noise[:n]), ("noise", (1 - keep) * noise[:n])):
        if needed is not None and name not in needed:
            assert not (tmp_path / "kept" / f"{name}.wav").exists()
            continue
        actual, rate = sf.read(result[name], dtype="float32", always_2d=True)
        assert rate == 44100 and actual.shape == expected.shape
        assert actual.tobytes() == expected.tobytes()


def test_residue_keeps_the_same_nan_payload_as_a_separate_sum(tmp_path):
    stems = {"clean": tmp_path / "clean.wav", "noise": tmp_path / "noise.wav"}
    clean = np.array([0x7FC00001], dtype="uint32").view("float32")
    noise = np.array([0xFFC00002], dtype="uint32").view("float32")
    sf.write(stems["clean"], clean, 44100, subtype="FLOAT")
    sf.write(stems["noise"], noise, 44100, subtype="FLOAT")
    step = Step(("denoise",), {"clean": "clean", "noise": "noise"}, keep=0.5)
    result = engine.keep_residue(step, stems, tmp_path / "kept")
    actual, _ = sf.read(result["clean"], dtype="float32")
    assert actual.tobytes() == (clean + 0.5 * noise).tobytes()


def test_residue_interrupted_read_preserves_inputs_and_previous_outputs(tmp_path, monkeypatch):
    stems = {"clean": tmp_path / "clean.wav", "noise": tmp_path / "noise.wav"}
    out = tmp_path / "kept"
    out.mkdir()
    for path in stems.values():
        sf.write(path, np.ones((13, 2)), 44100, subtype="FLOAT")
        (out / path.name).write_bytes(b"previous")
    before = {name: path.read_bytes() for name, path in stems.items()}
    monkeypatch.setattr(engine, "AVERAGE_FRAMES", 8)
    read = sf.SoundFile.read

    def interrupt(self, *args, **kwargs):
        if self.tell() == 8:
            raise InterruptedError("second block interrupted")
        return read(self, *args, **kwargs)

    monkeypatch.setattr(sf.SoundFile, "read", interrupt)
    step = Step(("denoise",), {"clean": "clean", "noise": "noise"}, keep=0.5)
    with pytest.raises(InterruptedError, match="second block"):
        engine.keep_residue(step, stems, out)
    assert {name: path.read_bytes() for name, path in stems.items()} == before
    assert {p.name: p.read_bytes() for p in out.iterdir()} == {
        "clean.wav": b"previous",
        "noise.wav": b"previous",
    }


@pytest.mark.parametrize("needed", [None, {"clean"}, {"noise"}])
def test_residue_write_failure_does_not_publish_partial_stems(tmp_path, monkeypatch, needed):
    stems = {"clean": tmp_path / "clean.wav", "noise": tmp_path / "noise.wav"}
    for path in stems.values():
        sf.write(path, np.zeros(13), 44100, subtype="FLOAT")
    step = Step(("denoise",), {"clean": "clean", "noise": "noise"}, keep=0.5)
    monkeypatch.setattr(engine, "AVERAGE_FRAMES", 8)
    write = sf.SoundFile.write

    def fail_on_tail(self, data):
        if len(data) < 8:
            raise OSError("second block failed")
        return write(self, data)

    monkeypatch.setattr(sf.SoundFile, "write", fail_on_tail)
    out = tmp_path / "kept"
    with pytest.raises(OSError, match="second block"):
        engine.keep_residue(step, stems, out, needed)
    assert not list(out.iterdir())


@needs_ffmpeg
@pytest.mark.parametrize(
    ("wanted", "isolate", "expected"),
    [(["clean"], False, [{"clean"}]), (["noise"], True, [{"noise"}]), (["instrumental"], True, [])],
)
def test_mild_only_writes_adjusted_stems_that_will_be_used(monkeypatch, tmp_path, wanted, isolate, expected):
    runner = fake_runner(monkeypatch)
    source = song(tmp_path / "in.wav", seconds=0.1)
    adjust = engine.keep_residue
    written = []

    def watch(step, merged, out, needed):
        assert {"clean", "noise"} <= merged.keys()
        result = adjust(step, merged, out, needed)
        written.append({path.stem for path in out.glob("*.wav")})
        return result

    monkeypatch.setattr(engine, "keep_residue", watch)
    _, result, _ = separate(runner, tmp_path, source, "denoise", "mild", wanted, isolate=isolate)
    assert written == expected
    assert list(result["outputs"]) == wanted


@needs_ffmpeg
def test_mild_keeps_adjusted_input_for_later_step(monkeypatch, tmp_path):
    runner = fake_runner(monkeypatch)
    source = song(tmp_path / "in.wav", rate=44100, seconds=0.1)
    steps = (
        Step(("denoise",), {"clean": "clean", "noise": "noise"}, keep=0.5),
        Step(("denoise",), {"clean": "next"}, input="noise"),
    )
    monkeypatch.setattr(engine, "plan", lambda *args: steps)
    folder, result, _ = separate(runner, tmp_path, source, "denoise", "mild", ["next"])
    original, _ = sf.read(folder / result["original"])
    following, _ = sf.read(folder / result["outputs"]["next"])
    # The fake model halves its input. Mild returns half the residual, then the next model halves it.
    np.testing.assert_allclose(following, original / 8, atol=2e-7)


def test_balanced_ensemble_is_the_sample_average(tmp_path):
    rng = np.random.default_rng(1)
    waves = [rng.uniform(-0.5, 0.5, (4410, 2)).astype(np.float32) for _ in range(3)]
    step = Step(("a", "b", "c"), {"vocals": "vocals"}, algorithm="avg_wave")
    merged = engine.Runner._combine(None, step, write_members(tmp_path, waves), tmp_path / "out")

    combined, rate = sf.read(merged["vocals"], dtype="float32", always_2d=True)
    assert rate == 44100
    assert combined.shape == waves[0].shape
    assert np.abs(combined - np.mean(waves, axis=0)).max() < 1e-5


@pytest.mark.parametrize("channels", [1, 2])
def test_balanced_ensemble_streams_the_same_samples_across_unequal_tails(tmp_path, monkeypatch, channels):
    from audio_separator.separator.ensembler import Ensembler

    rng = np.random.default_rng(2)
    sizes = (engine.AVERAGE_FRAMES, 11, 2 * engine.AVERAGE_FRAMES + 7)
    waves = [rng.uniform(-1, 1, (n, channels)).astype(np.float32) for n in sizes]
    step = Step(("a", "b", "c"), {"vocals": "vocals"})
    whole = Ensembler(logging.getLogger("test")).ensemble([np.ascontiguousarray(w.T) for w in waves])
    read = sf.SoundFile.read
    widths = []

    def track(self, frames=-1, *args, **kwargs):
        if kwargs.get("out") is not None:
            widths.append(frames)
        return read(self, frames, *args, **kwargs)

    monkeypatch.setattr(sf.SoundFile, "read", track)
    merged = engine.Runner._combine(None, step, write_members(tmp_path, waves), tmp_path / "out")
    actual, rate = sf.read(merged["vocals"], dtype="float32", always_2d=True)
    assert rate == 44100
    assert max(widths) <= engine.AVERAGE_FRAMES
    assert actual.tobytes() == whole.T.astype(np.float32).tobytes()


@pytest.mark.parametrize("channels", [1, 2])
def test_average_reuses_one_buffer_per_track_and_consumes_borrowed_output(tmp_path, monkeypatch, channels):
    monkeypatch.setattr(engine, "AVERAGE_FRAMES", 8)
    rng = np.random.default_rng(42)
    inputs = [rng.standard_normal((n, channels), dtype=np.float32) for n in (19, 8, 3, 0)]
    members = write_members(tmp_path, inputs)
    buffers = {}
    widths = []
    read = sf.SoundFile.read

    def observe(track, frames, *, out):
        assert out is buffers.setdefault(track.name, out)
        return read(track, frames, out=out)

    class Borrow:
        def ensemble(self, waves):
            start = 8 * len(widths)
            widths.append([wave.shape[1] for wave in waves])
            for wave, data in zip(waves, inputs, strict=True):
                assert wave.tobytes() == data[start : start + 8].T.tobytes()
            return waves[0]

    dest = tmp_path / "out.wav"
    with monkeypatch.context() as patch:
        patch.setattr(sf.SoundFile, "read", observe)
        engine._average_stem([m["vocals"] for m in members], dest, Borrow())
    assert widths == [[8, 8, 3, 0], [8, 0, 0, 0], [3, 0, 0, 0], [0, 0, 0, 0]]
    assert sorted(map(len, buffers.values())) == [0, 3, 8, 8]
    actual, _ = sf.read(dest, dtype="float32", always_2d=True)
    assert actual.tobytes() == inputs[0].tobytes()


@pytest.mark.parametrize("channels", [1, 2])
def test_equal_average_keeps_float32_rounding_and_nan_payloads(tmp_path, monkeypatch, channels):
    from audio_separator.separator.ensembler import Ensembler

    monkeypatch.setattr(engine, "AVERAGE_FRAMES", 8)
    rng = np.random.default_rng(42)
    # Include subnormal floats and both signs of zero alongside normal values.
    waves = [rng.integers(0, 0x7F800000, (n, channels), dtype=np.uint32) for n in (19, 13, 3, 0)]
    waves[0][0] = 0x80000000
    waves[0][1] = 0x80000001
    waves[0][10] = 0x7FC01234
    waves[1][10] = 0x7FC05678
    members = write_members(tmp_path, [wave.view(np.float32) for wave in waves])
    paths = [m["vocals"] for m in members]
    ensembler = Ensembler(logging.getLogger("test"), algorithm="avg_wave")
    expected = tmp_path / "expected.wav"
    engine._average_stem(paths, expected, ensembler)

    fallback = []
    original = Ensembler.ensemble

    def trace(self, parts):
        fallback.append(tuple(part.shape[1] for part in parts))
        return original(self, parts)

    monkeypatch.setattr(Ensembler, "ensemble", trace)
    step = Step(("a", "b", "c", "d"), {"vocals": "vocals"})
    actual = engine.Runner._combine(None, step, members, tmp_path / "actual")["vocals"]
    assert fallback == [(8, 5, 0, 0)]
    a, _ = sf.read(actual, dtype="float32", always_2d=True)
    b, _ = sf.read(expected, dtype="float32", always_2d=True)
    assert a.tobytes() == b.tobytes()


def test_failed_balanced_blend_does_not_replace_a_complete_stem(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "AVERAGE_FRAMES", 8)
    read = sf.SoundFile.read

    def fail_on_tail(self, frames=-1, *args, **kwargs):
        if kwargs.get("out") is not None and self.tell() == 8:
            raise OSError("second block failed")
        return read(self, frames, *args, **kwargs)

    monkeypatch.setattr(sf.SoundFile, "read", fail_on_tail)
    out = tmp_path / "out"
    out.mkdir()
    dest = out / "vocals.wav"
    dest.write_bytes(b"previous")
    members = write_members(tmp_path, [np.zeros((11, 2), np.float32)] * 2)
    with pytest.raises(OSError, match="second block"):
        engine.Runner._combine(None, Step(("a", "b"), {"vocals": "vocals"}), members, out)
    assert list(out.iterdir()) == [dest]
    assert dest.read_bytes() == b"previous"


@pytest.mark.parametrize("algorithm", ["uvr_min_spec", "uvr_max_spec"])
@pytest.mark.parametrize(
    ("channels", "frames", "bounded"),
    [
        (2, 24575, False),
        (2, 24576, True),
        (2, 24577, True),
        (2, 24593, True),
        (2, 25600, True),
        (2, 8192, False),
        (1, 24593, False),
        (4, 24593, False),
    ],
)
def test_spectral_stereo_matches_whole_track_at_seams(
    tmp_path, monkeypatch, algorithm, channels, frames, bounded
):
    from audio_separator.separator.ensembler import Ensembler

    size = 8 * engine.SPECTRAL_HOP
    monkeypatch.setattr(engine, "SPECTRAL_FRAMES", size)
    monkeypatch.setattr(engine, "SPECTRAL_MIN_FRAMES", 3 * size)
    rng = np.random.default_rng(42)
    lengths = (frames, min(frames, size + 27), 11)
    waves = [rng.uniform(-1, 1, (n, channels)).astype(np.float32) for n in lengths]
    if frames > size:
        waves[0][size - 1 : size + 2] = [[0.0], [1.0], [-1.0]]
    step = Step(("a", "b", "c"), {"vocals": "vocals"}, algorithm=algorithm)
    original = Ensembler(logging.getLogger("test"), algorithm=algorithm)
    expected = original.ensemble([np.ascontiguousarray(w.T) for w in waves])
    widths = []
    read = sf.SoundFile.read

    def track(self, frames=-1, *args, **kwargs):
        widths.append(frames)
        return read(self, frames, *args, **kwargs)

    members = write_members(tmp_path, waves)
    with monkeypatch.context() as patch:
        patch.setattr(sf.SoundFile, "read", track)
        merged = engine.Runner._combine(None, step, members, tmp_path / "out")
    assert widths
    if bounded:
        assert all(0 < width <= size + 2 * engine.SPECTRAL_HOP for width in widths)
    else:
        assert len(widths) == len(waves)
    actual, rate = sf.read(merged["vocals"], dtype="float32", always_2d=True)
    assert rate == 44100
    assert actual.shape == expected.T.shape
    assert actual.tobytes() == expected.T.tobytes()


@pytest.mark.parametrize(("frames", "sizes"), [(34, [16, 18]), (39, [16, 16, 7])])
def test_spectral_writes_contiguous_blocks_without_retaining_channels(tmp_path, monkeypatch, frames, sizes):
    import weakref

    monkeypatch.setattr(engine, "SPECTRAL_HOP", 2)
    monkeypatch.setattr(engine, "SPECTRAL_FRAMES", 16)
    monkeypatch.setattr(engine, "SPECTRAL_MIN_FRAMES", 32)
    samples = np.random.default_rng(42).standard_normal((frames, 2), dtype=np.float32)
    members = write_members(tmp_path, [samples, samples[:11]])
    channels = []
    writes = []

    class Copy:
        def ensemble(self, waves):
            channel = waves[0].copy()
            channels.append(weakref.ref(channel))
            return channel

    write = sf.SoundFile.write

    def observe(track, block):
        assert block.flags.c_contiguous
        assert all(ref() is None for ref in channels)
        writes.append(len(block))
        write(track, block)

    monkeypatch.setattr(sf.SoundFile, "write", observe)
    dest = tmp_path / "out.wav"
    assert engine._spectral_stereo([member["vocals"] for member in members], dest, Copy())
    actual, rate = sf.read(dest, dtype="float32")
    assert len(channels) == 2 * len(sizes) and writes == sizes
    assert rate == 44100 and actual.tobytes() == samples.tobytes()


@pytest.mark.parametrize("algorithm", ["uvr_min_spec", "uvr_max_spec"])
def test_spectral_blend_discards_partial_output_on_failure(tmp_path, monkeypatch, algorithm):
    size = 8 * engine.SPECTRAL_HOP
    monkeypatch.setattr(engine, "SPECTRAL_FRAMES", size)
    monkeypatch.setattr(engine, "SPECTRAL_MIN_FRAMES", 3 * size)
    write = sf.SoundFile.write

    def fail_on_second(self, data):
        if self.frames:
            raise OSError("second block failed")
        write(self, data)

    out = tmp_path / "out"
    out.mkdir()
    dest = out / "vocals.wav"
    dest.write_bytes(b"previous")
    members = write_members(tmp_path, [np.zeros((3 * size, 2), np.float32)] * 2)
    monkeypatch.setattr(sf.SoundFile, "write", fail_on_second)
    step = Step(("a", "b"), {"vocals": "vocals"}, algorithm=algorithm)
    with pytest.raises(OSError, match="second block"):
        engine.Runner._combine(None, step, members, out)
    assert list(out.iterdir()) == [dest]
    assert dest.read_bytes() == b"previous"


@pytest.mark.parametrize(("frames", "channels"), [(19, 1), (0, 2), (8, 2), (9, 2), (19, 2), (24, 4)])
def test_whole_track_transposes_in_bounded_blocks(tmp_path, monkeypatch, frames, channels):
    monkeypatch.setattr(engine, "AVERAGE_FRAMES", 8)
    data = np.random.default_rng(42).standard_normal((frames, channels), dtype=np.float32)
    path = tmp_path / "input.wav"
    sf.write(path, data, 44100, subtype="FLOAT")
    read = sf.SoundFile.buffer_read_into
    seen = []

    def observe(track, block, dtype):
        seen.append((block.ctypes.data, len(block)))
        return read(track, block, dtype)

    monkeypatch.setattr(sf.SoundFile, "buffer_read_into", observe)
    with sf.SoundFile(path) as track:
        actual = engine._channel_first(track)
    assert actual.flags.c_contiguous
    assert actual.shape == (channels, frames)
    assert actual.tobytes() == data.T.tobytes()
    if channels > 1 and frames > 8:
        assert len({address for address, _ in seen}) == 1
        assert [size for _, size in seen] == [min(8, frames - start) for start in range(0, frames, 8)]


@pytest.mark.parametrize("cut", [0, 11])
def test_whole_track_does_not_blend_an_unread_tail(tmp_path, monkeypatch, cut):
    monkeypatch.setattr(engine, "AVERAGE_FRAMES", 8)
    data = np.arange(38, dtype="float32").reshape(19, 2)
    path = tmp_path / "input.wav"
    sf.write(path, data, 44100, subtype="FLOAT")
    read = sf.SoundFile.buffer_read_into

    def stop_short(track, block, dtype):
        return read(track, block[: cut - track.tell()], dtype)

    monkeypatch.setattr(sf.SoundFile, "buffer_read_into", stop_short)
    with sf.SoundFile(path) as track:
        actual = engine._channel_first(track)
    assert actual.flags.c_contiguous
    assert actual.flags.owndata
    assert actual.tobytes() == data[:cut].T.tobytes()


def test_whole_stem_drops_blend_inputs_before_writing(tmp_path, monkeypatch):
    import gc
    import weakref

    sources = [tmp_path / "a.wav", tmp_path / "b.wav"]
    for i, path in enumerate(sources):
        sf.write(path, np.full((19 - i, 2), 0.25), 44100 + i, subtype="FLOAT")
    refs = []

    class Copy:
        def ensemble(self, waves):
            refs.extend(weakref.ref(wave) for wave in waves)
            return waves[0].copy()

    write = sf.write

    def observe(path, data, rate, **kwargs):
        gc.collect()
        assert len(refs) == 2 and all(ref() is None for ref in refs)
        write(path, data, rate, **kwargs)

    monkeypatch.setattr(sf, "write", observe)
    dest = tmp_path / "out.wav"
    engine._whole_stem(iter(sources), dest, Copy())
    actual, rate = sf.read(dest)
    assert rate == 44101 and actual.shape == (19, 2)
    assert np.all(actual == 0.25)


def test_clear_ensemble_keeps_less_energy_than_deep(tmp_path):
    t = np.arange(44100 * 2) / 44100
    rng = np.random.default_rng(2)
    voices = [np.sin(2 * np.pi * f * t) * 0.3 + rng.normal(0, 0.05, t.size) for f in (220, 330, 440)]
    waves = [np.stack([voice] * 2, axis=1).astype(np.float32) for voice in voices]
    energy = {}
    for algorithm in ("uvr_min_spec", "uvr_max_spec"):
        step = Step(("a", "b", "c"), {"vocals": "vocals"}, algorithm=algorithm)
        merged = engine.Runner._combine(None, step, write_members(tmp_path, waves), tmp_path / algorithm)
        combined, _ = sf.read(merged["vocals"], dtype="float64", always_2d=True)
        energy[algorithm] = float(np.sum(combined**2))
    assert energy["uvr_min_spec"] < energy["uvr_max_spec"]


def test_single_member_is_passed_through(tmp_path):
    step = Step(("a",), {"vocals": "vocals"})
    results = write_members(tmp_path, [np.zeros((10, 2), np.float32)])
    assert engine.Runner._combine(None, step, results, tmp_path / "out") is results[0]


def test_loading_trusts_the_fetched_files_and_never_downloads(tmp_path):
    separator_class = engine._separator_class()
    separator = separator_class.__new__(separator_class)
    separator.model_file_dir = str(tmp_path)
    separator.logger = logging.getLogger("test")
    model = MODELS["resurrection-voc"]
    # upstream publishes checksums for these names, so its own loader would delete the stand-ins
    for file in model.files:
        (tmp_path / file.name).write_bytes(b"stand-in")
    found = separator.download_model_files(model.load_name)
    assert found[0] == model.load_name
    assert all((tmp_path / file.name).read_bytes() == b"stand-in" for file in model.files)
    (tmp_path / model.files[0].name).unlink()
    with pytest.raises(FileNotFoundError):
        separator.download_model_files(model.load_name)


@needs_ffmpeg
def test_preview_is_not_published_if_its_encode_fails(tmp_path, monkeypatch):
    runner = fake_runner(monkeypatch)
    source = song(tmp_path / "in.wav", seconds=0.1)
    job = tmp_path / "job"

    def fail(*args, **kwargs):
        assert not (job / "peaks" / "vocals.json").exists()
        raise engine.media.MediaError("encode failed")

    monkeypatch.setattr(engine.media, "peak", lambda *_: pytest.fail("separate gain scan"))
    monkeypatch.setattr(engine.media, "encode", fail)
    with pytest.raises(engine.media.MediaError, match="encode failed"):
        separate(runner, tmp_path, source, "vocals", "best", ["vocals"], original=False)
    assert not (job / "peaks" / "vocals.json").exists()


@needs_ffmpeg
@pytest.mark.parametrize("keep_original", [False, True])
def test_export_caps_filters_only_for_concurrent_graphs(monkeypatch, tmp_path, keep_original):
    runner = fake_runner(monkeypatch)
    calls = []
    ffmpeg = engine.media._ffmpeg

    def track(*args):
        calls.append(args)
        return ffmpeg(*args)

    monkeypatch.setattr(engine.media, "_ffmpeg", track)
    source = song(tmp_path / "in.wav", seconds=0.1)
    _, result, _ = separate(runner, tmp_path, source, "vocals", "best", ["vocals"], original=keep_original)
    assert list(result["outputs"]) == ["vocals"]
    # Decoding keeps the ordinary command, even when the exports run concurrently.
    assert calls[0][:2] == ("-i", source)
    exports = calls[1:]
    assert len(exports) == (2 if keep_original else 1)
    assert all(("-filter_threads" in args) == keep_original for args in exports)
    if keep_original:
        assert all(args[:3] == ("-filter_threads", "1", "-i") for args in exports)
