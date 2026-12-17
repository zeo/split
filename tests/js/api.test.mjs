import assert from "node:assert/strict";
import { test } from "node:test";

globalThis.document = { querySelector: () => ({ content: "test-token" }) };
const { api, catalogUpdates, exportSession, restWhenIdle, subscribe, takeOffer, waveform } = await import("../../web/api.js");
delete globalThis.document;

test("submitting follows the first queued ID from receipts and legacy servers", async (t) => {
  const local = { task: "vocals", paths: ["a.wav", "b.wav"] };
  const upload = new FormData();
  upload.append("task", "vocals");
  const replies = [
    { first_id: "a", count: 2 },
    { jobs: [{ id: "c" }, { id: "d" }] },
    { detail: "Attach at least one file" },
  ];
  const send = t.mock.method(globalThis, "fetch", async () => {
    const reply = replies.shift();
    return { ok: !reply.detail, json: async () => reply };
  });
  assert.equal(await api.submit(local), "a");
  assert.equal(await api.submit(upload), "c");
  await assert.rejects(api.submit(upload), /Attach at least one file/);
  for (const { arguments: [url, options] } of send.mock.calls) {
    assert.equal(url, "/api/jobs?receipt=true");
    assert.equal(options.method, "POST");
    assert.equal(options.headers["x-split-token"], "test-token");
  }
  assert.equal(send.mock.calls[0].arguments[1].body, JSON.stringify(local));
  assert.equal(send.mock.calls[1].arguments[1].body, upload);
});

test("bulk export displays a receipt or a legacy path count and never retries a copy", async (t) => {
  const replies = [{ count: 6 }, { files: ["song.wav", "song (2).wav"] }, { detail: "Disk full" }];
  const send = t.mock.method(globalThis, "fetch", async () => {
    const reply = replies.shift();
    return { ok: !reply.detail, json: async () => reply };
  });
  assert.equal(await api.exportFinished("chosen"), 6);
  assert.equal(await api.exportFinished("chosen"), 2);
  await assert.rejects(api.exportFinished("chosen"), /Disk full/);
  assert.equal(send.mock.calls.length, 3);
  for (const { arguments: [url, options] } of send.mock.calls) {
    assert.equal(url, "/api/export?receipt=true");
    assert.equal(options.method, "POST");
    assert.equal(options.headers["x-split-token"], "test-token");
    assert.deepEqual(JSON.parse(options.body), { folder: "chosen" });
  }
});

test("stream references follow the previous order and never cross reconnects", (t) => {
  const sources = [], snapshots = [], progress = [];
  globalThis.EventSource = class {
    constructor(url) {
      assert.equal(url, "/api/events?compact=true&compact_offers=true&compact_progress=true&compact_slots=true");
      sources.push(this);
    }
    close() { this.closed = true; }
    addEventListener(name, callback) { this[name] = callback; }
    snapshot(jobs, opened = { seq: 0, paths: [], error: null }) {
      this.onmessage({ data: JSON.stringify({ jobs, opened, device: "cpu" }) });
    }
  };
  t.after(() => { delete globalThis.EventSource; });
  const timer = t.mock.method(globalThis, "setTimeout", () => {});
  subscribe((data) => snapshots.push(data), (tick) => progress.push(tick));
  const [a] = sources;
  const done = { id: "a", status: "done" }, waiting = { id: "b", status: "queued" };
  const running = { id: "b", status: "running" }, added = { id: "c", status: "queued" };
  a.snapshot([done, waiting]);
  a.snapshot([added, running, 0]);
  a.progress({ data: '{"jobs":{"b":{"fraction":0.5}},"downloads":{}}' });
  a.snapshot([2, 0]);
  assert.deepEqual(progress, [{ jobs: { b: { fraction: 0.5 } }, downloads: {} }]);
  assert.deepEqual(snapshots.map((s) => s.jobs), [[done, waiting], [added, running, done], [done, added]]);
  assert.equal(snapshots[2].jobs[0], snapshots[0].jobs[0]);
  assert.equal(snapshots[2].device, "cpu");
  a.onerror();
  assert.ok(a.closed);
  timer.mock.calls[0].arguments[0]();
  sources[1].snapshot([0]); // Missing baseline: request a fresh stream, never render a stale row.
  assert.ok(sources[1].closed);
  assert.equal(snapshots.length, 3);
  timer.mock.calls[1].arguments[0]();
  sources[2].snapshot([waiting]);
  assert.deepEqual(snapshots.at(-1).jobs, [waiting]);
  a.snapshot([done]); // Stale messages after reconnect cannot replace the new baseline.
  a.progress({ data: '{"jobs":{}}' });
  assert.equal(progress.length, 1);
  sources[2].onmessage({ data: "{" });
  assert.ok(sources[2].closed);
  assert.equal(snapshots.length, 4);
});

test("sparse updates validate the previous version and each slot before replacing a row", (t) => {
  const sources = [], rendered = [];
  globalThis.EventSource = class {
    constructor() { sources.push(this); }
    close() { this.closed = true; }
    addEventListener() {}
    send(version, jobs, opened = { seq: 0, paths: [], error: null }) {
      this.onmessage({ data: JSON.stringify({ version, jobs, opened }) });
    }
  };
  t.after(() => { delete globalThis.EventSource; });
  const timer = t.mock.method(globalThis, "setTimeout", () => {});
  subscribe(({ jobs }) => rendered.push(jobs), () => {});
  const rows = Array.from({ length: 40 }, (_, i) => ({ id: String(i), status: "queued" }));
  const running = { id: "3", status: "running" };
  const first = sources[0];
  first.send(10, rows);
  first.send(12, { base: 10, changes: [[3, running]] });
  assert.equal(rendered[0][3].status, "queued");
  assert.deepEqual(rendered[1][3], running);
  assert.equal(rendered[0][4], rendered[1][4]);
  for (const patch of [
    { base: 10, changes: [] },
    { base: 12, changes: [[2, running]] },
    { base: 12, changes: [[3, running], [3, running]] },
    { base: 12, changes: [[3, running], [4, { id: "wrong" }]] },
    { base: 12, changes: [[4, rows[4]], [3, running]] },
    { base: 12, changes: [[40, running]] },
  ]) {
    const source = sources.at(-1), count = rendered.length;
    const before = structuredClone(rendered.at(-1));
    source.send(13, patch);
    assert.ok(source.closed);
    assert.equal(rendered.length, count);
    assert.deepEqual(rendered.at(-1), before);
    timer.mock.calls.at(-1).arguments[0]();
    sources.at(-1).send(12, rows);
    source.send(14, rows);
    assert.equal(rendered.length, count + 1);
  }
  // A valid patch paired with an unknown offer must not reach the UI either.
  const count = rendered.length;
  sources.at(-1).send(13, { base: 12, changes: [[3, running]] }, 7);
  assert.ok(sources.at(-1).closed);
  assert.equal(rendered.length, count);
  assert.deepEqual(rendered.at(-1), rows);
  timer.mock.calls.at(-1).arguments[0]();
  sources.at(-1).send(12, rows);
  sources.at(-1).send(11, { base: 12, changes: [] });
  assert.ok(sources.at(-1).closed);
  timer.mock.calls.at(-1).arguments[0]();
  sources.at(-1).send(13, { base: 12, changes: [] });
  assert.ok(sources.at(-1).closed);
});

test("offer references never replay a stale drop or cross a reconnect", (t) => {
  const sources = [], rendered = [], staged = [];
  const state = { openedSeq: null };
  globalThis.window = { location: { hash: "" } };
  globalThis.EventSource = class {
    constructor() { sources.push(this); }
    close() { this.closed = true; }
    addEventListener() {}
    send(opened) { this.onmessage({ data: JSON.stringify({ jobs: [], opened }) }); }
  };
  t.after(() => { delete globalThis.EventSource; delete globalThis.window; });
  const timer = t.mock.method(globalThis, "setTimeout", () => {});
  subscribe(({ opened }) => {
    rendered.push(opened);
    if (takeOffer(state, opened.seq)) staged.push(opened);
  });
  const empty = { seq: 0, paths: [], error: null };
  const batch = { seq: 1, paths: ["demo.wav", "track.flac"], error: null };
  const failed = { seq: 2, paths: [], error: "Could not read" };
  const first = sources[0];
  first.send(empty);
  first.send(0);
  first.send(batch);
  first.send(1);
  first.send(0); // stale sequence: close before rendering
  assert.ok(first.closed);
  timer.mock.calls.at(-1).arguments[0]();
  sources[1].send(1); // no baseline on this connection
  assert.ok(sources[1].closed);
  timer.mock.calls.at(-1).arguments[0]();
  sources[2].send(batch);
  sources[2].send(1);
  sources[2].send(failed);
  sources[2].send(2);
  first.send(empty);
  sources[2].send(batch); // old full offer on a newer stream
  assert.ok(sources[2].closed);
  timer.mock.calls.at(-1).arguments[0]();
  for (const bad of [null, { ...batch, seq: -1 }, { ...batch, paths: [42] }, { ...batch, error: {} }]) {
    sources.at(-1).send(bad);
    assert.ok(sources.at(-1).closed);
    timer.mock.calls.at(-1).arguments[0]();
  }
  assert.deepEqual(rendered, [empty, empty, batch, batch, batch, batch, failed, failed]);
  assert.deepEqual(staged, [batch, failed]);
});

test("closing a preview drops pending peaks, including late headers and already reading bodies", async (t) => {
  const old = new AbortController();
  const next = new AbortController();
  const headers = Promise.withResolvers();
  const body = Promise.withResolvers();
  const reading = Promise.withResolvers();
  const draws = [];
  let reads = 0;
  const warn = t.mock.method(console, "warn", () => {});
  t.mock.method(globalThis, "fetch", (url, options) => {
    assert.equal(options.headers["x-split-token"], "test-token");
    if (options.signal === next.signal) return { ok: true, json: async () => "new" };
    assert.equal(options.signal, old.signal);
    if (url === "pending") return headers.promise;
    if (url === "reading") return { ok: true, json() { reading.resolve(); return body.promise; } };
    return new Promise((_, reject) => {
      options.signal.addEventListener("abort", () => reject(options.signal.reason), { once: true });
    });
  });
  const pending = ["pending", "reading", "aborted"].map((url) => waveform(url, old.signal, (p) => draws.push(p)));
  await reading.promise;
  old.abort();
  await waveform("pending", next.signal, (p) => draws.push(p));
  headers.resolve({ ok: true, json() { reads++; return "old"; } });
  body.resolve("old");
  await Promise.all(pending);
  assert.equal(reads, 0);
  assert.deepEqual(draws, ["new"]);
  assert.equal(warn.mock.callCount(), 0);
});

test("a missing waveform warns without breaking siblings, normal GETs or canvas errors", async (t) => {
  const { signal } = new AbortController();
  const warn = t.mock.method(console, "warn", () => {});
  t.mock.method(globalThis, "fetch", (url, options) => {
    assert.equal(options.signal, url === "catalog" ? undefined : signal);
    return { ok: url !== "missing", json: async () => url === "missing" ? { detail: "No waveform" } : url };
  });
  const draws = [];
  await Promise.all(["missing", "present"].map((url) => waveform(url, signal, (p) => draws.push(p))));
  assert.deepEqual(draws, ["present"]);
  assert.equal(warn.mock.callCount(), 1);
  assert.equal(warn.mock.calls[0].arguments[1].message, "No waveform");
  assert.equal(await api.get("catalog"), "catalog");
  await assert.rejects(waveform("present", signal, () => { throw new Error("canvas"); }), /canvas/);
});

function picker(t) {
  const folder = Promise.withResolvers();
  const copy = Promise.withResolvers();
  const requested = Promise.withResolvers();
  const post = t.mock.method(api, "post", () => { requested.resolve(); return copy.promise; });
  const state = { session: { id: "song" } };
  const saved = t.mock.fn();
  globalThis.window = { pywebview: { api: { pick_folder: () => folder.promise } } };
  t.after(() => { delete globalThis.window; });
  const result = exportSession(state, saved);
  return { folder, copy, post, state, saved, result, submitted: requested.promise };
}

test("single-session export uses the chosen folder and reports its own files", async (t) => {
  const { folder, copy, post, saved, result } = picker(t);
  folder.resolve("chosen");
  copy.resolve({ files: ["lead", "back"] });
  await result;
  assert.deepEqual(post.mock.calls.map((c) => c.arguments), [["/api/jobs/song/export", { folder: "chosen" }]]);
  assert.deepEqual(saved.mock.calls.map((c) => c.arguments), [[2, "chosen"]]);
});

test("switching songs while choosing a folder cannot export the new song", async (t) => {
  const { folder, post, state, saved, result } = picker(t);
  state.session = { id: "other" };
  folder.resolve("chosen");
  await result;
  assert.equal(post.mock.callCount(), 0);
  assert.equal(saved.mock.callCount(), 0);
});

test("late export completion leaves a reopened session alone, even for the same song", async (t) => {
  const { folder, copy, post, state, saved, result, submitted } = picker(t);
  folder.resolve("chosen");
  await submitted;
  assert.equal(post.mock.callCount(), 1);
  state.session = { id: "song" };
  copy.resolve({ files: ["lead"] });
  await result;
  assert.equal(saved.mock.callCount(), 0);
});

test("closing the preview during a copy does not hide a failed export", async (t) => {
  const { folder, copy, state, saved, result, submitted } = picker(t);
  folder.resolve("chosen");
  await submitted;
  state.session = null;
  const failure = new Error("disk full");
  copy.reject(failure);
  await assert.rejects(result, (error) => error === failure);
  assert.equal(saved.mock.callCount(), 0);
});

test("a late catalog response cannot undo a more recent model change", async (t) => {
  const calls = [];
  t.mock.method(api, "get", (url) => {
    assert.equal(url, "/api/catalog");
    const request = Promise.withResolvers();
    calls.push(request);
    return request.promise;
  });
  const seen = [];
  const refresh = catalogUpdates((data) => seen.push(data));
  const first = refresh();
  const second = refresh();
  const third = refresh();
  calls[1].resolve("ready");
  await second;
  calls[0].resolve("pending");
  await first;
  calls[2].resolve("removed");
  await third;
  assert.deepEqual(seen, ["ready", "removed"]);
});

test("a failed catalog request still reports its error and allows an earlier success", async (t) => {
  const first = Promise.withResolvers();
  const failure = new Error("unavailable");
  const get = t.mock.method(api, "get", () => Promise.reject(failure));
  get.mock.mockImplementationOnce(() => first.promise);
  const seen = [];
  const refresh = catalogUpdates((data) => seen.push(data));
  const earlier = refresh();
  await assert.rejects(refresh(), (error) => error === failure);
  first.resolve("ready");
  await earlier;
  assert.deepEqual(seen, ["ready"]);
});

test("desktop launch files arrive once, including when offered before the first snapshot", (t) => {
  const page = { location: new URL("https://example.test/?view=ready#launch") };
  const entry = {};
  page.history = {
    state: entry,
    replaceState(state, title, url) {
      assert.equal(state, entry);
      assert.equal(url, "/?view=ready");
      page.location = new URL(url, page.location);
    },
  };
  globalThis.window = page;
  t.after(() => { delete globalThis.window; });
  const state = { openedSeq: null };
  assert.ok(takeOffer(state, 1));
  assert.equal(page.location.hash, "");
  assert.ok(!takeOffer(state, 1)); // reconnect
  assert.ok(!takeOffer({ openedSeq: null }, 1)); // reload
  assert.ok(takeOffer(state, 2));
  page.location.hash = "#launch";
  const empty = { openedSeq: null };
  assert.ok(!takeOffer(empty, 0));
  assert.equal(page.location.hash, "");
  assert.ok(takeOffer(empty, 1));
});

test("browser and direct links only receive offers after the initial snapshot", (t) => {
  t.after(() => { delete globalThis.window; });
  for (const hash of ["", "#still", "#job=song", "#launch&job=song"]) {
    globalThis.window = { location: { hash } };
    const state = { openedSeq: null };
    assert.ok(!takeOffer(state, 7));
    assert.ok(!takeOffer(state, 7));
    assert.ok(takeOffer(state, 8));
  }
});

test("unchanged catalog refreshes keep controls attached and supersede stale changes", async (t) => {
  const calls = [], applied = [];
  t.mock.method(api, "get", (url) => {
    const call = Promise.withResolvers();
    calls.push({ ...call, url });
    return call.promise;
  });
  const refresh = catalogUpdates((data) => applied.push(data));
  const first = refresh();
  const original = { revision: "a", tasks: ["vocals"] };
  assert.equal(calls[0].url, "/api/catalog");
  calls[0].resolve(original);
  await first;
  const stale = refresh(), same = refresh();
  assert.equal(calls[2].url, "/api/catalog?known=a");
  calls[2].resolve({ revision: "a" });
  await same;
  calls[1].resolve({ revision: "b" });
  await stale;
  assert.deepEqual(applied, [original]);

  // A later matching result can also arrive *after* another refresh applied.
  const changed = refresh(), restored = refresh();
  const updated = { revision: "b", tasks: ["drums"] };
  calls[3].resolve(updated);
  await changed;
  calls[4].resolve({ revision: "a" });
  await restored;
  assert.deepEqual(applied, [original, updated, original]);
});

test("a broken progress event reconnects before any more partial updates", (t) => {
  const sources = [], received = [];
  globalThis.EventSource = class {
    constructor() { sources.push(this); }
    close() { this.closed = true; }
    addEventListener(name, callback) { this[name] = callback; }
  };
  t.after(() => { delete globalThis.EventSource; });
  const timer = t.mock.method(globalThis, "setTimeout", () => {});
  subscribe(() => {}, (tick) => received.push(tick));
  const tick = { data: '{"jobs":{"a":{"fraction":0.7}},"downloads":{}}' };
  const full = { data: '{"jobs":[{"id":"a","status":"running"}],"opened":{"seq":0,"paths":[],"error":null}}' };
  for (const bad of ["{", "null", '{"jobs":{}}']) {
    const source = sources.at(-1);
    source.onmessage(full);
    source.progress({ data: bad });
    assert.ok(source.closed);
    source.progress(tick);
    timer.mock.calls.at(-1).arguments[0]();
  }
  sources.at(-1).onmessage(full);
  sources.at(-1).progress(tick);
  assert.deepEqual(received, [JSON.parse(tick.data)]);
});

test("the page rests only after a silent, untouched spell and wakes on input or return", (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const page = new EventTarget();
  Object.assign(page, { hidden: false, defaultView: globalThis });
  const calls = [];
  let playing = false;
  restWhenIdle(page, { rest: (on) => calls.push(on) }, () => playing, 1000);
  const send = (type) => page.dispatchEvent(new Event(type));
  t.mock.timers.tick(999);
  send("pointerdown");
  t.mock.timers.tick(999);
  // input pushes the rest back without a wake for a page that is not resting
  assert.deepEqual(calls, []);
  playing = true;
  t.mock.timers.tick(5000);
  assert.deepEqual(calls, []);
  playing = false;
  t.mock.timers.tick(1000);
  assert.deepEqual(calls, [true]);
  // hiding the page is not input, and a rest is never sent twice
  page.hidden = true;
  send("visibilitychange");
  t.mock.timers.tick(5000);
  assert.deepEqual(calls, [true]);
  page.hidden = false;
  send("visibilitychange");
  assert.deepEqual(calls, [true, false]);
  for (const type of ["keydown", "wheel"]) {
    t.mock.timers.tick(1000);
    send(type);
  }
  assert.deepEqual(calls, [true, false, true, false, true, false]);
});
