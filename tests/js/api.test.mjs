import assert from "node:assert/strict";
import { test } from "node:test";

globalThis.document = { querySelector: () => ({ content: "test-token" }) };
const { api, waveform } = await import("../../web/api.js");
delete globalThis.document;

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
