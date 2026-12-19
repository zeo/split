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


def view_trim_probe():
    """What each way of emptying a WebView2 process's working set returns, and what it leaves.

    Runs after the last minimized sample, so the trims it makes never reach a sampled phase
    """
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t)
            for name in ("peak", "ws", "qpp", "qp", "qnpp", "qnp", "pagefile", "peakpagefile")
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.SetProcessWorkingSetSize.argtypes = (wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t)
    kernel32.K32EmptyWorkingSet.argtypes = (wintypes.HANDLE,)
    kernel32.K32GetProcessMemoryInfo.argtypes = (wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD)
    kernel32.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    size, flag = ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(wintypes.DWORD)
    kernel32.GetProcessWorkingSetSizeEx.argtypes = (wintypes.HANDLE, size, size, flag)

    def call(function, *args):
        return f"{bool(function(*args))}/{ctypes.get_last_error()}"

    def resident(handle):
        counters = Counters(cb=ctypes.sizeof(Counters))
        if not kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return f"error {ctypes.get_last_error()}"
        return f"{counters.ws / 2**20:.1f}"

    listing = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process | Where-Object Name -eq 'msedgewebview2.exe' | "
            "ForEach-Object { '{0} {1}' -f $_.ProcessId, $_.ParentProcessId }",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    children = {}
    for pid, parent in zip(map(int, listing[::2]), map(int, listing[1::2]), strict=True):
        children.setdefault(parent, []).append(pid)
    views, parents = [], [os.getpid()]
    while parents:
        found = children.pop(parents.pop(), [])
        views += found
        parents += found
    everything = ctypes.c_size_t(-1)
    lines = []
    for pid in views:
        handle = kernel32.OpenProcess(0x1000 | 0x0200, False, pid)  # QUERY_LIMITED_INFORMATION, SET_QUOTA
        if not handle:
            lines.append(f"{pid} open refused {ctypes.get_last_error()}")
            continue
        jobbed, low, high, flags = wintypes.BOOL(), ctypes.c_size_t(), ctypes.c_size_t(), wintypes.DWORD()
        job = call(kernel32.IsProcessInJob, handle, None, ctypes.byref(jobbed))
        bounds = (ctypes.byref(low), ctypes.byref(high), ctypes.byref(flags))
        limits = call(kernel32.GetProcessWorkingSetSizeEx, handle, *bounds)
        before = resident(handle)
        sized = call(kernel32.SetProcessWorkingSetSize, handle, everything, everything)
        after_size = resident(handle)
        emptied = call(kernel32.K32EmptyWorkingSet, handle)
        after_empty = resident(handle)
        time.sleep(2)
        lines.append(
            f"{pid} job {job} in {bool(jobbed.value)}; limits {limits} min {low.value} max {high.value} "
            f"flags {flags.value}; ws MiB {before}, SetProcessWorkingSetSize {sized} -> {after_size}, "
            f"EmptyWorkingSet {emptied} -> {after_empty}, 2 s later {resident(handle)}"
        )
        kernel32.CloseHandle(handle)
    return "\n".join(lines)


def check_preview_lifecycle(window, phase):
    stats = window.evaluate_js("window.previewStats()")
    print(f"{phase} preview lifecycle: {stats}", flush=True)
    expected = 1 if phase == "closed" else 4
    if stats["disposed"] != 7 * expected or len(stats["contexts"]) != expected:
        raise RuntimeError("Unexpected number of discarded buffers or contexts")
    if not stats["detachedBytes"] or set(stats["contexts"]) - {"closed", "collected"}:
        raise RuntimeError("Preview storage or audio context not released")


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
        if phase == "settled":
            # Same sampling interval, no window action or JavaScript. Compare this visible
            # control to the subsequent minimize, not just to the earlier settled sample.
            record("settled-control")
        window.minimize()
        record(phase + "-minimized")
        start = time.monotonic()
        window.restore()
        expect("document.visibilityState === 'visible'")
        js("document.querySelector('#open-help').click()")
        expect("document.querySelector('#help-sheet').open")
        print(f"{phase}: restore to help dialog {(time.monotonic() - start) * 1000:.0f} ms", flush=True)
        js("document.querySelector('#help-sheet').close()")
        if phase == "settled":
            # A JS probe forces a WebView2 round trip. Do not wake it between the
            # settled, visible-control and minimized samples (or during restore timing).
            check_preview_lifecycle(window, phase)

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
            if phase == "settled-minimized":
                print(f"{phase} WebView2 trims:\n{view_trim_probe()}", flush=True)
            if phase in {"closed", "burst"}:
                check_preview_lifecycle(window, phase)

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
