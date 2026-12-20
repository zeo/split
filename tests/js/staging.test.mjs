import assert from "node:assert/strict";
import { test } from "node:test";

import { StagedList, bindJobRows, pauseAction, pauseText, queuePauses, queueProgress, queueRetries, stepsForStems, syncJobRows, syncModelRows, updateJobBar, updateTaskLabel, uploadGroups } from "../../web/staging.js";

function fixture() {
  const children = new Set();
  const sibling = (row, offset) => {
    const rows = [...children];
    return rows[rows.indexOf(row) + offset] ?? null;
  };
  const list = {
    ownerDocument: {
      createElement(tag) {
        return {
          tag,
          append(name, button) { this.name = name; this.button = button; button.parentElement = this; },
          closest(selector) { return selector === tag ? this : null; },
          click() { list.click({ target: this }); },
          get nextElementSibling() { return sibling(this, 1); },
          get previousElementSibling() { return sibling(this, -1); },
          querySelector(selector) { return selector === "button" ? this.button : null; },
          focus() { list.ownerDocument.activeElement = this; },
          remove() {
            if (list.ownerDocument.activeElement === this.button) list.ownerDocument.activeElement = null;
            children.delete(this);
          },
        };
      },
    },
    addEventListener(event, handler) { this[event] = handler; },
    append(row) { children.add(row); },
    replaceChildren() { children.clear(); },
  };
  const title = {};
  const actions = [];
  const picker = list.ownerDocument.createElement("button");
  const staged = new StagedList(list, title, () => actions.push(staged.items()), picker);
  return { staged, rows: () => [...children], title, actions, picker, doc: list.ownerDocument };
}

test("staging and removing preserve other rows, their order and the remove button", () => {
  const { staged, rows, title, actions } = fixture();
  const a = { key: "/a", name: "same.wav" };
  const b = { key: "/b", name: "same.wav" };
  const c = { key: "stem:c", name: "song (vocals)" };
  staged.add([a, b]);
  const [first, second] = rows();
  staged.add([{ ...a }, c]);
  assert.equal(staged.size, 3);
  assert.equal(rows()[0], first);
  assert.equal(rows()[1], second);
  assert.equal(second.button.type, "button");
  assert.equal(rows()[2].name.textContent, c.name);
  first.name.click();
  assert.equal(staged.size, 3);
  first.button.click();
  assert.equal(rows()[0], second);
  assert.deepEqual(actions, [[b, c]]);
  staged.remove([c]);
  assert.equal(title.textContent, "1 file ready");
  second.button.click();
  assert.equal(title.textContent, "0 files ready");
  assert.deepEqual(rows(), []);
});

test("removing the focused file keeps keyboard focus on the next, previous, or choose-files button", () => {
  const { staged, rows, picker, doc } = fixture();
  staged.add(["one", "two", "three", "four"].map((key) => ({ key, name: key })));
  const [one, two, three, four] = rows();
  two.button.focus();
  for (const [remove, next] of [[two, three.button], [three, four.button], [four, one.button], [one, picker]]) {
    remove.button.click();
    assert.ok(doc.activeElement === next, "focus follows the removed row");
  }
  assert.equal(staged.size, 0);
});

test("removing a file does not move focus from another control", () => {
  const { staged, rows, picker, doc } = fixture();
  staged.add(["one", "two"].map((key) => ({ key, name: key })));
  const [one, two] = rows();
  picker.focus();
  two.button.click();
  one.button.click();
  assert.equal(doc.activeElement, picker);
});

test("multipart groups bound the local spool without splitting, reordering or losing files", () => {
  const mb = 1024 * 1024;
  const files = [0, 7 * mb, 9 * mb, 1, 25 * mb, 2, 0].map((size) => ({ file: { size } }));
  assert.deepEqual([...uploadGroups([])], []);
  const groups = [...uploadGroups(files)];
  assert.deepEqual(groups.map((group) => group.length), [3, 1, 1, 2]);
  assert.ok(groups.flat().every((item, index) => item === files[index]));
  const tooMany = Array(1001).fill(files[4]);
  assert.deepEqual([...uploadGroups(tooMany)], [tooMany]);
});

test("only acknowledged upload groups leave staging after a failed batch", () => {
  const { staged } = fixture();
  const files = ["a", "b", "c"].map((key) => ({ key, name: key, file: { size: 12 * 1024 * 1024 } }));
  staged.add(files);
  const groups = uploadGroups(staged.items());
  staged.remove(groups.next().value);
  assert.equal(groups.next().value[0], files[1]);
  // The second request failed. Retry only the two remaining files.
  assert.deepEqual([...uploadGroups(staged.items())], [[files[1]], [files[2]]]);
});

test("finishing an old batch leaves new entries, including a re-added file, in place", () => {
  const { staged, rows, title, actions } = fixture();
  const file = { key: "song.wav:100:5", name: "song.wav", file: {} };
  const local = { key: "local", name: "local.wav" };
  staged.add([file, local]);
  const batch = staged.items();
  staged.clear();
  assert.equal(rows().length, 0);
  assert.equal(staged.size, 0);
  const again = { ...file };
  staged.add([again, { ...local }]);
  const [first, second] = rows();
  staged.remove(batch);
  assert.equal(rows()[0], first);
  assert.equal(rows()[1], second);
  assert.equal(staged.items()[0], again);
  assert.equal(title.textContent, "2 files ready");
  assert.deepEqual(actions, []);
});

test("the queue routes row clicks, Enter and nested button clicks through two dock listeners", () => {
  const handlers = {}, rows = new Map(), picks = [], actions = [];
  const list = {
    addEventListener(type, fn) {
      assert.equal(handlers[type], undefined);
      handlers[type] = fn;
    },
  };
  const register = bindJobRows(list, rows, (id) => picks.push(id),
    (id, entry, button) => actions.push([id, entry, button]));
  function add(id) {
    const row = { closest: (tag) => tag === "li" ? row : null };
    const entry = { row, actions: {} };
    register(row, id);
    rows.set(id, entry);
    return entry;
  }
  const first = add("a"), second = add("b");
  const button = { parentElement: second.actions };
  const icon = { closest: (tag) => tag === "button" ? button : second.row };
  let stopped = 0;
  handlers.click({ target: { closest: (tag) => first.row.closest(tag) } });
  handlers.keydown({ target: first.row, key: " " });
  handlers.keydown({ target: button, key: "Enter" });
  handlers.keydown({ target: second.row, key: "Enter" });
  handlers.click({ target: icon, stopPropagation() { stopped++; } });
  assert.deepEqual(picks, ["a", "b"]);
  assert.deepEqual(actions, [["b", second, button]]);
  assert.equal(stopped, 1);

  // A stale event must not act on a replacement with the same ID.
  rows.delete("a");
  handlers.keydown({ target: first.row, key: "Enter" });
  const replacement = add("b");
  handlers.click({ target: icon });
  handlers.keydown({ target: second.row, key: "Enter" });
  handlers.click({ target: replacement.row });
  assert.deepEqual(picks, ["a", "b", "b"]);
  assert.equal(actions.length, 1);
  assert.deepEqual(Object.keys(handlers).sort(), ["click", "keydown"]);
});

test("queue updates leave rows attached, evict deleted IDs and preserve surviving controls", () => {
  const rows = new Map();
  let created = 0, replaced = 0;
  const list = {
    children: [],
    replaceChildren(...items) { replaced++; this.children = items; },
    set innerHTML(html) { assert.match(html, /jobs-empty/); this.children = []; },
  };
  const create = (id) => ({
    row: { id, number: ++created, remove() { list.children.splice(list.children.indexOf(this), 1); } },
  });
  const fill = (entry, job) => { entry.row.name = job.name; };
  const render = (...jobs) => syncJobRows(list, rows, jobs, create, fill);
  const a = { id: "a", name: "same" }, b = { id: "b", name: "same" }, c = { id: "c", name: "new" };
  render(a, b);
  const [first, second] = list.children;
  render({ ...a, name: "changed" }, { ...b });
  assert.equal(first.name, "changed");
  assert.equal(created, 2);
  assert.equal(replaced, 1);
  render(b, a);
  assert.equal(list.children[0], second);
  assert.equal(list.children[1], first);
  render(b, c);
  assert.equal(rows.has("a"), false);
  assert.equal(list.children[0], second);
  assert.equal(created, 3);
  render(b);
  assert.equal(rows.size, 1);
  assert.equal(list.children[0], second);
  render();
  assert.equal(rows.size, 0);
  render(b);
  assert.notEqual(list.children[0], second);
});

test("deleting jobs keeps surviving controls attached unless their order changes", () => {
  const rows = new Map(), removed = [];
  let replaced = 0;
  const list = {
    children: [],
    replaceChildren(...items) { replaced++; this.children = items; },
  };
  const create = (id) => ({
    row: { id, remove() { removed.push(id); list.children.splice(list.children.indexOf(this), 1); } },
  });
  const render = (...ids) => {
    syncJobRows(list, rows, ids.map((id) => ({ id })), create, () => {});
    assert.deepEqual(list.children.map((row) => row.id), ids);
    assert.deepEqual([...rows.keys()].sort(), [...ids].sort());
  };
  render("a", "b", "c", "d", "e", "f");
  const kept = rows.get("b");
  render("a", "b", "d", "e", "f");
  render("b", "d", "e");
  assert.deepEqual(removed, ["c", "a", "f"]);
  assert.equal(replaced, 1);
  assert.equal(rows.get("b"), kept);
  render("e", "b");
  assert.equal(replaced, 2);
  render("new", "b");
  assert.equal(replaced, 3);
  assert.equal(rows.get("b"), kept);
});

test("adding jobs at one end preserves attached controls; mixed insertions or reorders rebuild", () => {
  const rows = new Map(), changes = [];
  const list = {
    children: [{ placeholder: true }],
    replaceChildren(...items) { this.children = items; changes.push("replace"); },
    append(...items) { this.children.push(...items); changes.push(items.map((item) => item.id)); },
    prepend(...items) { this.children.unshift(...items); changes.push(items.map((item) => item.id)); },
  };
  const create = (id) => ({ row: { id } });
  const render = (...ids) => {
    syncJobRows(list, rows, ids.map((id) => ({ id })), create, () => {});
    assert.deepEqual(list.children.map((row) => row.id), ids);
  };
  render("a", "b");
  const [a, b] = list.children;
  render("c", "a", "b");
  render("e", "d", "c", "a", "b");
  assert.equal(list.children[3], a);
  assert.equal(list.children[4], b);
  render("e", "d", "c", "a", "b");
  render("f", "e", "d", "c", "b", "a");
  render("f", "e", "d", "c", "b", "a", "g");
  render("i", "f", "e", "d", "c", "b", "a", "g", "h");
  assert.deepEqual(changes, ["replace", ["c"], ["e", "d"], "replace", ["g"], "replace"]);
});

test("only running rows own a bar and a restarted run paints its first percentage", () => {
  const widths = [];
  let nodes = 0, visible = null;
  const ownerDocument = {
    createElement(tag) {
      assert.equal(tag, "span");
      nodes++;
      return {
        style: { set width(value) { widths.push(value); } },
        append(fill) { this.firstChild = fill; },
        remove() { assert.equal(visible, this); visible = null; },
      };
    },
  };
  const text = { ownerDocument, before(bar) { assert.equal(visible, null); visible = bar; } };
  const entry = { text, bar: null, percent: null };
  const update = (status, fraction) => updateJobBar(entry, { status, fraction });
  for (const status of ["queued", "done", "cancelled", "error"]) update(status, 1);
  assert.equal(nodes, 0);
  update("running", null);
  const first = visible;
  assert.equal(first.className, "bar");
  update("running", 0.125);
  update("running", 0.129);
  assert.equal(visible, first);
  assert.equal(nodes, 2);
  assert.deepEqual(widths, ["0%", "13%"]);
  update("done", 1);
  assert.equal(visible, null);
  assert.equal(entry.bar, null);
  update("running", 0.13);
  assert.notEqual(visible, first);
  assert.deepEqual(widths, ["0%", "13%", "13%"]);
  update("cancelled", 0.13);
  assert.equal(visible, null);
});

test("task labels follow catalog and in-place changes but skip unchanged progress updates", () => {
  let calls = 0, writes = 0, text = "";
  const entry = { task: {
    get textContent() { return text; },
    set textContent(value) { writes++; text = value; },
  } };
  let tasks = [{ label: "Vocals" }];
  const job = { task: "vocals", tier: "high", mode: "deep", lead_back: true, format: "wav" };
  const describe = (j) => {
    calls++;
    return [tasks[0].label, j.task, j.tier, j.mode, j.lead_back, j.format].join(" ");
  };
  const update = (j) => updateTaskLabel(entry, j, tasks, describe);
  update(job);
  update({ ...job, fraction: 0.6 });
  assert.equal(calls, 1);
  for (const [key, value] of Object.entries({ task: "band", tier: "mid", mode: "clear", lead_back: false, format: "mp3" })) {
    job[key] = value;
    update(job);
  }
  assert.equal(writes, 6);
  assert.equal(text, "Vocals band mid clear false mp3");
  tasks = [...tasks];
  update(job);
  assert.equal(calls, 7);
  assert.equal(writes, 6);
  tasks = [{ label: "Other" }];
  update(job);
  assert.equal(text, "Other band mid clear false mp3");
});

function progressFixture(hidden = false) {
  const page = new EventTarget();
  page.hidden = hidden;
  let timer = null;
  page.defaultView = {
    setInterval(fn, delay) {
      assert.equal(delay, 1000);
      assert.equal(timer, null);
      timer = fn;
      return 0;
    },
    clearInterval(id) { assert.equal(id, 0); timer = null; },
  };
  const state = { snapshot: {
    jobs: [{ id: "a", status: "running" }],
    downloads: { model: { status: "running", fraction: 0 } },
  } };
  const draws = [];
  const handlers = queueProgress(page, state, {
    tick() { draws.push("clock"); },
    paintJob(job) { draws.push([job.id, job.fraction]); },
    paintDownload(id, percent) { draws.push([id, percent]); },
  });
  return {
    ...handlers, state, draws,
    clock() { timer?.(); },
    hide(value) { page.hidden = value; page.dispatchEvent(new Event("visibilitychange")); },
  };
}

test("hidden progress stays current and restores once, with one clock only while visible", () => {
  const ui = progressFixture();
  ui.updateProgressTimer(true);
  ui.updateProgressTimer(true);
  ui.clock();
  ui.hide(true);
  for (const fraction of [0.2, 0.6]) {
    ui.onProgress({ jobs: { a: { fraction } }, downloads: { model: { fraction } } });
    ui.clock();
  }
  assert.equal(ui.state.snapshot.jobs[0].fraction, 0.6);
  assert.equal(ui.state.snapshot.downloads.model.fraction, 0.6);
  assert.deepEqual(ui.draws, ["clock"]);
  ui.hide(false);
  ui.clock();
  ui.updateProgressTimer(false);
  ui.clock();
  assert.deepEqual(ui.draws, ["clock", ["a", 0.6], ["model", 60], "clock"]);
});

test("resuming uses a replacement snapshot, not completed, cancelled or removed work", () => {
  const ui = progressFixture(true);
  ui.updateProgressTimer(true);
  ui.onProgress({ jobs: { a: { fraction: 0.2 } }, downloads: { model: { fraction: 0.4 } } });
  ui.clock();
  ui.state.snapshot = {
    jobs: [{ id: "a", status: "done" }, { id: "b", status: "running", fraction: 0.7 }],
    downloads: { model: { status: "cancelled" }, other: { status: "running", fraction: 0.52 } },
  };
  ui.updateProgressTimer(false);
  ui.hide(false);
  ui.clock();
  ui.onProgress({ jobs: { b: { fraction: 0.76 }, missing: {} }, downloads: { other: { fraction: 0.523 } } });
  assert.equal(ui.state.snapshot.downloads.other.fraction, 0.523);
  ui.onProgress({ jobs: {}, downloads: { other: { fraction: 0.53 }, missing: { fraction: 1 } } });
  assert.deepEqual(ui.draws, [["b", 0.7], ["other", 52], ["b", 0.76], ["other", 53]]);
});

test("the model preview keeps prerequisites but omits an unused final vocal step", () => {
  const isolate = { models: ["split"], outputs: ["instrumental"] };
  const clean = { models: ["cleanup"], outputs: ["clean", "noise"] };
  const steps = [isolate, clean];
  assert.deepEqual(stepsForStems(steps, ["instrumental"]), [isolate]);
  assert.deepEqual(stepsForStems(steps, ["clean"]), steps);
  assert.deepEqual(stepsForStems(steps, ["instrumental", "noise"]), steps);
  const drums = [{ models: ["band"], outputs: [] }, { models: ["kit"], outputs: ["kick"] }];
  assert.deepEqual(stepsForStems(drums, ["kick"]), drums);
});

test("queue snapshots preserve model buttons and replace only changed controls", () => {
  const calls = [];
  const sides = new Map(["kept", "active", "failed", "added", "removed", "done"].map((id) =>
    [id, { replaceChildren() { calls.push(`clear ${id}`); } }]));
  const before = {
    kept: { status: "done" }, active: { status: "queued" },
    failed: { status: "error", error: "full" }, removed: { status: "running" }, done: { status: "running" },
  };
  const after = {
    kept: { status: "done" }, active: { status: "running", fraction: 0.518 },
    failed: { status: "error", error: "offline" }, added: { status: "queued" }, done: { status: "done" },
  };
  syncModelRows(sides, before, after, (id) => calls.push(id), (id, percent) => calls.push([id, percent]));
  assert.deepEqual(calls, [
    ["active", 52], "clear failed", "failed", "clear added", "added", "clear removed", "removed", "clear done", "done",
  ]);
});

function retryFixture() {
  const button = () => ({
    getAttribute(key) { return this[key]; },
    setAttribute(key, value) { this[key] = value; },
    removeAttribute(key) { delete this[key]; },
  });
  const a = button(), b = button(), detail = button();
  const state = { selected: "a" };
  const rows = new Map([["a", { retry: a }], ["b", { retry: b }]]);
  const calls = [], rendered = [];
  const post = (id) => {
    const request = Promise.withResolvers();
    calls.push({ id, ...request });
    return request.promise;
  };
  const retry = queueRetries(state, rows, detail, post, () => rendered.push(state.selected));
  return { ...retry, state, rows, a, b, detail, calls, rendered, button };
}

test("a submitted batch follows only until another selection, staging action or retry", async () => {
  const { beginFollow, selectJob, retryJob, calls, state, rendered } = retryFixture();
  const first = beginFollow();
  assert.ok(first());
  selectJob("b");
  selectJob("a");
  assert.equal(first(), false);
  selectJob(null);
  const second = beginFollow();
  selectJob(null); // new files while still in the intake view
  assert.equal(second(), false);

  const third = beginFollow();
  const pending = retryJob("a");
  assert.equal(third(), false);
  const latest = beginFollow();
  calls[0].resolve({ id: "older" });
  await pending;
  assert.ok(latest());
  assert.equal(state.selected, null);
  assert.deepEqual(rendered, []);
});

test("retry uses one request across both controls and releases them on failure or success", async () => {
  const { retryJob, calls, a, detail, rendered } = retryFixture();
  const first = retryJob("a", a);
  await retryJob("a");
  assert.equal(calls.length, 1);
  assert.equal(a["aria-disabled"], "true");
  assert.equal(detail["aria-disabled"], "true");
  const error = new Error("failed to copy");
  calls[0].reject(error);
  await assert.rejects(first, (e) => e === error);
  assert.equal(a["aria-disabled"], undefined);
  assert.equal(detail["aria-disabled"], undefined);
  const second = retryJob("a");
  await retryJob("a", a);
  calls[1].resolve({ id: "next" });
  await second;
  assert.equal(a["aria-disabled"], undefined);
  assert.equal(detail["aria-disabled"], undefined);
  assert.deepEqual(rendered, ["next"]);
  const third = retryJob("a", a);
  calls[2].resolve({ id: "another" });
  await third;
  assert.deepEqual(rendered, ["next", "another"]);
});

test("independent retries cannot steal a later selection or enable its button", async () => {
  const { retryJob, selectJob, showRetry, state, calls, a, b, detail, rendered } = retryFixture();
  const first = retryJob("a");
  selectJob("b");
  showRetry("b");
  assert.equal(detail["aria-disabled"], undefined);
  const second = retryJob("b");
  assert.deepEqual(calls.map((call) => call.id), ["a", "b"]);
  calls[0].resolve({ id: "next-a" });
  await first;
  assert.equal(a["aria-disabled"], undefined);
  assert.equal(detail["aria-disabled"], "true");
  assert.equal(b["aria-disabled"], "true");
  selectJob("a");
  selectJob("b");
  calls[1].resolve({ id: "next-b" });
  await second;
  assert.equal(state.selected, "b");
  assert.equal(detail["aria-disabled"], undefined);
  assert.deepEqual(rendered, []);
});

test("a removed row's late retry cannot affect a new row with the same id", async () => {
  const { retryJob, calls, rows, button, a, detail, rendered } = retryFixture();
  const old = retryJob("a");
  rows.delete("a");
  await retryJob("a", a);
  const replacement = button();
  rows.set("a", { retry: replacement });
  await retryJob("a", a);
  const next = retryJob("a");
  assert.equal(calls.length, 2);
  calls[0].resolve({ id: "stale" });
  await old;
  assert.equal(replacement["aria-disabled"], "true");
  assert.equal(detail["aria-disabled"], "true");
  assert.deepEqual(rendered, []);
  calls[1].resolve({ id: "fresh" });
  await next;
  assert.deepEqual(rendered, ["fresh"]);
});

test("progress reuses the running slot but never a stale job across snapshots", () => {
  const ui = progressFixture();
  let checks = 0;
  const waiting = { get id() { checks++; return "queued"; } };
  const old = ui.state.snapshot.jobs[0];
  const update = (fraction) => ui.onProgress({ jobs: { a: { fraction } }, downloads: {} });
  ui.state.snapshot.jobs.unshift(waiting);
  update(0.1);
  const scanned = checks;
  update(0.2);
  assert.equal(checks, scanned);
  const fresh = { id: "a" };
  ui.state.snapshot = { jobs: [waiting, fresh], downloads: {} };
  update(0.3);
  assert.equal(old.fraction, 0.2);
  assert.equal(fresh.fraction, 0.3);
  ui.state.snapshot.jobs.reverse();
  update(0.4);
  assert.equal(fresh.fraction, 0.4);
  ui.state.snapshot.jobs = [waiting];
  update(0.5);
  assert.deepEqual(ui.draws, [["a", 0.1], ["a", 0.2], ["a", 0.3], ["a", 0.4]]);
});

test("number-only ticks retain the last label and clear old phase progress", () => {
  const ui = progressFixture(true);
  const fields = { phase: "separate", detail: "Separating", duration: 132, device: "cpu" };
  const send = (values) => ui.onProgress({ jobs: { a: values }, downloads: {} });
  send({ ...fields, fraction: 0.1, phase_fraction: 0.2 });
  send({ fraction: 0.2, phase_fraction: 0.4 });
  const row = ui.state.snapshot.jobs[0];
  assert.deepEqual(row, { id: "a", status: "running", ...fields, fraction: 0.2, phase_fraction: 0.4 });
  send({ ...fields, phase: "encode", detail: "Finishing", fraction: 0.8, phase_fraction: null });
  send({ fraction: 0.9, phase_fraction: null });
  ui.hide(false);
  assert.equal(row.detail, "Finishing");
  assert.equal(row.phase_fraction, null);
  assert.deepEqual(ui.draws, [["a", 0.9], ["model", 0]]);
});

test("pause is only for a running split and distinguishes a request from a worker acknowledgement", () => {
  for (const status of ["queued", "done", "cancelled", "error"]) assert.equal(pauseAction({ status }), null);
  const variants = [
    [undefined, "pause", undefined],
    ["pausing", "resume", "Pausing…"],
    ["paused", "resume", "Paused"],
    ["resuming", "pause", "Resuming…"],
  ];
  for (const [pause_state, action, text] of variants) {
    const job = { status: "running", pause_state };
    assert.equal(pauseAction(job), action);
    assert.equal(pauseText(job), text);
  }
});

test("dock and detail ignore duplicate pause clicks and use the latest job after completion", async () => {
  let job = { status: "running" };
  let release;
  const commands = [];
  const change = queuePauses((id) => id === "song" ? job : undefined, (id, action) => {
    commands.push([id, action]);
    return new Promise((resolve) => { release = resolve; });
  });
  const first = change("song");
  await change("song");
  await change("other");
  assert.deepEqual(commands, [["song", "pause"]]);
  job = { status: "running", pause_state: "pausing" };
  release();
  await first;
  const second = change("song");
  assert.deepEqual(commands, [["song", "pause"], ["song", "resume"]]);
  job = { status: "done" };
  release();
  await second;
  await change("song");
  assert.equal(commands.length, 2);
});
