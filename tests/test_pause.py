import threading
from queue import Queue

import pytest

from split.job_control import WorkerPause, WorkerStopped


def test_worker_applies_commands_only_at_its_own_checkpoint():
    inbox, outbox = Queue(), Queue()
    drained = []
    worker = WorkerPause("song", inbox, outbox, lambda: drained.append(True))
    inbox.put({"kind": "pause", "key": "older", "paused": True})
    for paused in (False, True, True, False, False):
        inbox.put({"kind": "pause", "key": "song", "paused": paused})

    thread = threading.Thread(target=worker.checkpoint)
    thread.start()
    thread.join(2)
    assert not thread.is_alive() and outbox.empty()
    worker.checkpoint()
    assert [outbox.get_nowait()["paused"] for _ in range(2)] == [True, False]
    assert outbox.empty() and drained == [True]

    inbox.put({"kind": "pause", "key": "song", "paused": True})
    inbox.put(None)
    with pytest.raises(WorkerStopped):
        worker.checkpoint()
    assert outbox.get_nowait()["paused"] is True
