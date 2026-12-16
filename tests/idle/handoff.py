"""Cost of talking to a running Split from a second process: opening a file, and the CLI's queue check.

A stand-in app (the real server, worker never started) listens on loopback and leaves its
instance record. Each trial is a fresh interpreter. A hand-off trial runs
`desktop.main([file])`, which must hand the file to the app and exit; a busy-check trial runs
`cli._app_busy()`, which `split separate` asks before it loads a model, and must find the
queue empty. It prints the median of each kind of trial as JSON.

    python tests/idle/handoff.py [--trials 20]

Linux also reports peak and anonymous RSS from /proc.
"""

import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPORT = r"""
done = time.perf_counter()
times = os.times()
status = {}
if os.path.exists("/proc/self/status"):
    for line in open("/proc/self/status"):
        key, _, value = line.partition(":")
        if key in ("VmHWM", "RssAnon"):
            status[key] = int(value.split()[0])
print(code, (imported - started) * 1000, (done - imported) * 1000, (times.user + times.system) * 1000,
      status.get("VmHWM"), status.get("RssAnon"), len(sys.modules))
"""
TRIALS = {
    "hand_off": r"""
import os, sys, time
started = time.perf_counter()
from split import desktop
imported = time.perf_counter()
code = desktop.main([sys.argv[1]])
"""
    + REPORT,
    "busy_check": r"""
import os, sys, time
started = time.perf_counter()
from split import cli
imported = time.perf_counter()
code = int(cli._app_busy())
"""
    + REPORT,
}
FIELDS = ("import_ms", "request_ms", "cpu_ms", "peak_kib", "anon_kib", "modules")


def main() -> None:
    trials = int(sys.argv[sys.argv.index("--trials") + 1]) if "--trials" in sys.argv else 20
    with tempfile.TemporaryDirectory(prefix="split-handoff-") as home:
        os.environ["SPLIT_HOME"] = home
        from split import paths, server
        from split.jobs import Jobs, Supervisor

        class Retired(Supervisor):
            def ensure(self):
                pass

        app = server.create_app(jobs=Jobs(supervisor=Retired()), token="t")
        offered = []
        app.state.open_files = offered.append
        asked = []

        async def counted(scope, receive, send):
            if scope["type"] == "http" and scope["path"] == "/api/state":
                asked.append(scope["path"])
            await app(scope, receive, send)

        http = server.http_server(counted)
        thread = threading.Thread(target=http.run, daemon=True)
        thread.start()
        while not http.started:
            time.sleep(0.005)
        port = http.servers[0].sockets[0].getsockname()[1]
        paths.instance_file().write_text(json.dumps({"pid": os.getpid(), "port": port, "token": "t"}))
        song = Path(home) / "song.wav"
        song.write_bytes(b"")
        results = {kind: [] for kind in TRIALS}
        for _ in range(trials):
            for kind, trial in TRIALS.items():
                begun = time.perf_counter()
                out = subprocess.run(
                    [sys.executable, "-c", trial, str(song)], capture_output=True, text=True, check=True
                ).stdout.split()
                wall = (time.perf_counter() - begun) * 1000
                if out[0] != "0":
                    raise RuntimeError(f"The {kind} trial failed")
                row = dict(zip(FIELDS, (None if v == "None" else float(v) for v in out[1:]), strict=True))
                results[kind].append(row | {"process_wall_ms": wall})
        if len(offered) != trials or len(asked) != trials:
            raise RuntimeError("The app did not receive every file and every queue check")
        http.should_exit = True
        thread.join(5)
    summary = {
        kind: {
            key: statistics.median(r[key] for r in rows)
            for key in rows[0]
            if all(r[key] is not None for r in rows)
        }
        for kind, rows in results.items()
    }
    print(json.dumps({"trials": trials, "median": summary}, indent=1))


if __name__ == "__main__":
    main()
