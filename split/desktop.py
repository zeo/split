"""Desktop entry: the web ui in a native window, served from a loopback port in this process."""

from __future__ import annotations

import asyncio
import http.client
import json
import multiprocessing
import os
import socket
import sys
import threading
import time
from pathlib import Path

from . import __version__, paths


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _hand_off(files: list[str]) -> bool:
    """Ask an already running Split to come forward and take these files. True if it answered."""
    try:
        info = json.loads(paths.instance_file().read_text())
        # straight to loopback: urllib would send the token through a system or environment proxy
        app = http.client.HTTPConnection(f"127.0.0.1:{info['port']}", timeout=3)
        try:
            app.request(
                "POST",
                "/api/focus",
                json.dumps({"paths": files}).encode(),
                {"content-type": "application/json", "x-split-token": info["token"]},
            )
            return 200 <= app.getresponse().status < 300
        finally:
            app.close()
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        return False


DYNAMIC_MODULES = (
    "audio_separator.separator",
    "audio_separator.separator.architectures.mdxc_separator",
    "audio_separator.separator.architectures.demucs_separator",
    *(("webview.platforms.edgechromium", "webview.platforms.winforms") if sys.platform == "win32" else ()),
)
DYNAMIC_PACKAGES = (
    "audio_separator.separator.uvr_lib_v5.roformer",
    "audio_separator.separator.uvr_lib_v5.demucs",
    "audio_separator.separator.roformer",
)


def self_test(report_path: str | None) -> int:
    """Smoke check for packaged builds: every heavy import resolves and ffmpeg runs."""
    import importlib
    import pkgutil
    import subprocess

    import torch

    from . import engine, server  # noqa: F401

    # the modules audio-separator and pywebview load by name, which the bundle must carry
    for name in DYNAMIC_MODULES:
        importlib.import_module(name)
    for name in DYNAMIC_PACKAGES:
        package = importlib.import_module(name)
        for module in pkgutil.iter_modules(package.__path__, f"{name}."):
            if not module.name.endswith(".__main__"):
                importlib.import_module(module.name)
    engine._silence_progress_bars()
    engine._speed_up_roformers()

    ffmpeg = subprocess.run([paths.ffmpeg_bin(), "-version"], capture_output=True, text=True, check=True)
    report = {
        "version": __version__,
        "torch": torch.__version__,
        "cuda": torch.cuda.is_available(),
        "ffmpeg": ffmpeg.stdout.splitlines()[0],
        "web": str(paths.web_dir()),
    }
    # windowed builds have no stdout, so the report can go to a file instead
    if report_path:
        Path(report_path).write_text(json.dumps(report))
    else:
        print(json.dumps(report))
    return 0


CUSTOM_CHROME = sys.platform == "win32"
EDGES = ("n", "s", "e", "w", "nw", "ne", "sw", "se")
# a blank first page, so the title bar setting below applies to the real page's navigation
BLANK = '<html><body style="margin:0;background:#0f1317"></body></html>'


def _round_corners(hwnd: int) -> None:
    import ctypes

    preference = ctypes.c_int(2)  # DWMWCP_ROUND
    ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(preference), ctypes.sizeof(preference))


def _follow_cursor(hwnd: int, edge: str, minimum: tuple[int, int]) -> None:
    """Move, or resize from an edge, until the button comes up, reading the cursor directly.

    The page holds the mouse capture inside the webview's own process, so the native
    sizing loop cannot take it over; polling sidesteps capture entirely
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    # GetAsyncKeyState reads physical buttons, so a left-handed mouse reports the right one
    button = 0x02 if user32.GetSystemMetrics(23) else 0x01  # SM_SWAPBUTTON, VK_RBUTTON, VK_LBUTTON
    rect, origin, cursor = wintypes.RECT(), wintypes.POINT(), wintypes.POINT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    user32.GetCursorPos(ctypes.byref(origin))
    left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
    last = None
    while user32.GetAsyncKeyState(button) & 0x8000:
        user32.GetCursorPos(ctypes.byref(cursor))
        dx, dy = cursor.x - origin.x, cursor.y - origin.y
        box = [left, top, right, bottom]
        if edge == "move":
            box = [left + dx, top + dy, right + dx, bottom + dy]
        if "w" in edge:
            box[0] = min(left + dx, right - minimum[0])
        if "e" in edge:
            box[2] = max(right + dx, left + minimum[0])
        if "n" in edge:
            box[1] = min(top + dy, bottom - minimum[1])
        if "s" in edge:
            box[3] = max(bottom + dy, top + minimum[1])
        if box != last:
            # SWP_NOZORDER | SWP_NOACTIVATE
            user32.SetWindowPos(hwnd, 0, box[0], box[1], box[2] - box[0], box[3] - box[1], 0x0004 | 0x0010)
            last = box
        time.sleep(1 / 120)


# long enough for the page's first requests after it loads, so only startup is left behind
LAUNCH_SETTLE_SECONDS = 5.0


def _trim_working_set(processes: tuple[int, ...] = ()) -> None:
    # startup-only pages (imports, clr jit, window setup) otherwise stay resident until memory
    # runs low; the commit charge is unchanged and pages still in use fault back in
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.SetProcessWorkingSetSize.argtypes = (wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t)
    everything = ctypes.c_size_t(-1)
    kernel32.SetProcessWorkingSetSize(kernel32.GetCurrentProcess(), everything, everything)
    for pid in processes:
        # a process that has exited in the meantime, or refuses, is skipped
        handle = kernel32.OpenProcess(0x0200, False, pid)  # PROCESS_SET_QUOTA
        if handle:
            kernel32.SetProcessWorkingSetSize(handle, everything, everything)
            kernel32.CloseHandle(handle)


def _view_processes() -> tuple[int, ...]:
    """Every webview2 process under this one: its browser process and the children it starts."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [
            ("size", wintypes.DWORD),
            ("usage", wintypes.DWORD),
            ("pid", wintypes.DWORD),
            ("heap", ctypes.c_size_t),
            ("module", wintypes.DWORD),
            ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD),
            ("priority", wintypes.LONG),
            ("flags", wintypes.DWORD),
            ("exe", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    walk = (wintypes.HANDLE, ctypes.POINTER(Entry))
    kernel32.Process32FirstW.argtypes = kernel32.Process32NextW.argtypes = walk
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    entry, children = Entry(size=ctypes.sizeof(Entry)), {}
    more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
    while more:
        if entry.exe.lower() == "msedgewebview2.exe":
            children.setdefault(entry.parent, []).append(entry.pid)
        more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    kernel32.CloseHandle(snapshot)
    # popping each parent once also ends the walk if a recycled pid makes a loop
    views, parents = [], [os.getpid()]
    while parents:
        found = children.pop(parents.pop(), [])
        views += found
        parents += found
    return tuple(views)


# no new request for this long: the window is open but unused
QUIET_SECONDS = 30.0


def _trim_when_quiet(app, trim=_trim_working_set, delay: float = QUIET_SECONDS):
    """Wrap the asgi app to trim the working set once after each `delay` seconds without a request."""
    pending = None

    async def quiet(scope, receive, send):
        nonlocal pending
        if scope["type"] == "http":
            if pending is not None:
                pending.cancel()
            pending = asyncio.get_running_loop().call_later(delay, trim)
        await app(scope, receive, send)

    return quiet


# long enough for the work webview2 does as the page hides or its target drops, which
# faults trimmed pages straight back in
VIEW_SETTLE_SECONDS = 5.0


def _trim_view() -> None:
    _trim_working_set(_view_processes())


def _lighten_when_idle(form, view, trim=_trim_view):
    """Ask webview2 for its low memory target while minimized or resting; returns the page's rest switch.

    Once the window has been quiet for a few seconds, this process and every webview2
    process are also trimmed: the low target reaches only the renderer, and hiding the
    page on minimize faults pages back into it
    """
    # the form's own Resize runs on the ui thread in order, unlike pywebview's threaded
    # minimized and restored events; webview2 does not go back to normal by itself
    from Microsoft.Web.WebView2.Core import CoreWebView2MemoryUsageTargetLevel as Level
    from System import NotImplementedException
    from System.Windows.Forms import FormWindowState

    low = minimized = resting = False
    pending = None

    def trim_later() -> None:
        nonlocal pending
        if pending is not None:
            pending.cancel()
        pending = threading.Timer(VIEW_SETTLE_SECONDS, trim)
        pending.daemon = True
        pending.start()

    def settle() -> None:
        nonlocal low, pending
        quiet = minimized or resting
        if not quiet and pending is not None:
            pending.cancel()
            pending = None
        core = view.CoreWebView2
        if quiet == low or core is None:
            return
        try:
            core.MemoryUsageTargetLevel = Level.Low if quiet else Level.Normal
        except NotImplementedException:
            # runtimes without ICoreWebView2_19 keep their usual footprint
            return
        low = quiet

    def resize(*_) -> None:
        nonlocal minimized
        now = form.WindowState == FormWindowState.Minimized
        if now and not minimized:
            trim_later()
        minimized = now
        settle()

    def rest(on: bool) -> None:
        nonlocal resting
        if on and not resting and not minimized:
            trim_later()
        resting = on
        settle()

    form.Resize += resize
    return lambda on: _on_ui(form, lambda: rest(on))


def _on_ui(form, action) -> None:
    from System import Action

    form.Invoke(Action(action))


class Bridge:
    """Native dialogs and window chrome for the page; everything else goes through the HTTP API."""

    # pywebview exposes every public attribute to the page and walks it recursively,
    # so the window handle has to stay private
    def __init__(self) -> None:
        self._window = None
        self._hwnd = 0
        self._maximized = False
        self._minimum = (0, 0)
        self._title_bar = False
        self._rest = None

    def chrome(self) -> dict:
        return {"custom": CUSTOM_CHROME, "maximized": self._maximized, "titleBar": self._title_bar}

    def pick_files(self) -> list[str]:
        import webview

        from .media import EXTENSIONS

        audio = f"Audio and video ({';'.join(f'*.{e}' for e in EXTENSIONS)})"
        chosen = self._window.create_file_dialog(
            webview.FileDialog.OPEN, allow_multiple=True, file_types=(audio, "All files (*.*)")
        )
        return list(chosen or [])

    def pick_folder(self) -> str | None:
        import webview

        chosen = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        return chosen[0] if chosen else None

    def rest(self, on: bool) -> None:
        # the page has been silent and untouched for a while, or is back in use
        if self._rest:
            self._rest(bool(on))

    def window_resize(self, edge: str) -> None:
        if self._hwnd and edge in EDGES and not self._maximized:
            _follow_cursor(self._hwnd, edge, self._minimum)

    def window_move(self) -> None:
        # only for webview runtimes too old to run the title bar natively
        if self._hwnd and not self._maximized:
            _follow_cursor(self._hwnd, "move", self._minimum)

    def window_minimize(self) -> None:
        self._window.minimize()

    def window_toggle(self) -> None:
        if self._maximized:
            self._window.restore()
        else:
            self._window.maximize()

    def window_close(self) -> None:
        self._window.destroy()

    def _attach(self, window, url: str, trim=_trim_working_set if sys.platform == "win32" else None) -> None:
        self._window = window
        pending = [url]
        settle = [trim] if trim else []

        def fit_maximize() -> None:
            # a borderless form maximizes over the taskbar unless told where the work area ends;
            # the bounds are relative to the monitor the window is on
            from System.Drawing import Rectangle
            from System.Windows.Forms import Screen

            form = window.native
            screen = Screen.FromHandle(form.Handle)
            area, bounds = screen.WorkingArea, screen.Bounds
            form.MaximizedBounds = Rectangle(area.X - bounds.X, area.Y - bounds.Y, area.Width, area.Height)

        def title_bar() -> None:
            # lets css app-region: drag mark the title bar, so windows itself runs the move:
            # snap, shake, the system menu and double-click to maximize come with it
            try:
                window.native.browser.webview.CoreWebView2.Settings.IsNonClientRegionSupportEnabled = True
                self._title_bar = True
            except AttributeError:
                self._title_bar = False

        def shown() -> None:
            if not CUSTOM_CHROME:
                return
            form = window.native
            self._hwnd = int(form.Handle.ToInt64())
            self._minimum = (form.MinimumSize.Width, form.MinimumSize.Height)
            _round_corners(self._hwnd)
            _on_ui(form, fit_maximize)
            form.LocationChanged += lambda *_: fit_maximize()
            self._rest = _lighten_when_idle(form, form.browser.webview)

        def loaded() -> None:
            if not pending:
                if settle:
                    timer = threading.Timer(LAUNCH_SETTLE_SECONDS, settle.pop())
                    timer.daemon = True
                    timer.start()
                return
            if CUSTOM_CHROME:
                _on_ui(window.native, title_bar)
            window.load_url(pending.pop())

        def state(maximized: bool) -> None:
            self._maximized = maximized
            window.evaluate_js(f"window.splitChrome && window.splitChrome({str(maximized).lower()})")

        window.events.shown += shown
        window.events.loaded += loaded
        window.events.maximized += lambda: state(True)
        window.events.restored += lambda: state(False)


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    args = list(sys.argv[1:] if argv is None else argv)
    paths.log_to_file_if_headless("split")
    if "--self-test" in args:
        index = args.index("--self-test")
        return self_test(args[index + 1] if index + 1 < len(args) else None)
    files = [str(Path(a).resolve()) for a in args if not a.startswith("-") and Path(a).exists()]
    if _hand_off(files):
        return 0

    import logging

    import webview
    from webview.dom import DOMEventHandler
    from webview.errors import JavascriptException

    from .server import create_app, http_server

    paths.expose_ffmpeg()
    port = _free_port()
    app = create_app()
    startup_complete = threading.Event()
    served = _trim_when_quiet(app) if sys.platform == "win32" else app
    server = http_server(served, port=port, startup_complete=startup_complete)

    def serve() -> None:
        try:
            server.run()
        finally:
            # Even a failure before Uvicorn enters its main loop ends the wait.
            startup_complete.set()

    thread = threading.Thread(target=serve, name="split-http", daemon=True)
    thread.start()
    if not startup_complete.wait(30) or not server.started or server.should_exit or not thread.is_alive():
        return 1

    instance = paths.instance_file()
    instance.write_text(json.dumps({"pid": os.getpid(), "port": port, "token": app.state.token}))

    bridge = Bridge()
    # The first snapshot may already carry files from this launch.
    url = f"http://127.0.0.1:{port}/#launch"
    window = webview.create_window(
        "split",
        html=BLANK,
        js_api=bridge,
        width=1320,
        height=860,
        min_size=(980, 640),
        background_color="#0f1317",
        text_select=False,
        frameless=CUSTOM_CHROME,
        easy_drag=False,
        # scripted runs drive the app over its api without putting a window on screen
        hidden=os.environ.get("SPLIT_WINDOW") == "hidden",
    )
    bridge._attach(window, url)
    app.state.focus = lambda: (window.restore(), window.show())
    app.state.quit = window.destroy
    if files:
        app.state.open_files(files)

    def on_drop(event: dict) -> None:
        dropped = [f.get("pywebviewFullPath") for f in event.get("dataTransfer", {}).get("files", [])]
        app.state.open_files([p for p in dropped if p])

    def wire_events() -> None:
        try:
            window.evaluate_js(
                'if (!document) throw new Error("Element with pywebview-id document not found", '
                '{ cause: "ELEMENT_NOT_FOUND" }); '
                'document.addEventListener("dragover", function (event) { event.preventDefault(); }); null;'
            )
        except JavascriptException as exc:
            logger = logging.getLogger("pywebview")
            if exc.args[0].get("cause") == "ELEMENT_NOT_FOUND":
                logger.warning("Element with id document has been removed")
            else:
                logger.exception(exc)
        window.dom.document.events.drop += DOMEventHandler(on_drop, prevent_default=True)

    window.events.loaded += wire_events
    # zip and save links are downloads, which pywebview cancels unless allowed; each opens a save dialog
    webview.settings["ALLOW_DOWNLOADS"] = True
    try:
        webview.start(
            gui="edgechromium" if sys.platform == "win32" else None,
            private_mode=False,
            storage_path=str(paths.data_root() / "webview"),
            # winforms only takes .ico; the other backends want an image file
            icon=str(
                paths.bundle_dir() / "assets" / ("icon.ico" if sys.platform == "win32" else "icon-1024.png")
            ),
        )
    finally:
        instance.unlink(missing_ok=True)
        server.should_exit = True
        thread.join(15)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
