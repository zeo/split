import json
import shutil
import subprocess
import sys
import zipfile

import numpy as np
import pytest
import soundfile as sf

from split import paths


def run(mode, request):
    done = subprocess.run(
        [sys.executable, "-m", "split.worker", mode],
        input=json.dumps(request) + "\n",
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    (reply,) = done.stdout.splitlines()
    return json.loads(reply)


def test_models_follow_split_home(isolated_home):
    assert paths.models_dir() == isolated_home / "models"
    assert paths.models_dir().is_dir()


def test_zip_holds_each_stem_under_its_given_name(tmp_path):
    (tmp_path / "vocals.wav").write_bytes(b"stem")
    dest = tmp_path / "söng.zip"
    files = [{"path": str(tmp_path / "vocals.wav"), "name": "söng - vocals.wav"}]
    assert run("zip", {"dest": str(dest), "files": files}) == {"type": "done"}
    with zipfile.ZipFile(dest) as archive:
        assert archive.read("söng - vocals.wav") == b"stem"


def test_a_failed_zip_leaves_an_existing_file_alone(tmp_path):
    dest = tmp_path / "song.zip"
    dest.write_bytes(b"older export")
    reply = run("zip", {"dest": str(dest), "files": [{"path": str(tmp_path / "gone.wav"), "name": "x"}]})
    assert reply["type"] == "error" and "gone.wav" in reply["message"]
    assert [p.name for p in tmp_path.iterdir()] == ["song.zip"]
    assert dest.read_bytes() == b"older export"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_mix_applies_the_gains_and_cleans_up(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    for name, level in (("a", 0.25), ("b", 0.5)):
        sf.write(tmp_path / f"{name}.wav", np.full((4410, 2), level), 44100, subtype="FLOAT")
    dest = tmp_path / "mix.wav"
    request = {
        "dest": str(dest),
        "format": "wav",
        "work": str(work),
        "sources": [str(tmp_path / "a.wav"), str(tmp_path / "b.wav")],
        "gains": [1.0, 0.5],
    }
    assert run("mix", request) == {"type": "done"}
    np.testing.assert_allclose(sf.read(dest)[0], 0.5, atol=1e-6)
    assert not list(work.iterdir())
