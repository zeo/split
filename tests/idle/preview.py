"""Long preview decoding on a Windows desktop: renderer memory and time to a playable preview.

Launches the app on a fresh profile with a 4 minute fixture, which the 6-stem task opens
as 7 buffered lanes (about 593 MB of float samples at 44.1 kHz), then reopens it three
times. sample.ps1 prints each renderer's private bytes and their peak over the process's
life. See .github/workflows/idle.yml.
"""

import time
from dataclasses import dataclass

import measure

from split.jobs import Supervisor

READY = (
    "!document.querySelector('#session').classList.contains('hidden') && "
    "document.querySelectorAll('#lanes .lane').length === 7 && "
    "document.querySelector('#play:enabled') !== null"
)


@dataclass
class Trial:
    seconds: int = 240

    def supervisor(self):
        return Supervisor(target=measure.offline_worker)

    def exercise(self, window, supervisor, tone, record):
        from split.desktop import _hand_off

        js = window.evaluate_js
        label = "long"

        def expect(expression, timeout=90):
            measure.wait_for(lambda: js(expression), expression, timeout)

        def offer():
            if not _hand_off([str(tone)]):
                raise RuntimeError("The desktop app did not accept the fixture")
            expect("document.querySelectorAll('#staged-list > *').length === 1")

        expect("document.querySelector('#version')?.textContent.startsWith('v')")
        js("document.dispatchEvent(new KeyboardEvent('keydown', {key:'s'}))")
        offer()
        start = time.monotonic()
        js("document.querySelector('#go').click()")
        expect(READY, 300)
        print(f"{label}: Go to preview ready {time.monotonic() - start:.2f} s", flush=True)
        js("document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowRight', shiftKey:true}))")
        expect("document.querySelector('#clock').textContent === '0:01.0'")
        record(f"{label}-loaded")
        # from here the fixture is staged only to close a preview, so the worker stays idle
        supervisor.quiet_staging = True
        for _ in range(3):
            offer()
            js("document.querySelector('#clear-staged').click()")
            expect("document.querySelector('#session').classList.contains('hidden')")
            start = time.monotonic()
            js("document.querySelector('#jobs .job').click()")
            expect(READY)
            print(f"{label}: reopen to preview ready {time.monotonic() - start:.2f} s", flush=True)
        record(f"{label}-reopened")


if __name__ == "__main__":
    measure.main(Trial())
