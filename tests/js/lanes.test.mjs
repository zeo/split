import assert from "node:assert/strict";
import { test } from "node:test";

import { formatTime, rulerRenderer, rulerTicks } from "../../web/lanes.js";

test("times read as minutes and seconds", () => {
  assert.equal(formatTime(0), "0:00");
  assert.equal(formatTime(61.95), "1:01");
  assert.equal(formatTime(61.95, true), "1:01.9");
  assert.equal(formatTime(-3), "0:00");
  assert.equal(formatTime(undefined), "0:00");
});

test("ruler labels stay at least 70px apart", () => {
  const width = 900;
  const duration = 272;
  const majors = rulerTicks(duration, width).filter((t) => t.major);
  const spacing = ((majors[1].time - majors[0].time) / duration) * width;
  assert.ok(spacing >= 70, `labels ${spacing}px apart`);
  assert.equal(majors[0].time, 0);
  assert.ok(majors.at(-1).time <= duration);
});

test("four minor marks sit between labels", () => {
  const ticks = rulerTicks(60, 1000);
  assert.deepEqual(ticks.slice(0, 6).map((t) => t.major), [true, false, false, false, false, true]);
});

test("a ruler with nothing to measure is empty", () => {
  assert.deepEqual(rulerTicks(0, 800), []);
  assert.deepEqual(rulerTicks(120, 0), []);
});

test("very long files fall back to fifteen minute labels", () => {
  const majors = rulerTicks(4 * 3600, 400).filter((t) => t.major);
  assert.equal(majors[1].time, 900);
});

test("resized lanes share ruler marks until the scale or duration changes", () => {
  const loop = {};
  const children = new Set([loop]);
  const ticks = {
    clientWidth: 840,
    ownerDocument: { createElement: () => ({ style: {}, remove() { children.delete(this); } }) },
    querySelectorAll: (selector) => {
      assert.equal(selector, ".tick");
      return [...children].filter((n) => n !== loop);
    },
    append: (tick) => children.add(tick),
  };
  const paint = rulerRenderer(ticks);
  paint(60);
  const original = ticks.querySelectorAll(".tick");
  assert.equal(original[5].textContent, "0:05");
  assert.equal(original[1].className, "tick minor");
  ticks.clientWidth = 841;
  paint(60);
  assert.equal(ticks.querySelectorAll(".tick")[0], original[0]);
  ticks.clientWidth = 839;
  paint(60);
  assert.equal(ticks.querySelectorAll(".tick")[5].textContent, "0:10");
  paint(61);
  assert.equal(ticks.querySelectorAll(".tick")[5].style.left, `${(10 / 61) * 100}%`);
  ticks.clientWidth = 0;
  paint(61);
  assert.deepEqual([...children], [loop]);
  ticks.clientWidth = 839;
  paint(61);
  assert.equal(ticks.querySelectorAll(".tick")[5].textContent, "0:10");
  paint(0);
  assert.deepEqual([...children], [loop]);
});
