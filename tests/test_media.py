import http.server
import json
import shutil
import threading
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from split import media

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def tone(path, rate=48000, channels=1, seconds=1.5):
    t = np.arange(int(rate * seconds)) / rate
    wave = 0.5 * np.sin(2 * np.pi * 440 * t)
    data = np.stack([wave] * channels, axis=1) if channels > 1 else wave
    sf.write(path, data, rate, subtype="PCM_16")
    return path


def waveform_text(data):
    return json.dumps(data, separators=(",", ":"))


def test_decode_reports_source_shape_and_writes_float_stereo(tmp_path):
    source = media.decode(tone(tmp_path / "in.wav"), tmp_path / "mix.wav")
    assert source.sample_rate == 48000
    assert source.channels == 1
    assert source.duration == pytest.approx(1.5, abs=0.01)
    info = sf.info(tmp_path / "mix.wav")
    assert (info.samplerate, info.channels, info.subtype) == (44100, 2, "FLOAT")


def test_decode_reads_a_source_with_a_non_ascii_name(tmp_path):
    # cyrillic es encodes to d1 81 in utf-8, and cp1252 has no character at 0x81
    source = media.decode(tone(tmp_path / "Песня тест.wav", channels=2), tmp_path / "mix.wav")
    assert (source.sample_rate, source.channels) == (48000, 2)


def test_decode_never_fetches_urls_a_playlist_names(tmp_path):
    requests = []

    class Recorder(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_error(404)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    playlist = tmp_path / "list.m3u8"
    url = f"http://127.0.0.1:{server.server_port}/a.wav"
    playlist.write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n{url}\n#EXT-X-ENDLIST\n")
    try:
        with pytest.raises(media.MediaError):
            media.decode(playlist, tmp_path / "mix.wav")
    finally:
        server.shutdown()
    assert requests == []


def test_collect_lists_each_file_once(tmp_path):
    song = tone(tmp_path / "a.wav")
    assert media.collect([song, tmp_path, tmp_path / "." / "a.wav"]) == [song]


def test_collect_scans_each_folder_once_with_sorted_media_and_explicit_files(tmp_path, monkeypatch):
    folder = tmp_path / "set.MP4"
    folder.mkdir()
    first, second, nested = tmp_path / ".a.WAV", tmp_path / "b.mp3", folder / "song.fLaC"
    cover = tmp_path / "cover.jpg"
    for file in (second, nested, cover, first, tmp_path / ".wav", tmp_path / "mix.wav.bak"):
        file.touch()

    scans = []
    scan = media.os.scandir

    def track(path):
        scans.append(Path(path))
        return scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(media.os, "scandir", track)
        assert media.collect([cover, second, tmp_path, first]) == [cover, second, first, nested]
    assert scans == [tmp_path, folder]


def test_collect_skips_nested_output_but_accepts_explicit_stem(tmp_path, monkeypatch):
    out = tmp_path / "exports" / "stems"
    out.mkdir(parents=True)
    original, other, stem = tmp_path / "a.wav", out.parent / "b.flac", out / "vocal.wav"
    for file in (original, other, stem, out / "instrumental.wav"):
        file.touch()

    scan = media.os.scandir

    def track(path):
        assert Path(path) != out, "excluded output directory should not be opened"
        return scan(path)

    monkeypatch.setattr(media.os, "scandir", track)
    monkeypatch.setattr(media, "MAX_FILES", 3)
    assert media.collect([tmp_path, stem], exclude_folder=out) == [original, other, stem]


def test_collect_discards_partial_listings_but_propagates_file_errors(tmp_path, monkeypatch):
    song = tmp_path / "a.wav"
    song.touch()
    scan = media.os.scandir

    @contextmanager
    def interrupted(path):
        with scan(path) as entries:

            def broken():
                yield next(entries)
                raise OSError("listing stopped")

            yield broken()

    with monkeypatch.context() as patch:
        patch.setattr(media.os, "scandir", interrupted)
        assert media.collect([tmp_path]) == []

    def denied(path):
        raise PermissionError("cannot stat the file")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_file", denied)
        with pytest.raises(PermissionError, match="cannot stat"):
            media.collect([tmp_path])
        patch.setattr(media.os, "scandir", interrupted)
        assert media.collect([tmp_path]) == []


def test_collect_keeps_file_aliases_but_does_not_follow_nested_folder_links(tmp_path):
    folder = tmp_path / "album"
    folder.mkdir()
    target = tmp_path / "track.wav"
    target.touch()
    other = tmp_path / "outside"
    other.mkdir()
    (other / "skip.ogg").touch()
    alias = folder / "alias.mp3"
    try:
        alias.symlink_to(target)
        (folder / "missing.wav").symlink_to(tmp_path / "missing")
        (folder / "linked").symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert media.collect([folder, target]) == [alias]
    assert media.collect([target, folder]) == [target]


def test_decode_rejects_files_without_audio(tmp_path):
    bogus = tmp_path / "notes.wav"
    bogus.write_text("not audio")
    with pytest.raises(media.MediaError, match=r"Could not read notes.wav"):
        media.decode(bogus, tmp_path / "mix.wav")


@pytest.mark.parametrize(("fmt", "subtype"), [("wav", "PCM_24"), ("flac", "PCM_24"), ("mp3", None)])
def test_encode_restores_source_rate_and_channels(tmp_path, fmt, subtype):
    source = media.decode(tone(tmp_path / "in.wav"), tmp_path / "mix.wav")
    out = tmp_path / f"stem.{fmt}"
    media.encode(tmp_path / "mix.wav", out, fmt, source)
    info = sf.info(out)
    assert info.samplerate == 48000
    assert info.channels == 1
    if subtype:
        assert info.subtype == subtype


def test_mix_sums_stems_sample_by_sample(tmp_path):
    a = np.full((100, 2), 0.25, dtype=np.float32)
    b = np.full((80, 2), 0.5, dtype=np.float32)
    sf.write(tmp_path / "a.wav", a, 44100, subtype="FLOAT")
    sf.write(tmp_path / "b.wav", b, 44100, subtype="FLOAT")
    media.mix([tmp_path / "a.wav", tmp_path / "b.wav"], tmp_path / "sum.wav")
    total, _ = sf.read(tmp_path / "sum.wav", dtype="float32")
    assert total.shape == (100, 2)
    assert total[0, 0] == pytest.approx(0.75)
    assert total[-1, 0] == pytest.approx(0.25)


@pytest.mark.parametrize("channels", [(1, 1, 1), (2, 1, 2), (1, 2, 2)])
def test_mix_preserves_float_samples_across_blocks(tmp_path, monkeypatch, channels):
    monkeypatch.setattr(media, "MIX_FRAMES", 4)
    rng = np.random.default_rng(42)
    sources = [tmp_path / name for name in ("a.wav", "b.flac", "c.wav")]
    gains = [1.75, 0.625, 1.0]
    padded = []
    for i, length in enumerate((7, 11, 8)):
        data = rng.uniform(-0.9, 0.9, (length, channels[i])).astype("float32")
        sf.write(sources[i], data, 48000, subtype="PCM_24" if i == 1 else "FLOAT")
        decoded, _ = sf.read(sources[i], dtype="float32", always_2d=True)
        padded.append(np.pad(decoded * gains[i], ((0, 11 - length), (0, 0))))
    expected = padded[0] + padded[1] + padded[2]
    dest = tmp_path / "mix.wav"
    info = media.mix(sources, dest, gains)
    actual, _ = sf.read(dest, dtype="float32", always_2d=True)
    assert info == media.Source(48000, max(channels), 11 / 48000)
    assert sf.info(dest).subtype == "FLOAT"
    assert actual.tobytes() == expected.tobytes()


@pytest.mark.parametrize(("frames", "channels"), [(0, 1), (1, 2), (65536, 1), (131075, 2), (8381, 4)])
def test_mixdown_measures_written_samples_without_readback(tmp_path, monkeypatch, frames, channels):
    rng = np.random.default_rng(42)
    sources = [tmp_path / "left.wav", tmp_path / ("right.flac" if frames else "right.wav")]
    a = rng.uniform(-0.2, 0.2, (max(0, frames - 13), 1)).astype("float32")
    b = rng.uniform(-0.2, 0.2, (frames, channels)).astype("float32")
    if frames:
        b[-1, -1] = -0.95
    sf.write(sources[0], a, 44100, subtype="FLOAT")
    sf.write(sources[1], b, 48000, subtype="PCM_24")
    gains = [0.5, 1.75]
    reference, dest = tmp_path / "reference.wav", tmp_path / "mixed.wav"
    info = media.mix(sources, reference, gains)
    expected = media.shared_gain([reference])
    monkeypatch.setattr(media, "peak", lambda path: pytest.fail("unnecessary mixdown scan"))
    actual, gain = media.mixdown(sources, dest, gains)
    assert (actual, gain) == (info, expected)
    before, _ = sf.read(reference, dtype="float32", always_2d=True)
    after, _ = sf.read(dest, dtype="float32", always_2d=True)
    assert after.tobytes() == before.tobytes()


def test_mixdown_preserves_nan_groups(tmp_path):
    size = 1 << 18
    data = np.zeros(2 * size, dtype="float32")
    data[0] = 0.5
    data[size] = 1.75
    data[-1] = np.nan  # invalidate the whole second group, not just its last mix block
    lane, dest = tmp_path / "lane.wav", tmp_path / "mixed.wav"
    sf.write(lane, data, 44100, subtype="FLOAT")
    _, gain = media.mixdown([lane], dest, [1.0])
    assert gain == media.shared_gain([dest]) == 1.0


def test_mixdown_writes_first_lane_buffer_without_copying_or_changing_signed_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "MIX_FRAMES", 4)
    source, dest = tmp_path / "source.wav", tmp_path / "mixed.wav"
    samples = np.array([[-0.0, 0.0], [1.0, -0.5], [-0.0, -0.0], [0.0, -0.0], [-0.25, -0.0]], dtype="float32")
    sf.write(source, samples, 44100, subtype="FLOAT")
    read, write = sf.SoundFile.buffer_read_into, sf.SoundFile.write
    buffers = []

    def watch_read(track, block, dtype):
        buffers.append(block)
        return read(track, block, dtype)

    def watch_write(output, data):
        assert np.shares_memory(data, buffers[-1])
        write(output, data)

    monkeypatch.setattr(sf.SoundFile, "buffer_read_into", watch_read)
    monkeypatch.setattr(sf.SoundFile, "write", watch_write)
    _, gain = media.mixdown([source], dest, [1.0])
    assert len(buffers) == 2 and buffers[0] is buffers[1]
    assert gain == media.CEILING
    actual, _ = sf.read(dest, dtype="float32")
    assert actual.tobytes() == samples.tobytes()


@pytest.mark.parametrize("render", [media.mix, media.mixdown])
@pytest.mark.parametrize("operation", ["read", "write"])
def test_mix_discards_partial_output_on_failure(tmp_path, monkeypatch, render, operation):
    monkeypatch.setattr(media, "MIX_FRAMES", 4)
    source, dest = tmp_path / "source.wav", tmp_path / "mix.wav"
    sf.write(source, np.zeros(13), 44100)
    dest.write_bytes(b"previous")
    write = sf.SoundFile.write

    def fail_after_one_block(file, data):
        if file.frames:
            raise OSError("disk full")
        write(file, data)

    read = sf.SoundFile.buffer_read_into

    def fail_read(file, block, dtype):
        if file.tell():
            raise OSError("read failed")
        return read(file, block, dtype)

    if operation == "read":
        monkeypatch.setattr(sf.SoundFile, "buffer_read_into", fail_read)
    else:
        monkeypatch.setattr(sf.SoundFile, "write", fail_after_one_block)
    with pytest.raises(OSError, match="read failed" if operation == "read" else "disk full"):
        render([source], dest, [1.0])
    assert dest.read_bytes() == b"previous"
    assert set(tmp_path.iterdir()) == {source, dest}


def test_peaks_cover_the_whole_file(tmp_path):
    path = tone(tmp_path / "in.wav", rate=44100, channels=2, seconds=2)
    data = media.peaks(path, buckets=100)
    assert data["duration"] == pytest.approx(2.0)
    assert 99 <= len(data["peak"]) <= 101
    assert max(data["peak"]) == pytest.approx(0.5, abs=0.01)
    assert all(r <= p + 1e-6 for p, r in zip(data["peak"], data["rms"], strict=True))


@pytest.mark.parametrize(("frames", "channels"), [(0, 1), (3, 2), (2399, 1), (68679, 2), (66003, 4)])
def test_waveform_json_matches_individual_buckets(tmp_path, frames, channels):
    data = np.random.default_rng(42).uniform(-1.25, 1.25, (frames, channels)).astype("float32")
    if frames:
        data[0] = 0.12345  # four-decimal Python rounding differs from rounding float32 arrays
        data[-1] = 0.875
    if channels == 2:
        data[1] = [-0.75, 0.75]  # opposite phases cancel before measuring amplitude
    wav, dest = tmp_path / "stem.wav", tmp_path / "waveform.json"
    sf.write(wav, data, 44100, subtype="FLOAT")

    width = max(1, -(-frames // media.PEAK_BUCKETS))
    peak, rms = [], []
    for start in range(0, frames, width):
        mono = data[start : start + width].mean(axis=1)
        peak.append(round(float(np.abs(mono).max()), 4))
        rms.append(round(float(np.sqrt(np.mean(mono * mono))), 4))
    media.write_peaks(wav, dest)
    assert dest.read_text() == waveform_text({"duration": frames / 44100, "peak": peak, "rms": rms})


def test_waveform_json_keeps_python_rounding_and_nonfinite_values(tmp_path):
    # Both directions of a decimal tie, its immediate float32 neighbours and
    # numbers for which rounding directly in float32 gives the wrong answer.
    ties = np.array([0.03125, 0.09375, 0.12345, 0.00005], dtype="float32")
    data = np.concatenate(
        [
            ties,
            np.nextafter(ties, np.float32(0)),
            np.nextafter(ties, np.float32(1)),
            np.array([-0.0, 0.0, np.inf, -np.inf, np.nan], dtype="float32"),
        ]
    )
    wav, dest = tmp_path / "stem.wav", tmp_path / "waveform.json"
    sf.write(wav, data, 44100, subtype="FLOAT")
    expected = [round(abs(value), 4) for value in data.tolist()]
    media.write_peaks(wav, dest)
    shaped = {"duration": len(data) / 44100, "peak": expected, "rms": expected}
    assert dest.read_text() == waveform_text(shaped)


def test_waveform_reads_multiple_buckets_in_bounded_blocks(tmp_path, monkeypatch):
    wav = tmp_path / "stem.wav"
    sf.write(wav, np.zeros((3 * 44100, 2), dtype="float32"), 44100, subtype="FLOAT")
    read = sf.SoundFile.buffer_read_into
    seen = []

    def measure(track, buffer, dtype):
        frames = read(track, buffer, dtype)
        seen.append((buffer, frames))
        return frames

    monkeypatch.setattr(sf.SoundFile, "buffer_read_into", measure)
    media.peaks(wav)
    assert 1 < len(seen) < 20
    assert sum(frames for _, frames in seen) == 3 * 44100
    assert all(buf is seen[0][0] and buf.nbytes <= 128 * 1024 for buf, _ in seen)


def test_waveform_only_reduces_the_decoded_tail(tmp_path, monkeypatch):
    wav = tmp_path / "stem.wav"
    sf.write(wav, np.full(15, 0.25, dtype="float32"), 44100, subtype="FLOAT")
    read = sf.SoundFile.buffer_read_into

    def short_read(track, buffer, dtype):
        return read(track, buffer[:7], dtype)

    monkeypatch.setattr(sf.SoundFile, "buffer_read_into", short_read)
    # Five frames per bucket: a full bucket, then only two decoded frames.
    data = media.peaks(wav, buckets=3)
    assert data["peak"] == data["rms"] == [0.25, 0.25]


@pytest.mark.parametrize(("frames", "channels"), [(0, 1), (3, 2), (8, 1), (9, 2), (19, 4)])
def test_peak_reads_every_channel_and_tail_without_changing_samples(tmp_path, monkeypatch, frames, channels):
    monkeypatch.setattr(media, "GAIN_FRAMES", 8)
    data = np.zeros((frames, channels), dtype="float32")
    if frames:
        data[0, 0] = 0.75
        data[-1, -1] = -1.375
    wav = tmp_path / "stem.wav"
    sf.write(wav, data, 44100, subtype="FLOAT")

    assert media.peak(wav) == (1.375 if frames else 0.0)
    assert media.shared_gain([wav]) == (media.CEILING / 1.375 if frames else 1.0)
    actual, _ = sf.read(wav, always_2d=True, dtype="float32")
    assert actual.tobytes() == data.tobytes()


def test_peak_reuses_one_bounded_read_buffer(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "GAIN_FRAMES", 8)
    wav = tmp_path / "stem.wav"
    sf.write(wav, np.zeros((19, 2), dtype="float32"), 44100, subtype="FLOAT")
    read = sf.SoundFile.buffer_read_into
    seen = []

    def measure(track, buffer, dtype):
        frames = read(track, buffer, dtype)
        if frames:
            seen.append((buffer, frames))
        return frames

    monkeypatch.setattr(sf.SoundFile, "buffer_read_into", measure)
    assert media.peak(wav) == 0.0
    assert [n for _, n in seen] == [8, 8, 3]
    assert all(buf is seen[0][0] and buf.shape == (8, 2) for buf, _ in seen)


def test_peak_keeps_nan_handling_at_the_original_block_boundary(tmp_path):
    size = 1 << 18
    data = np.zeros(2 * size, dtype="float32")
    data[0] = 0.5
    data[size] = 1.75
    data[-1] = np.nan  # the previous scanner ignored this whole second group
    wav = tmp_path / "stem.wav"
    sf.write(wav, data, 44100, subtype="FLOAT")
    assert media.peak(wav) == 0.5
    assert media.shared_gain([wav]) == 1.0


def test_shared_gain_keeps_every_stem_under_the_ceiling(tmp_path):
    loud = np.full((10, 2), 1.4, dtype=np.float32)
    quiet = np.full((10, 2), 0.2, dtype=np.float32)
    sf.write(tmp_path / "loud.wav", loud, 44100, subtype="FLOAT")
    sf.write(tmp_path / "quiet.wav", quiet, 44100, subtype="FLOAT")
    gain = media.shared_gain([tmp_path / "loud.wav", tmp_path / "quiet.wav"])
    assert gain == pytest.approx(media.CEILING / 1.4)
    assert media.shared_gain([tmp_path / "quiet.wav"]) == 1.0


@pytest.mark.parametrize(("frames", "channels"), [(0, 1), (1, 1), (97, 2), (68791, 4), (441001, 2)])
def test_waveform_gain_reads_once_and_keeps_channel_peaks(tmp_path, monkeypatch, frames, channels):
    data = np.random.default_rng(42).uniform(-0.75, 0.75, (frames, channels)).astype("float32")
    if frames:
        data[-1, 0] = -1.375
        if channels > 1:
            data[-1, 1] = 1.375  # cancels in the preview but both channels must fit the ceiling
    wav = tmp_path / "stem.wav"
    sf.write(wav, data, 44100, subtype="FLOAT")
    expected = media.shared_gain([wav])
    preview = waveform_text(media.peaks(wav))
    read = sf.SoundFile.buffer_read_into
    seen = 0

    def count(track, buffer, dtype):
        nonlocal seen
        assert buffer.nbytes <= 256 * 1024
        n = read(track, buffer, dtype)
        seen += n
        return n

    monkeypatch.setattr(sf.SoundFile, "buffer_read_into", count)
    folder = tmp_path
    gain, previews = media.waveform_gain({"stem": wav})
    assert gain == expected
    media.write_peaks(wav, folder / "stem.json", preview=previews["stem"])
    assert seen == frames
    assert (folder / "stem.json").read_text() == preview


def test_waveform_gain_keeps_nonfinite_reduction_boundaries(tmp_path):
    data = np.zeros(2 << 18, dtype="float32")
    data[0] = 0.5
    data[1 << 18] = 1.75
    data[-1] = np.nan
    wav = tmp_path / "stem.wav"
    sf.write(wav, data, 44100, subtype="FLOAT")
    gain, previews = media.waveform_gain({"stem": wav})
    assert gain == media.shared_gain([wav]) == 1.0
    media.write_peaks(wav, tmp_path / "stem.json", preview=previews["stem"])
    assert (tmp_path / "stem.json").read_text() == waveform_text(media.peaks(wav))


@pytest.mark.parametrize(
    ("rate", "channels", "trim"), [(44100, 2, 1.0), (32000, 1, 0.875), (96000, 2, 0.632)]
)
def test_paired_encode_keeps_each_format_and_uses_one_input(tmp_path, monkeypatch, rate, channels, trim):
    source = tone(tmp_path / "input.wav", rate=rate, channels=channels, seconds=0.1)
    mix = tmp_path / "mix.wav"
    shape = media.decode(source, mix)
    old_mp3, old_flac = tmp_path / "standalone.mp3", tmp_path / "standalone.flac"
    media.encode(mix, old_mp3, "mp3", shape, trim)
    media.encode(mix, old_flac, "flac", shape, trim)
    actual_mp3, actual_flac = tmp_path / "paired.mp3", tmp_path / "paired.flac"
    calls = []
    ffmpeg = media._ffmpeg

    def track(*args):
        calls.append(args)
        return ffmpeg(*args)

    monkeypatch.setattr(media, "_ffmpeg", track)
    media.encode(mix, actual_mp3, "mp3", shape, trim, also_flac=actual_flac)
    assert len(calls) == 1 and calls[0].count("-i") == 1
    assert calls[0][:3] == ("-filter_threads", "1", "-i")
    assert actual_mp3.read_bytes() == old_mp3.read_bytes()
    assert actual_flac.read_bytes() == old_flac.read_bytes()
    assert sf.info(actual_mp3).samplerate == min(rate, 48000)
    assert sf.info(actual_flac).samplerate == rate
    assert sf.info(actual_flac).subtype == "PCM_24"
    assert sf.info(actual_mp3).channels == sf.info(actual_flac).channels == channels


def test_paired_encode_reports_a_failed_companion(tmp_path):
    source = tone(tmp_path / "source.wav", seconds=0.1)
    mix = tmp_path / "mix.wav"
    shape = media.decode(source, mix)
    with pytest.raises(media.MediaError, match=r"vocals\.mp3 and vocals\.flac"):
        media.encode(
            mix, tmp_path / "vocals.mp3", "mp3", shape, also_flac=tmp_path / "missing" / "vocals.flac"
        )


@pytest.mark.parametrize("fmt", ["wav", "flac", "mp3"])
def test_parallel_encode_keeps_the_same_bytes(tmp_path, fmt):
    source = tone(tmp_path / "source.wav", rate=48000, channels=1, seconds=0.1)
    mix = tmp_path / "mix.wav"
    shape = media.decode(source, mix)
    solo, parallel = tmp_path / f"solo.{fmt}", tmp_path / f"parallel.{fmt}"
    media.encode(mix, solo, fmt, shape, gain=0.83)
    media.encode(mix, parallel, fmt, shape, gain=0.83, parallel=True)
    assert solo.read_bytes() == parallel.read_bytes()
