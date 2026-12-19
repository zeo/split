import assert from "node:assert/strict";
import { test } from "node:test";

import { drawLaneWave, drawWave, formatTime, observeLanes, removeLanes, revealPlayed, rulerRenderer, rulerTicks, TimelineDrag } from "../../web/lanes.js";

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

function fakeObservers(t) {
  const previous = globalThis.ResizeObserver;
  const observers = [];
  globalThis.ResizeObserver = class {
    targets = new Set();
    constructor(callback) {
      this.callback = callback;
      observers.push(this);
    }
    observe(target) { this.targets.add(target); }
    disconnect() { this.targets.clear(); }
  };
  t.after(() => {
    if (previous === undefined) delete globalThis.ResizeObserver;
    else globalThis.ResizeObserver = previous;
  });
  return observers;
}

test("a resize draws only changed lanes, then refreshes their shared ruler once", (t) => {
  const observers = fakeObservers(t);
  const calls = [];
  const lanes = [0, 1, 2].map((id) => ({ dim: {}, draw: () => calls.push(id) }));
  const stop = observeLanes(lanes, () => calls.push("ruler"));
  assert.equal(observers.length, 1);
  const [observer] = observers;
  assert.deepEqual([...observer.targets], lanes.map((lane) => lane.dim));
  const entries = lanes.map((lane) => ({ target: lane.dim }));
  observer.callback([entries[0], entries[2]]);
  observer.callback([entries[1]]);
  assert.deepEqual(calls, [0, 2, "ruler", 1, "ruler"]);
  stop();
  assert.equal(observer.targets.size, 0);
  observer.callback(entries); // a delivery from the previous session
  assert.equal(calls.length, 5);
});

test("a stack resize updates the ruler even when lanes stay capped, but not after closing", (t) => {
  const observers = fakeObservers(t);
  const stack = {};
  const calls = [];
  const lane = { dim: {}, draw: () => calls.push("draw") };
  const stop = observeLanes([lane], () => calls.push("ruler"), stack);
  const [observer] = observers;
  assert.ok(observer.targets.has(stack));
  observer.callback([{ target: stack }]);
  assert.deepEqual(calls, ["ruler"]);
  observer.callback([{ target: stack }, { target: lane.dim }]);
  assert.deepEqual(calls, ["ruler", "draw", "ruler"]);
  stop();
  observer.callback([{ target: stack }]); // the next session reuses this same stack
  assert.equal(observer.targets.size, 0);
  assert.equal(calls.length, 3);
});

test("a broken lane still reports its error without blocking other lanes", (t) => {
  const observers = fakeObservers(t);
  const jobs = [];
  const calls = [];
  const failure = new Error("overlay unavailable");
  const broken = { dim: {}, draw() { throw failure; } };
  const working = { dim: {}, draw() { calls.push("lane"); } };
  const stop = observeLanes([broken, working], () => calls.push("ruler"));
  const schedule = t.mock.method(globalThis, "queueMicrotask", (job) => jobs.push(job));
  observers[0].callback([{ target: broken.dim }, { target: working.dim }]);
  schedule.mock.restore();
  assert.deepEqual(calls, ["lane", "ruler"]);
  assert.equal(jobs.length, 1);
  assert.throws(jobs[0], (error) => error === failure);
  stop();
});

function waveCanvas(width = 2, height = 10, dim = "0.5") {
  const pen = {
    paths: [],
    setTransform(...args) { this.transform = args; },
    clearRect(...args) { this.cleared = args; },
    beginPath() { this.path = []; },
    rect(...args) { this.path.push(args); },
    fill() { this.paths.push({ alpha: this.globalAlpha, rects: this.path }); },
  };
  return { clientWidth: width, clientHeight: height, dim, pen, getContext: () => pen };
}

globalThis.window = { devicePixelRatio: 1.5 };
globalThis.getComputedStyle = (canvas) => ({ getPropertyValue: () => canvas.dim });

test("closing a session releases both waveform bitmaps before detaching each lane", () => {
  const removed = [];
  const lanes = ["vocals", "bass"].map((stem) => {
    const dim = waveCanvas(), lit = waveCanvas();
    drawWave(dim, { peak: [1], rms: [0.5] }, "#abc", 0.32, lit);
    assert.ok(dim.width && lit.width);
    return { dim, lit, node: { remove() { removed.push([stem, dim.width, lit.width]); } } };
  });
  removeLanes(lanes);
  assert.deepEqual(removed, [["vocals", 0, 0], ["bass", 0, 0]]);
});

test("blank lanes need no bitmaps while loading, on resize or after a seek", () => {
  for (const peaks of [null, { peak: [], rms: [] }]) {
    const lane = { dim: waveCanvas(), lit: waveCanvas(), peaks };
    const session = { lanes: [lane] };
    const noColor = () => assert.fail("no colors needed until the waveform is ready");
    drawLaneWave(lane, session.playedLayer, noColor);
    revealPlayed(session, 50, noColor);
    drawLaneWave(lane, session.playedLayer, noColor);
    assert.equal(lane.dim.width, undefined);
    assert.equal(lane.lit.width, undefined);
    lane.peaks = { peak: [1], rms: [0.2] };
    drawLaneWave(lane, session.playedLayer, () => "#abc");
    assert.equal(lane.dim.pen.paths.length, 2);
    assert.equal(lane.lit.pen.paths.length, 2);
  }
});

test("the first seek or play reveals ready waveforms once, even when some arrive late", () => {
  const peaks = { peak: [1, 0.1], rms: [0.2, 0.05] };
  const makeLane = (stem, peaks) => ({ stem, peaks, dim: waveCanvas(), lit: waveCanvas() });
  const first = makeLane("bass", peaks);
  const late = makeLane("vocals", null);
  const session = { lanes: [first, late] };
  const colorOf = (stem) => stem === "bass" ? "#abc" : "#eef";
  revealPlayed(session, 0, colorOf);
  assert.equal(first.lit.width, undefined);
  assert.ok(!session.playedLayer);
  revealPlayed(session, 0.001, colorOf);
  assert.equal(session.playedLayer, true);
  assert.equal(first.lit.pen.fillStyle, "#abc");
  assert.equal(first.dim.width, undefined);
  assert.equal(late.lit.width, undefined);
  late.peaks = peaks;
  drawLaneWave(late, session.playedLayer, colorOf);
  assert.deepEqual(late.lit.pen.paths, first.lit.pen.paths);
  assert.equal(late.lit.pen.fillStyle, "#eef");
  for (const progress of [90, 0, 1]) revealPlayed(session, progress, colorOf);
  for (const lane of session.lanes) assert.equal(lane.lit.pen.paths.length, 2);
});

test("played and dim waveforms share geometry, not contrast or canvas state", () => {
  const dim = waveCanvas();
  const lit = waveCanvas(2, 10, "0.34");
  let reads = 0;
  const peaks = { peak: [0, 0, 0.5, 1], rms: [0, 0, 0, 0] };
  Object.defineProperty(peaks.peak, 0, { get() { reads++; return 0; } });
  drawWave(dim, peaks, "#abc", 0.32, lit);
  assert.equal(reads, 1);
  assert.deepEqual(dim.pen.paths.map((p) => p.alpha), [0.16, 0.32]);
  assert.deepEqual(lit.pen.paths.map((p) => p.alpha), [0.34, 1]);
  for (const canvas of [dim, lit]) {
    assert.deepEqual([canvas.width, canvas.height], [3, 15]);
    assert.deepEqual(canvas.pen.transform, [1.5, 0, 0, 1.5, 0, 0]);
    assert.deepEqual(canvas.pen.cleared, [0, 0, 2, 10]);
    assert.equal(canvas.pen.fillStyle, "#abc");
    assert.equal(canvas.pen.globalAlpha, 1);
    assert.deepEqual(canvas.pen.paths[0].rects, [[0, 4.5, 1, 1], [1, 3, 1, 4]]);
    assert.deepEqual(canvas.pen.paths[1].rects, [[0, 4.5, 1, 1], [1, 4.5, 1, 1]]);
  }
});

test("a waveform repaint resets context once unless both pixel dimensions change", (t) => {
  const ratio = window.devicePixelRatio;
  t.after(() => { window.devicePixelRatio = ratio; });
  const canvas = waveCanvas();
  const size = { width: 300, height: 150 };
  const resets = [];
  for (const key of ["width", "height"]) {
    Object.defineProperty(canvas, key, {
      get() { return size[key]; },
      set(value) {
        size[key] = value;
        resets.push(key);
        canvas.pen.paths.length = 0;
        canvas.pen.transform = null;
      },
    });
  }
  const paint = (width, height, expected) => {
    canvas.clientWidth = width;
    canvas.clientHeight = height;
    drawWave(canvas, { peak: [1], rms: [0] }, "#abc");
    assert.deepEqual(resets.splice(0), expected);
    if (!expected.length) return;
    const dpr = window.devicePixelRatio;
    assert.deepEqual(size, { width: Math.round(width * dpr), height: Math.round(height * dpr) });
    assert.deepEqual(canvas.pen.transform, [dpr, 0, 0, dpr, 0, 0]);
    assert.deepEqual(canvas.pen.cleared, [0, 0, width, height]);
    assert.equal(canvas.pen.paths.length, 2);
  };
  paint(4, 8, ["width", "height"]);
  paint(6, 8, ["width"]);
  paint(6, 10, ["height"]);
  paint(6, 10, ["width"]);
  paint(0, 10, []);
  window.devicePixelRatio = 2;
  paint(6, 10, ["width", "height"]);
});

test("uneven waveform columns aggregate or repeat buckets without skipping the last", () => {
  const values = [0.2, 0.4, 0.6, 0.8, 1];
  for (const expected of [[0.2, 0.6, 1], [0.2, 0.2, 0.4, 0.6, 0.6, 0.8, 1]]) {
    const dim = waveCanvas(expected.length, 26);
    const lit = waveCanvas(expected.length, 26);
    drawWave(dim, { peak: values, rms: values }, "#abc", 0.32, lit);
    const rects = expected.map((value, x) => {
      const extent = value ** 0.62 * 10;
      return [x, 13 - extent, 1, extent * 2];
    });
    for (const canvas of [dim, lit]) {
      for (const path of canvas.pen.paths) assert.deepEqual(path.rects, rects);
    }
  }
});

test("differently sized and hidden waveform layers still draw independently", () => {
  const peaks = { peak: [1, 0], rms: [0.2, 0] };
  for (const [width, height] of [[0, 10], [2, 0], [1, 10], [2, 15]]) {
    const dim = waveCanvas(width, height);
    const lit = waveCanvas();
    drawWave(dim, peaks, "#abc", 0.32, lit);
    const single = waveCanvas(width, height);
    drawWave(single, peaks, "#abc", 0.32);
    assert.deepEqual(dim.pen.paths, single.pen.paths);
    assert.equal(lit.pen.paths[0].rects.length, 2);
    assert.deepEqual(lit.pen.paths[0].rects[0], [0, 3, 1, 4]);
  }
});

test("an unavailable overlay does not suppress the base waveform or its error", () => {
  const dim = waveCanvas();
  const lit = waveCanvas();
  lit.getContext = () => null;
  assert.throws(() => drawWave(dim, { peak: [1], rms: [1] }, "#abc", 0.32, lit), TypeError);
  assert.equal(dim.pen.paths.length, 2);
});

test("loading clears both canvases, and a reused canvas gets two separate paints", () => {
  const dim = waveCanvas();
  const lit = waveCanvas();
  drawWave(dim, null, "#abc", 0.32, lit);
  for (const canvas of [dim, lit]) {
    assert.deepEqual(canvas.pen.cleared, [0, 0, 2, 10]);
    assert.deepEqual(canvas.pen.paths, []);
  }
  drawWave(dim, { peak: [1], rms: [1] }, "#abc", 0.32, dim);
  assert.deepEqual(dim.pen.paths.map((p) => p.alpha), [0.16, 0.32, 0.5, 1]);
});

class CaptureTarget extends EventTarget {
  setPointerCapture(id) { this.captured = id; }
  hasPointerCapture(id) { return this.captured === id; }
  releasePointerCapture(id) { this.end("lostpointercapture", id); }
  end(type, pointerId) {
    if (this.hasPointerCapture(pointerId)) this.captured = null;
    const event = Object.assign(new Event(type), { pointerId });
    this.dispatchEvent(event);
    return event;
  }
}

test("only the captured pointer can move or commit the current gesture", () => {
  const ticks = new CaptureTarget();
  const wave = new CaptureTarget();
  const drag = new TimelineDrag();
  const finished = [];
  assert.ok(drag.start(ticks, 7, (up) => finished.push(up)));
  assert.equal(drag.start(wave, 8), false);
  assert.equal(drag.owns(wave, 7), false);
  assert.equal(drag.owns(ticks, 8), false);
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) ticks.end(type, 8);
  assert.ok(drag.owns(ticks, 7));
  const up = ticks.end("pointerup", 7);
  ticks.end("lostpointercapture", 7);
  assert.deepEqual(finished, [up]);
  assert.equal(drag.active, false);
});

test("cancel, capture loss and session close discard a draft and detach the old gesture", () => {
  for (const type of ["pointercancel", "lostpointercapture", "close"]) {
    const node = new CaptureTarget();
    const drag = new TimelineDrag();
    const finished = [];
    drag.start(node, 1, (up) => finished.push(up));
    if (type === "close") drag.cancel();
    else node.end(type, 1);
    assert.equal(drag.owns(node, 1), false);
    assert.equal(node.hasPointerCapture(1), false);
    node.end("pointerup", 1);
    drag.cancel();
    assert.deepEqual(finished, [null]);
    assert.ok(drag.start(node, 1));
    node.end("pointerup", 1);
    assert.equal(drag.active, false);
    assert.deepEqual(finished, [null]);
  }
});

test("fractional resize notifications reuse only the same waveform geometry", (t) => {
  const observers = fakeObservers(t);
  const ratio = window.devicePixelRatio;
  t.after(() => { window.devicePixelRatio = ratio; });
  const stack = {};
  const dim = { clientWidth: 700, clientHeight: 55 };
  const lit = { clientWidth: 700, clientHeight: 55 };
  let paints = 0, rulers = 0;
  const stop = observeLanes([{ dim, lit, draw() { paints++; } }], () => { rulers++; }, stack);
  const change = (width) => observers[0].callback([{ target: dim, contentRect: { width } }, { target: stack }]);
  change(700);
  change(700.25);
  change(700.4);
  assert.deepEqual([paints, rulers], [1, 3]);
  dim.clientWidth++;
  change(700.51);
  lit.clientHeight++;
  change(700.7);
  window.devicePixelRatio = ratio + 0.1;
  change(700.95);
  assert.deepEqual([paints, rulers], [4, 6]);
  stop();
  change(701.02);
  assert.deepEqual([paints, rulers], [4, 6]);
});

test("a failed waveform repaint is retried at the same size", (t) => {
  const observers = fakeObservers(t);
  const failures = [];
  const previous = globalThis.queueMicrotask;
  globalThis.queueMicrotask = (fn) => { try { fn(); } catch (error) { failures.push(error.message); } };
  t.after(() => { globalThis.queueMicrotask = previous; });
  const dim = { clientWidth: 10, clientHeight: 5 };
  let attempts = 0;
  const stop = observeLanes([{ dim, draw() { if (++attempts === 1) throw Error("context"); } }], () => {});
  for (let i = 0; i < 3; i++) observers[0].callback([{ target: dim }]);
  assert.deepEqual(failures, ["context"]);
  assert.equal(attempts, 2);
  stop();
});
