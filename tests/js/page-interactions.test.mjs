import assert from "node:assert/strict";
import { test } from "node:test";

const task = {
  id: "vocals", label: "Vocals", group: "separate", stems: ["vocals"], default_tier: "best",
  tiers: [{ id: "best", label: "Best", steps: [{ input: "mix", models: ["fixture"], outputs: ["vocals"] }] }],
};
const catalog = {
  tasks: [task], formats: ["wav"],
  models: { fixture: { label: "Fixture", author: "Fixture", size: 1, present: true, license: "MIT", scores: {} } },
};
let loads = 0;

function mockGlobal(t, name, value) {
  const original = Object.getOwnPropertyDescriptor(globalThis, name);
  Object.defineProperty(globalThis, name, { configurable: true, value });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, name, original);
    else delete globalThis[name];
  });
}

async function startPage(t, { catalogGate, picked } = {}) {
  const mock = (name, value) => mockGlobal(t, name, value);
  const elements = new Map(), doc = {};
  function node() {
    const attrs = new Map(), classes = new Set();
    function hide(target) {
      // Removing or hiding an active element leaves the browser with no focused control.
      if (target.contains(doc.activeElement)) doc.activeElement = doc.body;
    }
    const result = {
      ownerDocument: doc, children: [], events: new Map(), dataset: {},
      style: { setProperty() {} },
      querySelectorAll: () => [],
      get firstChild() { return this.children[0]; },
      set innerHTML(_) { this.replaceChildren(); },
      addEventListener(type, handler) { this.events.set(type, handler); },
      contains(item) {
        for (; item; item = item.parentElement) if (item === this) return true;
        return false;
      },
      remove() {
        hide(this);
        if (!this.parentElement) return;
        const children = this.parentElement.children;
        children.splice(children.indexOf(this), 1);
        this.parentElement = null;
      },
      append(...items) {
        for (const item of items) {
          if (typeof item === "string") continue;
          this.children.push(item);
          item.parentElement = this;
        }
      },
      before(item) {
        const children = this.parentElement.children;
        children.splice(children.indexOf(this), 0, item);
        item.parentElement = this.parentElement;
      },
      replaceChildren(...items) {
        for (const item of [...this.children]) item.remove();
        this.append(...items);
      },
      cloneNode: node,
      setAttribute(key, value) { attrs.set(key, value); },
      removeAttribute(key) { attrs.delete(key); },
      getAttribute(key) { return attrs.get(key) ?? null; },
      focus() {
        assert.ok(!classes.has("hidden"), "focus target must be visible");
        doc.activeElement = this;
      },
      classList: {
        add(name) { this.toggle(name, true); },
        toggle(name, on = !classes.has(name)) {
          if (on) {
            classes.add(name);
            if (name === "hidden") hide(result);
          } else classes.delete(name);
        },
      },
    };
    return result;
  }

  const get = (id) => {
    if (!elements.has(id)) elements.set(id, node());
    return elements.get(id);
  };
  Object.assign(doc, {
    body: node(), documentElement: node(), createElement: node, getElementById: get,
    querySelector: () => null, querySelectorAll: () => [], events: new Map(),
    addEventListener(type, handler) {
      const earlier = this.events.get(type);
      this.events.set(type, (event) => { earlier?.(event); handler(event); });
    },
    defaultView: { setInterval: () => 1, clearInterval() {} },
  });
  doc.activeElement = doc.body;
  const listeners = {}, requests = [];
  let version = 0;
  const record = (id, status) => ({
    id, status, name: `${id}.wav`, task: "vocals", tier: "best", format: "wav", stems: ["vocals"],
    error: status === "error" ? "Could not write stems" : null,
    ...(status === "done" ? { duration: 1, outputs: {} } : {}),
  });
  const snapshot = (...jobs) => ({
    version: ++version, jobs, downloads: {}, opened: { seq: 0, paths: [], error: null },
    engine: { status: "ready", fraction: 0, size: 0, error: null },
  });
  const booted = Promise.withResolvers();
  const replies = {
    "/api/catalog": () => catalog,
    "/api/system": () => ({ version: "fixture", jobs_url: "https://files.test/jobs", extensions: ["wav"] }),
    "/api/state": () => {
      setImmediate(booted.resolve);
      return snapshot(record("song", "running"));
    },
    "/api/warm": () => null,
    "/api/jobs": () => ({ first_id: "fixture" }),
  };
  mock("window", {
    location: { hash: "" }, addEventListener() {},
    ceri: {
      async listen(name, handler) { listeners[name] = handler; },
      async invoke(command, { url } = {}) {
        if (command === "window:state") return { maximized: false };
        if (command === "dialog:open") return picked;
        assert.equal(command, "api");
        requests.push(url);
        assert.ok(Object.hasOwn(replies, url), `unexpected request: ${url}`);
        if (url === "/api/catalog" && catalogGate) await catalogGate;
        return replies[url]();
      },
    },
  });
  mock("document", doc);
  mock("localStorage", { getItem: () => null });
  mock("sessionStorage", { getItem: () => null, setItem() {} });
  mock("matchMedia", () => ({ matches: false, addEventListener() {} }));
  mock("alert", (message) => { throw new Error(message); });

  await import(`../../web/app.js?page-interactions=${++loads}`);
  const send = (status, other) => listeners.state({
    payload: snapshot(record("song", status), ...(other ? [record("next", other)] : [])),
  });
  const finishBoot = () => booted.promise;
  if (!catalogGate) await finishBoot();
  return { doc, get, send, finishBoot, requests, listeners, get row() { return get("jobs").children[0]; } };
}

test("a failed file moves focus from the removed queue control to that file's Retry", async (t) => {
  const page = await startPage(t);
  const actions = page.row.children.at(-1);
  actions.children.find((button) => button.textContent === "Cancel").focus();
  page.send("error");
  assert.equal(page.doc.activeElement.textContent, "Retry");
  assert.ok(actions.contains(page.doc.activeElement));
});

test("a failed file moves focus from the hidden detail control to Try again", async (t) => {
  const page = await startPage(t);
  page.get("jobs").events.get("keydown")({ key: "Enter", target: page.row });
  page.get("progress-pause").focus();
  page.send("error");
  assert.ok(page.doc.activeElement === page.get("progress-retry"), "focus must remain in the failed file's details");
});

test("an unrelated focused control is not interrupted by a file failure", async (t) => {
  const page = await startPage(t);
  const add = page.get("add-files-top");
  add.focus();
  page.send("error");
  assert.ok(page.doc.activeElement === add);
});

test("a failed file does not steal focus from a different queued file", async (t) => {
  const page = await startPage(t);
  page.send("running", "queued");
  const secondActions = page.get("jobs").children[1].children.at(-1);
  const cancel = secondActions.children[0];
  cancel.focus();
  page.send("error", "queued");
  assert.ok(page.doc.activeElement === cancel);
});

test("if both files fail, focus moves only to Retry for the focused file", async (t) => {
  const page = await startPage(t);
  page.send("running", "queued");
  const secondActions = page.get("jobs").children[1].children.at(-1);
  secondActions.children[0].focus();
  page.send("error", "error");
  assert.equal(page.doc.activeElement.textContent, "Retry");
  assert.ok(secondActions.contains(page.doc.activeElement));
});

test("Space in a preview does not suppress focused native controls", async (t) => {
  const page = await startPage(t);
  class ElementStub {
    constructor(selector) { this.selector = selector; }
    closest(selectors) { return selectors.split(", ").includes(this.selector) ? this : null; }
  }
  class InputStub extends ElementStub { type = "checkbox"; }
  mockGlobal(t, "Element", ElementStub);
  mockGlobal(t, "HTMLInputElement", InputStub);
  mockGlobal(t, "requestAnimationFrame", () => 1);
  mockGlobal(t, "ResizeObserver", class { observe() {} });
  mockGlobal(t, "AudioContext", class { createGain() { return { connect() {} }; } });
  page.send("done");
  page.get("jobs").events.get("keydown")({ key: "Enter", target: page.row });

  function space(target) {
    let prevented = false;
    page.doc.events.get("keydown")({
      target, key: " ", code: "Space", preventDefault() { prevented = true; },
    });
    return prevented;
  }
  assert.equal(space(new InputStub("input[type=checkbox]")), false);
  assert.equal(space(new ElementStub("button")), false);
  assert.equal(space(new ElementStub("select")), false);
  assert.equal(space(new ElementStub("[tabindex]")), true);
  assert.equal(space(page.doc.body), true);
});

const coverings = {
  "behind other windows": (page, hidden) => {
    page.doc.hidden = hidden;
    page.doc.events.get("visibilitychange")();
  },
  "in a minimized window": (page, minimized) => page.listeners["window:resized"]({ payload: { minimized } }),
};
for (const [where, cover] of Object.entries(coverings)) {
  test(`a song that finishes ${where} loads its audio once the window shows`, async (t) => {
    const page = await startPage(t);
    mockGlobal(t, "requestAnimationFrame", () => 1);
    mockGlobal(t, "ResizeObserver", class { observe() {} });
    mockGlobal(t, "AudioContext", class { createGain() { return { connect() {} }; } });
    const loads = () => page.requests.filter((url) => url === "/api/jobs/song/rate").length;
    page.get("jobs").events.get("keydown")({ key: "Enter", target: page.row });
    cover(page, true);
    page.send("done");
    assert.equal(loads(), 0);
    cover(page, false);
    cover(page, true);
    cover(page, false);
    assert.equal(loads(), 1);
  });
}

test("a file staged before the catalog arrives can be submitted once startup completes", async (t) => {
  const gate = Promise.withResolvers();
  const page = await startPage(t, { catalogGate: gate.promise, picked: ["C:/music/early.wav"] });
  const go = page.get("go"), submit = go.events.get("click");
  page.get("add-files-top").events.get("click")();
  await new Promise(setImmediate);
  assert.equal(page.get("staged-title").textContent, "1 file ready");
  await submit();
  assert.ok(!page.requests.includes("/api/jobs"));

  gate.resolve();
  await page.finishBoot();
  assert.equal(go.disabled, false);
  await submit();
  assert.equal(page.requests.filter((url) => url === "/api/jobs").length, 1);
  assert.equal(page.get("staged-title").textContent, "0 files ready");
});
