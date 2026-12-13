import assert from "node:assert/strict";
import { test } from "node:test";

import { StagedList, syncJobRows, updateTaskLabel } from "../../web/staging.js";

function fixture() {
  const children = new Set();
  const list = {
    ownerDocument: {
      createElement(tag) {
        return {
          tag,
          append(name, button) { this.name = name; this.button = button; button.parentElement = this; },
          closest(selector) { return selector === tag ? this : null; },
          click() { list.click({ target: this }); },
          remove() { children.delete(this); },
        };
      },
    },
    addEventListener(event, handler) { this[event] = handler; },
    append(row) { children.add(row); },
    replaceChildren() { children.clear(); },
  };
  const title = {};
  const actions = [];
  const staged = new StagedList(list, title, () => actions.push(staged.items()));
  return { staged, rows: () => [...children], title, actions };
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

test("queue updates leave rows attached, evict deleted IDs and preserve surviving controls", () => {
  const rows = new Map();
  let created = 0, replaced = 0;
  const list = {
    children: [],
    replaceChildren(...items) { replaced++; this.children = items; },
    set innerHTML(html) { assert.match(html, /jobs-empty/); this.children = []; },
  };
  const create = (id) => ({ row: { id, number: ++created } });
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
