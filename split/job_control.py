"""Cooperate at safe separation boundaries instead of suspending a process."""

from __future__ import annotations

import threading
from collections.abc import Callable
from queue import Empty


class WorkerStopped(BaseException):
    """The supervisor sent the normal shutdown sentinel during a job."""


class WorkerPause:
    def __init__(self, key: str, inbox, outbox, drain: Callable[[], None]):
        self.key = key
        self.inbox = inbox
        self.outbox = outbox
        self.drain = drain
        self.owner = threading.get_ident()

    def checkpoint(self) -> None:
        # Some libraries can report progress from another thread. Never park
        # that thread or let it consume a command intended for the worker.
        if threading.get_ident() != self.owner:
            return

        paused = False
        while True:
            try:
                command = self.inbox.get(block=paused)
            except Empty:
                return
            if command is None:
                raise WorkerStopped
            # The supervisor never sends another job before this one returns.
            # Ignore a late control for another song, not a new kind of task.
            if command["kind"] != "pause":
                raise RuntimeError("Unexpected worker command during separation")
            if command["key"] != self.key or command["paused"] == paused:
                continue
            paused = command["paused"]
            if paused:
                self.drain()
            self.outbox.put({"type": "pause", "key": self.key, "paused": paused})
