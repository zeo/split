"""Long preview decoding on a Windows desktop: renderer memory for each decode width.

Each arm launches the app on a fresh profile with a 4 minute fixture, which the 6-stem
task opens as 7 buffered lanes (about 593 MB of float samples at 44.1 kHz). The arm sets
how many lanes fetch and decode together in a copy of the UI; "all" is the behaviour
before the mixer had a limit. sample.ps1 prints each renderer's private bytes and their
peak over the process's life. See .github/workflows/idle.yml.
"""

import time
from dataclasses import dataclass

import measure

from split.jobs import Supervisor

LIMIT = "const DECODE_LANES = 2;"
READY = (
    "!document.querySelector('#session').classList.contains('hidden') && "
    "document.querySelectorAll('#lanes .lane').length === 7 && "
    "document.querySelector('#play:enabled') !== null"
)


@dataclass
class Trial:
    lanes: str
    seconds: int = 240

    def supervisor(self):
        return Supervisor(target=measure.offline_worker)

    def patch_ui(self, ui):
        mixer = ui / "mixer.js"
        source = mixer.read_text(encoding="utf-8")
        if source.count(LIMIT) != 1:
            raise RuntimeError("The mixer no longer sets DECODE_LANES")
        mixer.write_text(source.replace(LIMIT, f"const DECODE_LANES = {self.lanes};"), encoding="utf-8")

    def exercise(self, window, supervisor, tone, record):
        from split.desktop import _hand_off

        js = window.evaluate_js
        label = "long-" + ("all" if self.lanes == "Infinity" else self.lanes)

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
    # a fresh app, webview2 profile and renderer per arm, so each peak is its own
    for lanes in ("Infinity", "2", "1"):
        measure.main(Trial(lanes))
