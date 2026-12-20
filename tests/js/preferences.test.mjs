import assert from "node:assert/strict";
import { test } from "node:test";

let loads = 0;

async function startPage(t, storage) {
  function mockGlobal(name, descriptor) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, ...descriptor });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, name, original);
      else delete globalThis[name];
    });
  }

  const elements = new Map();
  const element = () => ({
    children: [],
    events: new Map(),
    dataset: {},
    addEventListener(type, handler) { this.events.set(type, handler); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    setAttribute() {},
  });
  const doc = {
    addEventListener() {},
    createElement: element,
    documentElement: element(),
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, element());
      return elements.get(id);
    },
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const requests = [];
  mockGlobal("window", { value: { addEventListener() {} } });
  mockGlobal("document", { value: doc });
  mockGlobal("location", { value: { hash: "" } });
  mockGlobal("localStorage", storage);
  mockGlobal("matchMedia", { value: () => ({ matches: false, addEventListener() {} }) });
  mockGlobal("fetch", { value: (url) => {
    requests.push(url);
    // Verify that the real UI reaches boot without making any network request.
    return new Promise(() => {});
  } });

  await import(`../../web/app.js?mock-page=${++loads}`);
  assert.deepEqual(requests, ["/api/system", "/api/catalog"]);
  assert.ok(elements.get("go").events.has("click"));
  return {
    theme: () => doc.documentElement.dataset.theme,
    chooseTheme(label) {
      const button = elements.get("theme-pick").children.find((item) => item.textContent === label);
      button.events.get("click")({ currentTarget: button });
    },
  };
}

for (const corrupt of ["{", "null"]) {
  test(`the real page boots when saved Split settings contain ${corrupt}`, async (t) => {
    const storage = {
      getItem: (key) => key === "split.settings" ? corrupt : "dark",
    };
    const page = await startPage(t, { value: storage });
    assert.equal(page.theme(), "dark", "the separate valid theme preference is preserved");
  });
}

test("the real page boots and switches theme when access to storage is denied", async (t) => {
  const page = await startPage(t, { get() { throw new DOMException("Storage denied", "SecurityError"); } });
  assert.equal(page.theme(), "light");
  page.chooseTheme("Dark");
  assert.equal(page.theme(), "dark");
});

test("a full preference store does not block a live theme change", async (t) => {
  const storage = {
    getItem: () => null,
    setItem() { throw new DOMException("Storage full", "QuotaExceededError"); },
  };
  const page = await startPage(t, { value: storage });
  page.chooseTheme("Dark");
  assert.equal(page.theme(), "dark");
});

test("a working store still loads and saves the real page theme", async (t) => {
  const entries = new Map([["split.settings", "{}"], ["split.theme", "dark"]]);
  const storage = { getItem: (key) => entries.get(key), setItem: (key, value) => entries.set(key, value) };
  const page = await startPage(t, { value: storage });
  assert.equal(page.theme(), "dark");
  page.chooseTheme("Light");
  assert.equal(page.theme(), "light");
  assert.equal(entries.get("split.theme"), "light");
});
