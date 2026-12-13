import assert from "node:assert/strict";
import { test } from "node:test";

import { StagedList } from "../../web/staging.js";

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
