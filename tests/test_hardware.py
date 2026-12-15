import json

from split import hardware

GPU = {"kind": "cuda", "name": "NVIDIA GeForce RTX 4070", "memory": 12 << 30, "note": ""}


def test_forced_cpu_needs_no_worker(monkeypatch):
    monkeypatch.setenv("SPLIT_DEVICE", "cpu")
    monkeypatch.setattr(hardware.sys, "platform", "win32")
    assert hardware.probe() == hardware.CPU


def test_remembers_the_worker_answer_until_the_machine_changes(monkeypatch, isolated_home):
    monkeypatch.delenv("SPLIT_DEVICE", raising=False)
    monkeypatch.setattr(hardware, "_adapters", lambda: ["NVIDIA GeForce RTX 4070 32.0.15.8180"])
    assert hardware.probe() is None
    hardware.remember(GPU)
    assert hardware.probe() == GPU
    # a driver update, another card or another torch build could change the answer
    monkeypatch.setattr(hardware, "_adapters", lambda: ["NVIDIA GeForce RTX 4070 32.0.15.9000"])
    assert hardware.probe() is None
    monkeypatch.setattr(hardware, "_adapters", lambda: ["NVIDIA GeForce RTX 4070 32.0.15.8180"])
    monkeypatch.setattr(hardware, "_torch_build", lambda: "__version__ = '9.9.9+cu999'")
    assert hardware.probe() is None
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")
    hardware.remember(hardware.CPU)
    assert hardware.probe() == hardware.CPU
    assert json.loads((isolated_home / "device.json").read_text())["device"] == hardware.CPU


def test_unreadable_memory_means_unknown(monkeypatch, isolated_home):
    monkeypatch.delenv("SPLIT_DEVICE", raising=False)
    isolated_home.mkdir(parents=True)
    for text in ("", "{", "[]", '{"key": 1}', json.dumps({"key": hardware.fingerprint(), "device": "cpu"})):
        (isolated_home / "device.json").write_text(text)
        assert hardware.probe() is None
    hardware.remember(GPU)
    assert hardware.probe() == GPU


def test_fingerprint_reads_without_gpu_libraries():
    key = hardware.fingerprint()
    assert key == hardware.fingerprint()
    assert len(key) == 32
