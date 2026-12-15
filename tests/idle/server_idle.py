"""Footprint of the HTTP server process alone, on any OS: no window, no worker, no models.

Each trial is a fresh interpreter that imports the server, starts it on a loopback port,
loads the page and the requests the UI makes on launch, holds one event stream open,
then idles. It prints the median of the trials as JSON.

    python tests/idle/server_idle.py [--trials 5]

Linux reads RSS and anonymous RSS from /proc; elsewhere only peak RSS from resource, if
available. The Windows desktop numbers, with the webview and .NET, come from measure.py.
"""

import json
import os
import statistics
import subprocess
import sys
import tempfile

TRIAL = r"""
import gc, json, os, sys, threading, time, urllib.request
started = time.perf_counter()
import uvicorn
from split.server import create_app
imported = time.perf_counter()
app = create_app(token="t")
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
thread = threading.Thread(target=server.run, daemon=True)
thread.start()
while not server.started:
    time.sleep(0.005)
ready = time.perf_counter()
port = server.servers[0].sockets[0].getsockname()[1]
base = f"http://127.0.0.1:{port}"
for path in ("/", "/app.js", "/api/catalog", "/api/system", "/api/state", "/api/update"):
    with urllib.request.urlopen(base + path) as response:
        response.read()
stream = urllib.request.urlopen(base + "/api/events?compact=true&compact_offers=true&compact_progress=true")
stream.readline()
served = time.perf_counter()
time.sleep(2)
gc.collect()
time.sleep(1)
status = {}
if os.path.exists("/proc/self/status"):
    for line in open("/proc/self/status"):
        key, _, value = line.partition(":")
        if key in ("VmRSS", "RssAnon", "VmHWM"):
            status[key] = int(value.split()[0])
times = os.times()
print(json.dumps({
    "import_ms": (imported - started) * 1000,
    "ready_ms": (ready - started) * 1000,
    "first_requests_ms": (served - ready) * 1000,
    "cpu_ms": (times.user + times.system) * 1000,
    "modules": len(sys.modules),
    "rss_kib": status.get("VmRSS"),
    "anon_kib": status.get("RssAnon"),
    "peak_kib": status.get("VmHWM"),
}))
stream.close()
server.should_exit = True
thread.join(5)
"""


def main() -> None:
    trials = int(sys.argv[sys.argv.index("--trials") + 1]) if "--trials" in sys.argv else 5
    results = []
    for _ in range(trials):
        with tempfile.TemporaryDirectory(prefix="split-server-idle-") as home:
            env = os.environ | {"SPLIT_HOME": home}
            out = subprocess.run(
                [sys.executable, "-c", TRIAL], env=env, capture_output=True, text=True, check=True
            ).stdout
            results.append(json.loads(out.strip().splitlines()[-1]))
    summary = {
        key: statistics.median(r[key] for r in results)
        for key in results[0]
        if all(r[key] is not None for r in results)
    }
    print(json.dumps({"trials": trials, "median": summary}, indent=1))


if __name__ == "__main__":
    main()
