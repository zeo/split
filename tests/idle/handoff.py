"""Cost of opening a file while Split is already running: a second process that hands it over.

A stand-in app (the real server, worker never started) listens on loopback and leaves its
instance record. Each trial is a fresh interpreter that runs `desktop.main([file])`, which
must hand the file to the app and exit. It prints the median of the trials as JSON.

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

TRIAL = r"""
import os, sys, time
started = time.perf_counter()
from split import desktop
imported = time.perf_counter()
code = desktop.main([sys.argv[1]])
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
FIELDS = ("import_ms", "hand_off_ms", "cpu_ms", "peak_kib", "anon_kib", "modules")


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
        http = server.http_server(app)
        thread = threading.Thread(target=http.run, daemon=True)
        thread.start()
        while not http.started:
            time.sleep(0.005)
        port = http.servers[0].sockets[0].getsockname()[1]
        paths.instance_file().write_text(json.dumps({"pid": os.getpid(), "port": port, "token": "t"}))
        song = Path(home) / "song.wav"
        song.write_bytes(b"")
        results = []
        for _ in range(trials):
            begun = time.perf_counter()
            out = subprocess.run(
                [sys.executable, "-c", TRIAL, str(song)], capture_output=True, text=True, check=True
            ).stdout.split()
            wall = (time.perf_counter() - begun) * 1000
            if out[0] != "0":
                raise RuntimeError("The second process did not hand the file over")
            row = dict(zip(FIELDS, (None if v == "None" else float(v) for v in out[1:]), strict=True))
            results.append(row | {"process_wall_ms": wall})
        if len(offered) != trials:
            raise RuntimeError("The app did not receive every file")
        http.should_exit = True
        thread.join(5)
    summary = {
        key: statistics.median(r[key] for r in results)
        for key in results[0]
        if all(r[key] is not None for r in results)
    }
    print(json.dumps({"trials": trials, "median": summary}, indent=1))


if __name__ == "__main__":
    main()
