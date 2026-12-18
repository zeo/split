"""Source desktop diagnostic, run via .github/workflows/idle.yml on a Windows desktop.

Use the real CPU runner and its 120s retirement timer, but replace model inference
with equal stems. No model downloads, user projects, installer or GPU required.
The driver and sampler are siblings of or external to the measured app tree.
"""

import multiprocessing
import os
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent


def offline_worker(inbox, outbox):
    from split import engine

    def separate(self, model, source, out, report):
        import soundfile as sf

        data, rate = sf.read(source, dtype="float32", always_2d=True)
        out.mkdir(parents=True, exist_ok=True)
        files = {stem: out / f"{stem}.wav" for stem in model.stems.values()}
        for path in files.values():
            sf.write(path, data / len(files), rate, subtype="FLOAT")
        report(1)
        return files

    engine.Runner._run_model = separate
    engine.Runner._ensure_weights = lambda *_: None
    engine.worker_main(inbox, outbox)


def wait_for(check, label, timeout=90):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() >= deadline:
            raise TimeoutError(label)
        time.sleep(0.25)


def trim_access():
    """How many WebView2 processes the app finds to trim, and the error for each it cannot open."""
    import ctypes

    from split.desktop import _view_processes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    views, refused = _view_processes(), {}
    for pid in views:
        handle = kernel32.OpenProcess(0x0200, False, pid)  # PROCESS_SET_QUOTA
        if handle:
            kernel32.CloseHandle(handle)
        else:
            refused[pid] = ctypes.get_last_error()
    return f"{len(views)} WebView2 processes to trim, refused {refused or 'none'}"


def exercise(window, supervisor, tone, record):
    from split.desktop import _hand_off

    js = window.evaluate_js

    def expect(expression):
        wait_for(lambda: js(expression), expression)

    def offer():
        if not _hand_off([str(tone)]):
            raise RuntimeError("The desktop app did not accept the fixture")
        expect("document.querySelectorAll('#staged-list > *').length === 1")

    def seek():
        expect(
            "!document.querySelector('#session').classList.contains('hidden') && "
            "document.querySelectorAll('#lanes .lane').length === 7 && "
            "document.querySelector('#play:enabled') !== null"
        )
        expect("document.querySelector('#clock').textContent === '0:00.0'")
        js("document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowRight', shiftKey:true}))")
        expect("document.querySelector('#clock').textContent === '0:01.0'")

    def idle(phase):
        wait_for(lambda: supervisor.process is None, "Worker failed to retire", 160)
        record(phase)
        window.minimize()
        record(phase + "-minimized")
        start = time.monotonic()
        window.restore()
        expect("document.visibilityState === 'visible'")
        js("document.querySelector('#open-help').click()")
        expect("document.querySelector('#help-sheet').open")
        print(f"{phase}: restore to help dialog {(time.monotonic() - start) * 1000:.0f} ms", flush=True)
        js("document.querySelector('#help-sheet').close()")

    # The device is known at launch without starting the worker (hardware.probe).
    wait_for(lambda: supervisor.device is not None, "CPU device")
    expect("document.querySelector('#device')?.textContent === 'cpu only'")
    if supervisor.process is not None:
        raise RuntimeError("The worker started before any file was staged")
    record("launch")
    idle("clean")
    js("document.dispatchEvent(new KeyboardEvent('keydown', {key:'s'}))")
    offer()
    start = time.monotonic()
    js("document.querySelector('#go').click()")
    seek()
    print(f"Post-idle fixture to first seek {time.monotonic() - start:.2f} s", flush=True)
    record("preview")
    # From here the fixture is staged only to close a preview; keep the worker retired.
    supervisor.quiet_staging = True

    def close_preview():
        offer()
        js("document.querySelector('#clear-staged').click()")
        expect(
            "document.querySelector('#session').classList.contains('hidden') && "
            "!document.querySelector('#lanes .lane') && !document.querySelector('#staged-list > *')"
        )

    close_preview()
    idle("closed")

    def reopen():
        start = time.monotonic()
        js("document.querySelector('#jobs .job').click()")
        seek()
        if supervisor.process is not None:
            raise RuntimeError("Reopening preview restarted the worker")
        print(f"Reopen to seek without worker {time.monotonic() - start:.2f} s", flush=True)

    for _ in range(3):
        reopen()
        close_preview()
    # Observe the burst before and after the full quiescent interval.
    from split.jobs import IDLE_WORKER_SECONDS

    deadline = time.monotonic() + IDLE_WORKER_SECONDS
    record("burst")
    time.sleep(max(0, deadline - time.monotonic()))
    idle("settled")
    reopen()


def desktop_run(pipe, home, trial=None):
    os.environ.update(SPLIT_HOME=str(home), SPLIT_DEVICE="cpu", SPLIT_WINDOW="visible")
    import webview

    from split import desktop, paths, server
    from split.jobs import Jobs, Supervisor

    patch_ui = getattr(trial, "patch_ui", None)
    if trial is None or patch_ui:
        # Serve an instrumented copy without editing the checkout or shipping UI.
        ui = shutil.copytree(paths.web_dir(), home / "ui")
        if patch_ui:
            patch_ui(ui)
        else:
            probe = (HERE / "lifecycle.js").read_text(encoding="utf-8")
            with (ui / "app.js").open("a", encoding="utf-8") as script:
                script.write(f"\n{probe}\n")
        paths.web_dir = lambda: ui
    tone = home / "fixture.wav"
    sine = f"sine=frequency=110:duration={getattr(trial, 'seconds', 5)}"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", sine, "-ac", "2", tone], check=True)
    supervisor = trial.supervisor() if trial else Supervisor(target=offline_worker)
    jobs = Jobs(supervisor=supervisor)
    jobs.prefetch = lambda *_: None
    warm = jobs.warm
    jobs.warm = lambda: None if getattr(supervisor, "quiet_staging", False) else warm()
    # Inject a fresh queue: don't migrate a checkout's legacy models.
    create = server.create_app
    server.create_app = lambda: create(jobs=jobs)
    start = webview.start
    completed = False

    def drive():
        nonlocal completed
        window = webview.windows[0]

        def record(phase, epoch_ms=0, offset=0):
            print(f"Settling {phase}", flush=True)
            if not epoch_ms:
                time.sleep(10)
            pipe.send((os.getpid(), window.native.Handle.ToInt64(), phase, epoch_ms, offset))
            if not pipe.poll(60) or not pipe.recv():
                raise RuntimeError(f"No sampler acknowledgement: {phase}")
            if phase.endswith("-minimized"):
                print(f"{phase}: {trim_access()}", flush=True)
            if phase in {"closed", "burst", "settled"}:
                stats = window.evaluate_js("window.previewStats()")
                print(f"{phase} preview lifecycle: {stats}", flush=True)
                expected = 1 if phase == "closed" else 4
                if stats["disposed"] != 7 * expected or len(stats["contexts"]) != expected:
                    raise RuntimeError("Unexpected number of discarded buffers or contexts")
                if not stats["detachedBytes"] or set(stats["contexts"]) - {"closed", "collected"}:
                    raise RuntimeError("Preview storage or audio context not released")

        try:
            run = trial.exercise if trial else exercise
            run(window, supervisor, tone, record)
            completed = True
        except Exception:
            traceback.print_exc()
        finally:
            window.destroy()

    webview.start = lambda **kwargs: start(func=drive, **kwargs)
    if trial:
        trial.epoch_ms = time.time_ns() // 1_000_000
        trial.start = time.monotonic()
    if desktop.main([]) or not completed:
        raise RuntimeError("Desktop probe did not finish")
    pipe.send(None)


def main(trial=None):
    if sys.platform != "win32":
        raise RuntimeError("Requires a real Windows desktop")
    with TemporaryDirectory(prefix="split-idle-", ignore_cleanup_errors=True) as temp:
        ctx = multiprocessing.get_context("spawn")
        reader, writer = ctx.Pipe()
        app = ctx.Process(target=desktop_run, args=(writer, Path(temp), trial))
        app.start()
        writer.close()
        try:
            while reader.poll(240):
                request = reader.recv()
                if request is None:
                    app.join(20)
                    if app.exitcode != 0:
                        raise RuntimeError(f"App did not exit cleanly: {app.exitcode}")
                    return
                pid, hwnd, phase, epoch_ms, offset = request
                if pid != app.pid:
                    raise RuntimeError("Unexpected desktop PID")
                subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-File",
                        HERE / "sample.ps1",
                        str(pid),
                        str(hwnd),
                        phase,
                        str(epoch_ms),
                        str(offset),
                    ],
                    timeout=55,
                    check=True,
                )
                reader.send(True)
            raise TimeoutError("Waiting for desktop probe")
        finally:
            reader.close()
            if app.is_alive():
                app.terminate()
                app.join(10)


if __name__ == "__main__":
    main()
