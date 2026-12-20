import assert from "node:assert/strict";
import { test } from "node:test";

let loads = 0;

async function startPage(t, storage, hash = "") {
  function mockGlobal(name, descriptor) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, ...descriptor });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, name, original);
      else delete globalThis[name];
    });
  }

  const elements = new Map();
  const element = () => {
    const attributes = new Map();
    return {
      children: [],
      events: new Map(),
      dataset: {},
      addEventListener(type, handler) { this.events.set(type, handler); },
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children = children; },
      setAttribute(key, value) { attributes.set(key, value); },
      getAttribute(key) { return attributes.get(key) ?? null; },
    };
  };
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
  mockGlobal("location", { value: { hash } });
  mockGlobal("localStorage", storage);
  let systemDark = false, change;
  mockGlobal("matchMedia", { value: () => ({
    get matches() { return systemDark; },
    addEventListener(event, handler) { if (event === "change") change = handler; },
  }) });
  mockGlobal("fetch", { value: (url) => {
    requests.push(url);
    // Verify that the real UI reaches boot without making any network request.
    return new Promise(() => {});
  } });

  await import(`../../web/app.js?mock-page=${++loads}`);
  assert.deepEqual(requests, ["/api/system", "/api/catalog"]);
  assert.ok(elements.get("go").events.has("click"));
  const themeButtons = () => elements.get("theme-pick").children;
  return {
    theme: () => doc.documentElement.dataset.theme,
    themeButtons,
    selectedTheme: () => themeButtons().find((button) => button.getAttribute("aria-checked") === "true")?.textContent,
    chooseTheme(label) {
      const button = themeButtons().find((item) => item.textContent === label);
      button.events.get("click")({ currentTarget: button });
    },
    setSystemTheme(dark) {
      systemDark = dark;
      change();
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

test("the Look radio buttons stay attached when picking a theme or following system appearance", async (t) => {
  const page = await startPage(t, { value: { getItem: () => null, setItem() {} } });
  const buttons = [...page.themeButtons()];
  assert.equal(page.selectedTheme(), "System");
  page.chooseTheme("Light");
  assert.equal(page.selectedTheme(), "Light");
  page.setSystemTheme(true);
  assert.equal(page.theme(), "light");
  page.chooseTheme("System");
  assert.equal(page.selectedTheme(), "System");
  assert.equal(page.theme(), "dark");
  page.setSystemTheme(false);
  assert.equal(page.theme(), "light");
  assert.ok(page.themeButtons().every((button, index) => button === buttons[index]), "keyboard focus keeps the same radio buttons");
});

test("a link theme is selected before the Look controls are mounted", async (t) => {
  const page = await startPage(t, { value: { getItem: (key) => key === "split.theme" ? "light" : null } }, "#theme=dark");
  assert.equal(page.selectedTheme(), "Dark");
  assert.equal(page.theme(), "dark");
});
