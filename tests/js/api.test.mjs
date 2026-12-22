import assert from "node:assert/strict";
import { test } from "node:test";
import { api, catalogUpdates, exportSession, subscribe, takeOffer, waveform } from "../../web/api.js";

function useCeri(t, ceri) {
  globalThis.window = { ceri };
  t.after(() => { delete globalThis.window; });
}

test("requests name their method, address and body, and pass on the app's error", async (t) => {
  const invoke = t.mock.fn(async (command, { url }) => {
    if (url === "/api/full") throw new Error("Disk full");
    return { url };
  });
  useCeri(t, { invoke });
  assert.deepEqual(await api.get("/api/state"), { url: "/api/state" });
  await api.post("/api/warm");
  await api.post("/api/export", { folder: "chosen" });
  await api.remove("/api/jobs/a");
  await assert.rejects(api.post("/api/full"), /Disk full/);
  assert.deepEqual(invoke.mock.calls.slice(0, 4).map((call) => call.arguments), [
    ["api", { method: "GET", url: "/api/state", body: undefined }],
    ["api", { method: "POST", url: "/api/warm", body: {} }],
    ["api", { method: "POST", url: "/api/export", body: { folder: "chosen" } }],
    ["api", { method: "DELETE", url: "/api/jobs/a", body: undefined }],
  ]);
});

test("a snapshot older than the one on screen is dropped, and progress waits for the first", async (t) => {
  const handlers = {}, state = Promise.withResolvers(), seen = [], ticks = [];
  useCeri(t, {
    listen: async (name, handler) => { handlers[name] = handler; },
    invoke: () => state.promise,
  });
  const ready = subscribe((snapshot) => seen.push(snapshot.version), (tick) => ticks.push(tick));
  await new Promise(setImmediate);
  handlers.progress({ payload: "early" });
  handlers.state({ payload: { version: 4 } });
  handlers.progress({ payload: "half" });
  state.resolve({ version: 3 });
  await ready;
  handlers.state({ payload: { version: 4 } });
  handlers.state({ payload: { version: 5 } });
  assert.deepEqual(seen, [4, 5]);
  assert.deepEqual(ticks, ["half"]);
});

test("offered files are staged once, also across a page reload", (t) => {
  const kept = new Map();
  globalThis.sessionStorage = {
    getItem: (key) => kept.get(key) ?? null,
    setItem: (key, value) => kept.set(key, String(value)),
  };
  t.after(() => { delete globalThis.sessionStorage; });
  assert.deepEqual([0, 1, 1, 2, 2].map(takeOffer), [false, true, false, true, false]);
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

test("a missing waveform warns without breaking siblings or hiding canvas errors", async (t) => {
  const { signal } = new AbortController();
  const warn = t.mock.method(console, "warn", () => {});
  t.mock.method(globalThis, "fetch", (url, options) => {
    assert.equal(options.signal, signal);
    return { ok: url !== "missing", status: 404, statusText: "Not Found", json: async () => url };
  });
  const draws = [];
  await Promise.all(["missing", "present"].map((url) => waveform(url, signal, (p) => draws.push(p))));
  assert.deepEqual(draws, ["present"]);
  assert.equal(warn.mock.callCount(), 1);
  assert.equal(warn.mock.calls[0].arguments[1].message, "404 Not Found");
  await assert.rejects(waveform("present", signal, () => { throw new Error("canvas"); }), /canvas/);
});

function picker(t) {
  const folder = Promise.withResolvers();
  const copy = Promise.withResolvers();
  const requested = Promise.withResolvers();
  const post = t.mock.method(api, "post", () => { requested.resolve(); return copy.promise; });
  const state = { session: { id: "song" } };
  const saved = t.mock.fn();
  useCeri(t, { invoke: () => folder.promise });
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

test("unchanged catalog refreshes keep controls attached and supersede stale changes", async (t) => {
  const calls = [], applied = [];
  t.mock.method(api, "get", (url) => {
    const call = Promise.withResolvers();
    calls.push({ ...call, url });
    return call.promise;
  });
  const refresh = catalogUpdates((data) => applied.push(data));
  const first = refresh();
  const original = { tasks: ["vocals"] };
  assert.equal(calls[0].url, "/api/catalog");
  calls[0].resolve(original);
  await first;
  const stale = refresh(), same = refresh();
  calls[2].resolve({ tasks: ["vocals"] });
  await same;
  calls[1].resolve({ tasks: ["drums"] });
  await stale;
  assert.deepEqual(applied, [original]);

  // A later matching result can also arrive *after* another refresh applied.
  const changed = refresh(), restored = refresh();
  const updated = { tasks: ["drums"] };
  calls[3].resolve(updated);
  await changed;
  calls[4].resolve(original);
  await restored;
  assert.deepEqual(applied, [original, updated, original]);
});

