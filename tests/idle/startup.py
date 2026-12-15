"""Bounded Windows startup comparison; run only on a disposable desktop.

The deferred arm is the app's default: the device comes from hardware.probe()
(SPLIT_DEVICE=cpu here) and the worker starts when a file is staged. The eager
arm forgets the probe, as on a first launch, so the worker starts with the app.
See .github/workflows/startup.yml. No setting leaks into Split.
"""

import time
from dataclasses import dataclass

import measure

from split.jobs import Supervisor


def failing_worker(inbox, outbox):
    from split import engine

    def fail():
        raise RuntimeError("offline test: initialization failed")

    engine.Runner = fail
    engine.worker_main(inbox, outbox)


class ObservedSupervisor(Supervisor):
    def __init__(self, defer, fail):
        super().__init__(target=failing_worker if fail else measure.offline_worker)
        self.defer = defer
        self.handshake = None
        self.retired = None

    def probe(self):
        return super().probe() if self.defer else None

    def receive(self, timeout):
        event = super().receive(timeout)
        if event and event["type"] in ("ready", "fatal"):
            self.handshake = time.monotonic()
        return event

    def stop(self):
        super().stop()
        self.retired = time.monotonic()


@dataclass
class Trial:
    deferred: bool
    workload: str

    def supervisor(self):
        return ObservedSupervisor(self.deferred, self.workload == "fault")

    def exercise(self, window, supervisor, tone, record):
        from split.desktop import _hand_off

        js = window.evaluate_js
        arm = "deferred" if self.deferred else "eager"
        label = f"{arm}-{self.workload}"

        def expect(expression):
            measure.wait_for(lambda: js(expression), expression)

        def until(seconds):
            time.sleep(max(0, self.start + seconds - time.monotonic()))

        expect("document.querySelector('#version')?.textContent.startsWith('v')")
        print(f"{label} UI loaded at {time.monotonic() - self.start:.3f}s", flush=True)
        if self.workload in ("visible", "minimized"):
            minimized = self.workload == "minimized"
            if minimized:
                window.minimize()
            for offset in (10, 30, 120, 150):
                until(offset - 8)
                phase = f"{arm}-{offset}s-" + self.workload
                record(phase, self.epoch_ms, offset)
            if supervisor.process is not None:
                raise RuntimeError("Expected no worker at 150s")
            if not self.deferred:
                if not supervisor.retired or not supervisor.device:
                    raise RuntimeError("No eager handshake or retirement")
                print(f"{label} retired at {supervisor.retired - self.start:.3f}s", flush=True)
            if minimized:
                window.restore()
            expect("document.visibilityState === 'visible'")
            js("document.querySelector('#open-help').click()")
            expect("document.querySelector('#help-sheet').open")
            js("document.querySelector('#help-sheet').close()")
        elif self.workload == "first":
            until(30)
            if not self.deferred and not (supervisor.device and supervisor.alive()):
                raise RuntimeError("Early control worker was not warm")

        failed = self.workload == "fault"
        if self.deferred:
            if supervisor.process or supervisor.fatal or supervisor.handshake:
                raise RuntimeError("Unexpected work before demand")
            expect("document.querySelector('#device').textContent === 'cpu only'")
        elif failed:
            expect("document.querySelector('#device').textContent === 'engine failed'")
        else:
            expect("document.querySelector('#device').textContent === 'cpu only'")
            print(f"{label} first CPU handshake at {supervisor.handshake - self.start:.3f}s", flush=True)
        badge = js("document.querySelector('#device').textContent")
        print(f"{label} before job: {badge}", flush=True)

        # The failure control reports the actual initialization error even without a job.
        if failed and not self.deferred:
            if not supervisor.fatal or supervisor.device:
                raise RuntimeError("Eager initialization error not reported")
            return

        js("document.dispatchEvent(new KeyboardEvent('keydown', {key:'s'}))")
        if not _hand_off([str(tone)]):
            raise RuntimeError("Could not stage generated audio")
        staged = time.monotonic()
        expect("document.querySelectorAll('#staged-list > *').length === 1")
        begin = time.monotonic()
        js("document.querySelector('#go').click()")
        if failed:
            expect("document.querySelector('#device').textContent === 'engine failed'")
            expect("document.querySelector('#jobs .job[data-status=error]') !== null")
            if not supervisor.fatal:
                raise RuntimeError("Deferred initialization error not reported")
            print(
                f"{label} fatal after submit: {supervisor.handshake - begin:.3f}s, "
                f"after staging: {supervisor.handshake - staged:.3f}s",
                flush=True,
            )
            return
        expect("document.querySelector('#device').textContent === 'cpu only'")
        expect(
            "document.querySelector('#session:not(.hidden) #play:enabled') !== null && "
            "document.querySelectorAll('#lanes .lane').length === 7"
        )
        ready = time.monotonic()
        if not supervisor.device or supervisor.fatal:
            raise RuntimeError("No real device after demand")
        js("document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowRight', shiftKey:true}))")
        expect("document.querySelector('#clock').textContent === '0:01.0'")
        print(
            f"{label} submit at {begin - self.start:.3f}s, "
            f"handshake relative to submit {supervisor.handshake - begin:.3f}s, "
            f"to staging {supervisor.handshake - staged:.3f}s, "
            f"preview ready {ready - begin:.3f}s, seek {time.monotonic() - begin:.3f}s",
            flush=True,
        )


if __name__ == "__main__":
    # Each launch gets a fresh app process and WebView2 storage. Run both arms
    # on the same host; reverse the order for the minimized pair.
    for workload in ("visible", "minimized", "first", "fault"):
        for deferred in (True, False) if workload == "minimized" else (False, True):
            measure.main(Trial(deferred, workload))
