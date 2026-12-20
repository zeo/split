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

async function startPage(t) {
  function mock(name, value) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, name, original);
      else delete globalThis[name];
    });
  }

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
    querySelector: () => null, querySelectorAll: () => [], addEventListener() {},
    defaultView: { setInterval: () => 1, clearInterval() {} },
  });
  doc.activeElement = doc.body;
  const connected = Promise.withResolvers();
  mock("window", { location: { hash: "" }, addEventListener() {} });
  mock("document", doc);
  mock("localStorage", { getItem: () => null });
  mock("location", { hash: "" });
  mock("matchMedia", () => ({ matches: false, addEventListener() {} }));
  mock("fetch", async (url) => {
    assert.ok(url === "/api/catalog" || url === "/api/system", `unexpected request: ${url}`);
    return { ok: true, json: async () => url === "/api/catalog" ? catalog : { version: "fixture" } };
  });
  mock("EventSource", class {
    constructor() { connected.resolve(this); }
    addEventListener() {}
  });

  await import(`../../web/app.js?failure-focus=${++loads}`);
  const source = await connected.promise;
  let version = 0;
  const record = (id, status) => ({
    id, status, name: `${id}.wav`, task: "vocals", tier: "best", format: "wav",
    error: status === "error" ? "Could not write stems" : null,
  });
  const send = (status, other) => source.onmessage({ data: JSON.stringify({
    version: ++version,
    jobs: other ? [record("song", status), record("next", other)] : [record("song", status)],
    downloads: {}, opened: { seq: 0, paths: [], error: null },
  }) });
  send("running");
  return { doc, get, send, row: get("jobs").children[0] };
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
