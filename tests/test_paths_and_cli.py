import errno
import hashlib
import http.client
import http.server
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from split import catalog, cli, desktop, media, paths, weights


def test_data_root_follows_split_home(isolated_home):
    assert paths.data_root() == isolated_home
    assert paths.models_dir() == isolated_home / "models"
    assert paths.models_dir().is_dir()


def test_web_dir_has_the_ui():
    assert (paths.web_dir() / "index.html").is_file()


def test_stem_names_are_numbered_until_nothing_is_overwritten(tmp_path):
    first = paths.free_stem_names(tmp_path, "song", ["vocals", "drums"], "wav")
    assert first == {"vocals": tmp_path / "song - vocals.wav", "drums": tmp_path / "song - drums.wav"}
    first["drums"].write_bytes(b"x")
    assert (
        paths.free_stem_names(tmp_path, "song", ["vocals", "drums"], "wav")["vocals"].name
        == "song (2) - vocals.wav"
    )
    (tmp_path / "song (2) - vocals.wav").write_bytes(b"x")
    assert paths.free_stem_names(tmp_path, "song", ["vocals"], "wav")["vocals"].name == "song - vocals.wav"
    assert (
        paths.free_stem_names(tmp_path, "song", ["vocals", "drums"], "wav")["drums"].name
        == "song (3) - drums.wav"
    )


def test_legacy_models_move_and_old_cache_goes(tmp_path, monkeypatch):
    legacy = tmp_path / "models_cache"
    legacy.mkdir()
    (legacy / "BS-Roformer-SW.yaml").write_text("kept")
    (legacy / "old_model.ckpt").write_text("dropped")
    monkeypatch.setattr(paths, "legacy_model_dirs", lambda: [legacy])
    assert paths.migrate_legacy_models(catalog.file_names()) == 1
    assert (paths.models_dir() / "BS-Roformer-SW.yaml").read_text() == "kept"
    assert not (paths.models_dir() / "old_model.ckpt").exists()
    assert not legacy.exists()


def test_weights_trust_only_matching_bytes(monkeypatch):
    payload = b"weights"
    pinned = catalog.WeightFile(
        "tiny.ckpt", "https://example.com/tiny.ckpt", len(payload), hashlib.sha256(payload).hexdigest()
    )
    model = catalog.Model(
        "tiny", "Tiny", "me", "roformer", (pinned,), {"vocals": "vocals"}, "MIT", "https://x"
    )
    assert weights.missing_files(model) == [pinned]
    weights.file_path(pinned).write_bytes(payload)
    assert weights.missing_files(model) == []
    weights.file_path(pinned).write_bytes(b"wrongs!")
    assert weights.missing_files(model) == [pinned]


def test_cli_lists_models(capsys):
    assert cli.main(["models"]) == 0
    out = capsys.readouterr().out
    assert "band6" in out and "BS-RoFormer SW" in out
    assert "Aggressive" in out


def test_cli_lists_models_without_loading_audio_libraries():
    # A fresh interpreter keeps the suite's own imports out of the measurement.
    script = """
import sys
sys.modules["numpy"] = sys.modules["soundfile"] = None
from split.cli import main
raise SystemExit(main(["models"]))
"""
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True)


def test_scanning_paths_defers_audio_imports_until_mixdown(tmp_path):
    source = tmp_path / "song.wav"
    source.touch()
    script = """
import sys
from pathlib import Path

sys.modules["numpy"] = sys.modules["soundfile"] = None
from split import engine, media

source = Path(sys.argv[1])
assert media.collect([source.parent]) == [source]
dest = source.with_name("mix.wav")
try:
    media.mixdown([source], dest, [1.0])
except ModuleNotFoundError as error:
    assert error.name == "numpy"
else:
    raise AssertionError("mixdown needs the sample libraries")
assert not dest.exists()
"""
    subprocess.run([sys.executable, "-c", script, str(source)], check=True)


def test_cli_rejects_unknown_stems(tmp_path, capsys):
    song = tmp_path / "a.wav"
    song.write_bytes(b"x")
    assert cli.main(["separate", str(song), "--task", "vocals", "--stems", "drums"]) == 2
    assert "Vocals stems are" in capsys.readouterr().err


def test_cli_rejects_missing_inputs(tmp_path, capsys):
    assert cli.main(["separate", str(tmp_path / "gone.wav")]) == 2
    assert "does not exist" in capsys.readouterr().err


def test_cli_rejects_unknown_tier(tmp_path):
    song = tmp_path / "a.wav"
    song.write_bytes(b"x")
    assert cli.main(["separate", str(song), "--task", "band6", "--tier", "fast"]) == 2


def test_cli_takes_tier_labels_from_the_app(tmp_path, monkeypatch, capsys):
    song = tmp_path / "a.wav"
    song.write_bytes(b"x")
    monkeypatch.setattr(media, "collect", lambda inputs: [])
    assert cli.main(["separate", str(song), "--task", "denoise", "--tier", "Aggressive"]) == 2
    assert "no audio" in capsys.readouterr().err
    assert cli.main(["separate", str(song), "--task", "denoise", "--tier", "loud"]) == 2
    assert "Denoise tiers are: mild, best, strong" in capsys.readouterr().err


def test_cli_keeps_going_when_a_model_exits(tmp_path, monkeypatch, capsys):
    from split import engine

    class Runner:
        def __init__(self):
            self.device = {"name": "CPU"}

        def separate(self, request, emit):
            raise SystemExit(1)

    song = tmp_path / "a.wav"
    song.write_bytes(b"x")
    monkeypatch.setattr(engine, "Runner", Runner)
    monkeypatch.setattr(cli.paths, "expose_ffmpeg", lambda: None)
    assert cli.main(["separate", str(song), "-o", str(tmp_path / "out")]) == 1
    assert "A model failed to load" in capsys.readouterr().err


def test_cli_rejects_an_output_file_before_loading_models(tmp_path, monkeypatch, capsys):
    from split import engine

    song = tmp_path / "song.wav"
    song.write_bytes(b"input")
    monkeypatch.setattr(engine, "Runner", lambda: pytest.fail("should not start the engine"))
    assert cli.main(["separate", str(song), "-o", str(song)]) == 2
    assert "output folder" in capsys.readouterr().err
    assert song.read_bytes() == b"input"


@pytest.mark.parametrize("unsupported", [None, errno.EXDEV, errno.EOPNOTSUPP])
def test_export_file_copy_continues_after_a_short_kernel_copy(tmp_path, monkeypatch, unsupported):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    original = bytes(range(251)) * 3000
    source = source_dir / "vocals.wav"
    source.write_bytes(original)
    occupied = tmp_path / "song - vocals.wav"
    occupied.write_bytes(b"existing file")
    calls = []

    def copy_range(src, dst, count):
        calls.append(count)
        if len(calls) == 1:
            return os.write(dst, os.read(src, 73))
        if unsupported is not None:
            raise OSError(unsupported, "kernel copy unavailable")
        return 0  # Some filesystems give up before EOF without setting errno.

    monkeypatch.setattr(paths.os, "copy_file_range", copy_range, raising=False)
    targets = paths.export_stems(source_dir, {"vocals": source.name}, tmp_path, "song", "wav")
    exported = targets["vocals"]
    assert calls == [16 << 20, 16 << 20]
    assert exported.name == "song (2) - vocals.wav"
    assert exported.read_bytes() == original
    assert occupied.read_bytes() == b"existing file"
    exported.write_bytes(b"changed the exported file")
    assert source.read_bytes() == original


def test_export_kernel_copy_rolls_back_the_song_on_a_write_failure(tmp_path, monkeypatch):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    sources = {"vocals": "v.wav", "drums": "d.wav"}
    for stem, name in sources.items():
        (source_dir / name).write_bytes(stem.encode())
    calls = 0

    def copy_range(src, dst, count):
        nonlocal calls
        calls += 1
        if calls < 3:
            return os.write(dst, os.read(src, count))
        if calls == 3:
            return os.write(dst, os.read(src, 1))
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(paths.os, "copy_file_range", copy_range, raising=False)
    with pytest.raises(OSError, match="disk full"):
        paths.export_stems(source_dir, sources, tmp_path, "song", "wav")
    assert calls == 4
    assert list(tmp_path.iterdir()) == [source_dir]
    for stem, name in sources.items():
        assert (source_dir / name).read_bytes() == stem.encode()


@pytest.mark.parametrize("copy_only", [False, True])
def test_cli_rolls_back_a_failed_export_and_finishes_the_batch(tmp_path, monkeypatch, capsys, copy_only):
    from split import engine

    class Runner:
        def separate(self, request, emit):
            work = Path(request["job_dir"])
            (work / "vocals.wav").write_bytes(b"vocals")
            if Path(request["source"]).name != "bad.wav":
                (work / "instrumental.wav").write_bytes(b"instrumental")
            return {"outputs": {"vocals": "vocals.wav", "instrumental": "instrumental.wav"}}

    def unsupported(*args):
        raise OSError("no hard links on this drive")

    if copy_only:
        monkeypatch.setattr(Path, "hardlink_to", unsupported)
    monkeypatch.setattr(engine, "Runner", Runner)
    bad, good, folder = tmp_path / "bad.wav", tmp_path / "good.wav", tmp_path / "out"
    bad.touch()
    good.touch()
    assert cli.main(["separate", str(bad), str(good), "-o", str(folder), "--json"]) == 1
    failed, done = map(json.loads, capsys.readouterr().out.splitlines())
    assert failed["file"] == str(bad) and failed["error"]
    assert done["file"] == str(good)
    assert sorted(folder.iterdir()) == sorted(Path(path) for path in done["outputs"].values())
    assert (folder / "good - vocals.wav").read_bytes() == b"vocals"
    assert (folder / "good - instrumental.wav").read_bytes() == b"instrumental"


def test_cli_parser_knows_every_task():
    parser = cli.build_parser()
    for task in catalog.TASKS:
        assert parser.parse_args(["separate", "x.wav", "-t", task]).task == task
    with pytest.raises(SystemExit):
        parser.parse_args(["separate", "x.wav", "-t", "orchestra"])


def test_cli_parses_lead_back_and_mode():
    parser = cli.build_parser()
    args = parser.parse_args(["separate", "x.wav", "--lead-back", "--mode", "deep"])
    assert args.lead_back and args.mode == "deep"
    assert parser.parse_args(["separate", "x.wav"]).mode == "balanced"
    with pytest.raises(SystemExit):
        parser.parse_args(["separate", "x.wav", "--mode", "loud"])


def test_cli_lead_back_widens_the_vocal_stems(tmp_path, capsys):
    song = tmp_path / "a.wav"
    song.write_bytes(b"x")
    assert cli.main(["separate", str(song), "--lead-back", "--stems", "vocals"]) == 2
    assert "lead, back, instrumental" in capsys.readouterr().err


def test_cli_waits_its_turn_while_the_app_is_separating(tmp_path, monkeypatch, capsys):
    statuses = ["running"]

    class State(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"jobs": [{"status": s} for s in statuses]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    song = tmp_path / "a.wav"
    song.write_bytes(b"x")
    # nothing listens on the discard port, so a check sent through the proxy would miss the busy app
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setattr(media, "collect", lambda inputs: [song])
    monkeypatch.setattr(cli.paths, "expose_ffmpeg", lambda: (_ for _ in ()).throw(RuntimeError("ran")))
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), State) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        paths.instance_file().parent.mkdir(parents=True, exist_ok=True)
        app = {"pid": 1, "port": server.server_address[1], "token": "t"}
        paths.instance_file().write_text(json.dumps(app))
        assert cli.main(["separate", str(song)]) == 2
        assert "app is separating" in capsys.readouterr().err
        statuses[0] = "done"
        with pytest.raises(RuntimeError, match="ran"):
            cli.main(["separate", str(song)])
        server.shutdown()
    paths.instance_file().write_text(json.dumps({"port": 1, "token": "t"}))
    with pytest.raises(RuntimeError, match="ran"):
        cli.main(["separate", str(song)])


def test_hand_off_goes_straight_to_the_open_app_whatever_the_proxy(tmp_path, monkeypatch):
    received = []

    class App(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            received.append((self.path, self.headers["x-split-token"], body))
            self.send_response(200 if self.headers["x-split-token"] == "t" else 403)
            self.end_headers()

        def log_message(self, *args):
            pass

    # nothing listens on the discard port, so a request sent through the proxy would fail
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    song = str(tmp_path / "a.wav")
    instance = paths.instance_file()
    instance.parent.mkdir(parents=True, exist_ok=True)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), App) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        record = {"pid": 1, "port": server.server_address[1], "token": "t"}
        instance.write_text(json.dumps(record))
        assert desktop._hand_off([song])
        instance.write_text(json.dumps(record | {"token": "stale"}))
        assert not desktop._hand_off([])
        server.shutdown()
    assert received == [("/api/focus", "t", {"paths": [song]}), ("/api/focus", "stale", {"paths": []})]
    instance.write_text(json.dumps(record))
    assert not desktop._hand_off([song])
    instance.write_text(json.dumps(record | {"port": None}))
    assert not desktop._hand_off([song])
    instance.unlink()
    assert not desktop._hand_off([song])


@pytest.mark.parametrize("record", [None, "{", '{"port": 1}', '{"port": null}'])
def test_cli_busy_check_does_not_import_the_queue(record, monkeypatch):
    instance = paths.instance_file()
    if record is not None:
        instance.parent.mkdir(parents=True, exist_ok=True)
        instance.write_text(record)
    monkeypatch.setitem(sys.modules, "split.jobs", None)
    assert not cli._app_busy()


def test_cli_counts_the_same_statuses_as_active_as_the_queue():
    from split import jobs

    assert cli.ACTIVE == jobs.ACTIVE


@pytest.mark.parametrize("visible_at_read", [True, False])
@pytest.mark.parametrize(
    ("body", "busy"),
    [
        (b'{"jobs":[{"status":"running"}]}', True),
        (b'{"jobs_active":true}', True),
        (b'{"jobs_active":false}', False),
    ],
)
def test_cli_busy_uses_one_snapshot_if_a_desktop_starts_during_the_check(
    visible_at_read, body, busy, monkeypatch
):
    instance = paths.instance_file()
    instance.parent.mkdir(parents=True, exist_ok=True)
    read = Path.read_text
    reads = []
    probes = []

    def read_at_start(path, *args, **kwargs):
        if path != instance:
            return read(path, *args, **kwargs)
        reads.append(path)
        if visible_at_read:
            instance.write_text('{"port": 32123}')
        try:
            return read(path, *args, **kwargs)
        finally:
            if not visible_at_read:
                instance.write_text('{"port": 32123}')

    class App:
        def __init__(self, host, *, timeout):
            probes.append((host, timeout))

        def request(self, method, url):
            probes.append((method, url))

        def getresponse(self):
            reply = io.BytesIO(body)
            reply.status = 200
            return reply

        def close(self):
            pass

    monkeypatch.setattr(Path, "read_text", read_at_start)
    monkeypatch.setattr(http.client, "HTTPConnection", App)
    assert cli._app_busy() is (visible_at_read and busy)
    assert reads == [instance]
    expected = [("127.0.0.1:32123", 3), ("GET", "/api/state?job_activity=true")]
    assert probes == (expected if visible_at_read else [])


def test_minimized_or_resting_window_asks_webview2_for_its_low_memory_target(monkeypatch):
    from types import SimpleNamespace

    class NotImplementedException(Exception):
        pass

    level = SimpleNamespace(Low="low", Normal="normal")
    stubs = {
        "Microsoft": {},
        "Microsoft.Web": {},
        "Microsoft.Web.WebView2": {},
        "Microsoft.Web.WebView2.Core": {"CoreWebView2MemoryUsageTargetLevel": level},
        "System": {"NotImplementedException": NotImplementedException},
        "System.Windows": {},
        "System.Windows.Forms": {"FormWindowState": SimpleNamespace(Minimized="minimized")},
    }
    for name, attributes in stubs.items():
        monkeypatch.setitem(sys.modules, name, SimpleNamespace(**attributes))

    class Event(list):
        def __iadd__(self, handler):
            self.append(handler)
            return self

    class Core:
        def __init__(self, supported=True):
            self.supported, self.levels = supported, []

        def __setattr__(self, name, value):
            if name != "MemoryUsageTargetLevel":
                return super().__setattr__(name, value)
            if not self.supported:
                raise NotImplementedException
            self.levels.append(value)

    timers = []

    class Timer:
        def __init__(self, delay, action):
            self.delay, self.action = delay, action
            self.daemon = self.started = self.cancelled = False
            timers.append(self)

        def start(self):
            self.started = True

        def cancel(self):
            self.cancelled = True

    def waiting():
        return [t for t in timers if t.started and not t.cancelled]

    def fire():
        for timer in timers:
            if timer.started and not timer.cancelled:
                timer.cancelled = True
                timer.action()

    form, view = SimpleNamespace(Resize=Event(), WindowState="normal"), SimpleNamespace(CoreWebView2=None)

    def to(state):
        form.WindowState = state
        for handler in form.Resize:
            handler(form, None)

    monkeypatch.setattr(desktop, "_on_ui", lambda form, action: action())
    monkeypatch.setattr(desktop.threading, "Timer", Timer)
    trims = []
    rest = desktop._lighten_when_idle(form, view, trim=lambda: trims.append(form.WindowState))
    # the webview is not ready yet: nothing to set, but the process is still trimmed once it settles
    to("minimized")
    assert [(t.delay, t.daemon) for t in timers] == [(desktop.VIEW_SETTLE_SECONDS, True)] and not trims
    fire()
    assert trims == ["minimized"]
    view.CoreWebView2 = core = Core()
    for state in ("normal", "minimized", "minimized", "maximized", "normal", "minimized", "normal"):
        to(state)
    assert core.levels == ["low", "normal", "low", "normal"]
    # coming back before the window settles leaves everything resident
    assert not waiting()
    # a rest overlapping a minimize keeps the low target until both have ended
    for step in (lambda: rest(True), lambda: to("minimized"), lambda: to("normal"), lambda: rest(False)):
        step()
    assert core.levels == ["low", "normal", "low", "normal", "low", "normal"]
    rest(False)
    assert len(core.levels) == 6 and not waiting()
    # the minimize after a rest starts the wait again, so the trim follows the page hiding
    rest(True)
    to("minimized")
    rest(False)
    assert len(waiting()) == 1
    fire()
    to("normal")
    rest(True)
    rest(True)
    fire()
    assert trims == ["minimized", "minimized", "normal"]
    rest(False)
    view.CoreWebView2 = Core(supported=False)
    to("minimized")
    fire()
    to("normal")
    # once per quiet spell, even where the runtime has no memory target
    assert trims == ["minimized", "minimized", "normal", "minimized"]


def test_bridge_passes_the_page_rest_to_the_window_once_shown():
    bridge = desktop.Bridge()
    bridge.rest(True)
    switched = []
    bridge._rest = switched.append
    bridge.rest(1)
    bridge.rest(0)
    assert switched == [True, False]


def test_app_page_trims_the_working_set_once_after_launch_settles(monkeypatch):
    from types import SimpleNamespace

    class Event(list):
        def __iadd__(self, handler):
            self.append(handler)
            return self

    timers = []

    class Timer:
        def __init__(self, delay, action):
            self.delay, self.action, self.daemon, self.started = delay, action, False, False
            timers.append(self)

        def start(self):
            self.started = True

    monkeypatch.setattr(desktop, "CUSTOM_CHROME", False)
    monkeypatch.setattr(desktop.threading, "Timer", Timer)
    events = SimpleNamespace(shown=Event(), loaded=Event(), maximized=Event(), restored=Event())
    urls = []
    window = SimpleNamespace(events=events, load_url=urls.append)
    trims = []
    desktop.Bridge()._attach(window, "http://127.0.0.1:1/#launch", trim=lambda: trims.append(True))

    def load():
        for handler in events.loaded:
            handler()

    # the blank first page only hands over to the app page
    load()
    assert urls == ["http://127.0.0.1:1/#launch"] and not timers
    for _ in range(3):
        load()
    assert [(t.delay, t.daemon, t.started) for t in timers] == [(desktop.LAUNCH_SETTLE_SECONDS, True, True)]
    assert not trims
    timers[0].action()
    assert trims == [True]


def test_each_quiet_spell_after_a_request_trims_the_working_set_once(monkeypatch):
    import asyncio

    class Handle:
        def __init__(self, delay, action):
            self.delay, self.action, self.cancelled = delay, action, False

        def cancel(self):
            self.cancelled = True

    handles = []

    class Loop:
        def call_later(self, delay, action):
            handles.append(Handle(delay, action))
            return handles[-1]

    monkeypatch.setattr(desktop.asyncio, "get_running_loop", Loop)
    served, trims = [], []

    async def app(scope, receive, send):
        served.append(scope["type"])

    quiet = desktop._trim_when_quiet(app, trim=lambda: trims.append(True))

    def call(kind):
        asyncio.run(quiet({"type": kind}, None, None))

    # startup and shutdown are not requests
    call("lifespan")
    assert not handles
    for _ in range(3):
        call("http")
    # each request pushes the trim back
    assert [(h.delay, h.cancelled) for h in handles] == [(desktop.QUIET_SECONDS, True)] * 2 + [
        (desktop.QUIET_SECONDS, False)
    ]
    handles[-1].action()
    call("http")
    assert trims == [True] and handles[2].cancelled and not handles[3].cancelled
    assert served == ["lifespan"] + ["http"] * 4
