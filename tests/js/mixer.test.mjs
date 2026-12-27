import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import { playbackFrames } from "../../web/lanes.js";
import { Mixer, wrap } from "../../web/mixer.js";

// just enough of the web audio graph for the mixer's bookkeeping
class FakeParam {
  constructor() {
    this.value = 1;
  }
  setTargetAtTime(value) {
    this.value = value;
  }
}

class FakeNode {
  constructor() {
    this.gain = new FakeParam();
  }
  connect(next) {
    return next;
  }
  disconnect() {}
}

const started = [];

class FakeSource extends FakeNode {
  start(when, offset) {
    this.started = { when, offset };
    started.push(this);
  }
  stop() {}
}

class FakeContext {
  constructor() {
    this.currentTime = 10;
    this.destination = new FakeNode();
  }
  createGain() {
    return new FakeNode();
  }
  createAnalyser() {
    return new FakeNode();
  }
  createBufferSource() {
    return new FakeSource();
  }
  async decodeAudioData() {
    return { duration: 30 };
  }
  async resume() {}
}

globalThis.AudioContext = FakeContext;
globalThis.fetch = async (url) => ({ ok: url !== "missing", status: url === "missing" ? 404 : 200, arrayBuffer: async () => new ArrayBuffer(8) });

let mixer;

beforeEach(async () => {
  started.length = 0;
  mixer = new Mixer();
  await mixer.load(["original", "vocals", "drums"].map((stem) => ({ stem, url: stem })), 30);
});

const gainOf = (stem) => mixer.channels.get(stem).gain.gain.value;

test("solo silences every other lane, mute only its own", () => {
  mixer.set("vocals", { solo: true });
  assert.deepEqual(["original", "vocals", "drums"].map((s) => mixer.audible(s)), [false, true, false]);
  mixer.set("vocals", { solo: false });
  mixer.set("drums", { mute: true });
  assert.equal(gainOf("drums"), 0);
  assert.equal(gainOf("vocals"), 1);
});

test("gain follows decibels and bottoms out at -60", () => {
  mixer.set("vocals", { db: -6 });
  assert.ok(Math.abs(gainOf("vocals") - 0.501) < 0.001);
  mixer.set("vocals", { db: -60 });
  assert.equal(gainOf("vocals"), 0);
});

test("the a/b reference is the only thing heard while it is on", () => {
  mixer.referenceStem = "original";
  mixer.set("original", { mute: true });
  mixer.setReference(true);
  assert.equal(gainOf("original"), 1);
  assert.equal(gainOf("vocals"), 0);
  mixer.setReference(false);
  assert.equal(gainOf("original"), 0);
  assert.equal(gainOf("vocals"), 1);
});

test("a/b does nothing without a reference lane", () => {
  mixer.referenceStem = null;
  mixer.setReference(true);
  assert.equal(mixer.reference, false);
});

test("loops wrap playback between their ends", () => {
  const loop = { start: 10, end: 14 };
  assert.equal(wrap(12, loop), 12);
  assert.equal(wrap(14, loop), 10);
  assert.equal(wrap(17, loop), 13);
  assert.equal(wrap(17, null), 17);
});

test("setting a region turns looping on and orders its ends", () => {
  mixer.setRegion(20, 5);
  assert.deepEqual(mixer.region, { start: 5, end: 20 });
  assert.equal(mixer.looping, true);
  mixer.setRegion(3, 3.1);
  assert.equal(mixer.region, null);
  assert.equal(mixer.looping, false);
});

test("playing with a loop starts inside it and every source loops", async () => {
  mixer.setRegion(5, 9);
  mixer.seek(20);
  await mixer.play();
  assert.equal(started.length, 3);
  for (const source of started) {
    assert.equal(source.loop, true);
    assert.equal(source.loopStart, 5);
    assert.equal(source.loopEnd, 9);
    assert.equal(source.started.offset, 5);
  }
  mixer.context.currentTime += 6;
  // sources start 40 ms after play, so 6 s later 5.96 s have played: 4 to the loop end, then 1.96 more
  assert.ok(Math.abs(mixer.position() - 6.96) < 1e-9);
});

test("turning the loop off keeps the region for later", () => {
  mixer.setRegion(5, 9);
  mixer.setLooping(false);
  assert.equal(mixer.loop, null);
  assert.deepEqual(mixer.region, { start: 5, end: 9 });
  mixer.setLooping(true);
  assert.deepEqual(mixer.loop, { start: 5, end: 9 });
});

// play() waits on the audio context before it starts the new sources
const settle = () => new Promise((resolve) => setImmediate(resolve));
const restartedAt = () => started.at(-1).started.offset;

test("turning a running loop off keeps the playhead where it was heard", async () => {
  mixer.setRegion(5, 9);
  await mixer.play();
  mixer.context.currentTime += 6;
  mixer.setLooping(false);
  await settle();
  assert.ok(Math.abs(restartedAt() - 6.96) < 1e-9, `restarted at ${restartedAt()}`);
});

test("widening a running loop keeps the playhead where it was heard", async () => {
  mixer.setRegion(5, 9);
  await mixer.play();
  mixer.context.currentTime += 6;
  mixer.setRegion(5, 12);
  await settle();
  assert.ok(Math.abs(restartedAt() - 6.96) < 1e-9, `restarted at ${restartedAt()}`);
});

test("playback ends at the end of the file when nothing loops", async () => {
  let ended = 0;
  mixer.onEnded = () => ended++;
  mixer.seek(29.5);
  await mixer.play();
  mixer.context.currentTime += 1;
  mixer.tick();
  assert.equal(ended, 1);
  assert.equal(mixer.playing, false);
  assert.equal(mixer.position(), 0);
});

test("a stem the server cannot serve fails the load with its status", async () => {
  await assert.rejects(mixer.load([{ stem: "vocals", url: "missing" }], 30), /vocals track answered 404/);
});

test("the speakers open at a common song rate and keep the device's for any other", async (t) => {
  const opened = [];
  t.mock.property(globalThis, "AudioContext", class extends FakeContext {
    constructor({ sampleRate }) {
      super();
      opened.push(sampleRate);
    }
    async close() {}
  });
  const player = new Mixer();
  for (const rate of [44100, 48000, 96000, null]) await player.load([{ stem: "vocals", url: "vocals" }], 30, null, rate);
  assert.deepEqual(opened, [44100, 48000, undefined, undefined]);
});

test("mixdown levels follow the faders and solo, but not the a/b switch", () => {
  mixer.referenceStem = "original";
  mixer.set("vocals", { db: -6 });
  mixer.setReference(true);
  const levels = mixer.levels();
  assert.deepEqual(Object.keys(levels), ["vocals", "drums"]);
  assert.ok(Math.abs(levels.vocals - 0.501) < 0.001);
  assert.equal(levels.drums, 1);
  mixer.set("drums", { solo: true });
  assert.deepEqual(mixer.levels(), { vocals: 0, drums: 1 });
});

// Advance the UI one frame at a time, including gaps while media playback restarts.
function framesFor(t, player) {
  const frames = [];
  const previous = globalThis.requestAnimationFrame;
  globalThis.requestAnimationFrame = (callback) => frames.push(callback);
  t.after(() => {
    if (previous === undefined) delete globalThis.requestAnimationFrame;
    else globalThis.requestAnimationFrame = previous;
  });
  const drawn = [];
  player.onPositionChange = playbackFrames(player, () => drawn.push(player.position()));
  return {
    drawn,
    paint() {
      assert.equal(frames.length, 1);
      frames.shift()();
    },
    idle: () => assert.equal(frames.length, 0),
  };
}

test("paused seeks coalesce and playback paints its last position before sleeping", async (t) => {
  const frames = framesFor(t, mixer);
  frames.idle();
  mixer.seek(2);
  mixer.seek(4);
  frames.paint();
  assert.deepEqual(frames.drawn, [4]);
  frames.idle();
  await mixer.play();
  frames.paint();
  mixer.context.currentTime += 1;
  mixer.pause();
  frames.paint();
  assert.equal(frames.drawn.at(-1), mixer.position());
  frames.idle();
  mixer.seek(29.5);
  await mixer.play();
  mixer.context.currentTime += 1;
  frames.paint();
  assert.equal(frames.drawn.at(-1), 0);
  frames.idle();
});

test("a delayed media restart wakes the playhead again, but a closed session does not", async (t) => {
  const frames = framesFor(t, mixer);
  mixer.mode = "media";
  for (const channel of mixer.channels.values()) channel.element = { pause() {}, async play() {} };
  await mixer.play();
  let resume;
  const waiting = new Promise((resolve) => { resume = resolve; });
  mixer.channels.get("vocals").element.play = () => waiting;
  mixer.seek(7);
  await settle();
  frames.paint();
  frames.idle();
  resume();
  await settle();
  frames.paint();
  assert.equal(frames.drawn.at(-1), 7);
  mixer.seek(12);
  mixer.dispose();
  await settle();
  frames.paint();
  frames.idle();
  assert.equal(mixer.playing, false);
});

test("meters use the entire analyser block, including a muted lane's fading tail", async () => {
  const { analyser, scratch } = mixer.channels.get("vocals");
  const frame = new Float32Array(1024);
  let reads = 0;
  analyser.getFloatTimeDomainData = (target) => {
    reads++;
    assert.equal(target, scratch);
    target.set(frame);
  };
  assert.equal(mixer.level("vocals"), 0);
  assert.equal(reads, 0);
  await mixer.play();
  assert.equal(mixer.level("missing"), 0);
  assert.equal(mixer.level("vocals"), 0);
  frame[0] = 0.125;
  frame[1023] = -0.75;
  mixer.set("vocals", { mute: true });
  const rms = Math.sqrt((0.125 ** 2 + 0.75 ** 2) / frame.length);
  assert.equal(mixer.level("vocals"), (20 * Math.log10(rms + 1e-9) + 54) / 54);
  frame.fill(-1);
  assert.equal(mixer.level("vocals"), 1);
  mixer.pause();
  assert.equal(mixer.level("vocals"), 0);
  assert.equal(reads, 3);
});

test("a meter looks up its block's length once, not at every sample", async () => {
  const { analyser, scratch } = mixer.channels.get("vocals");
  analyser.getFloatTimeDomainData = (target) => target.fill(-1);
  let lookups = 0;
  Object.defineProperty(scratch, "length", { get: () => (lookups++, 1024) });
  await mixer.play();
  assert.equal(mixer.level("vocals"), 1);
  assert.equal(lookups, 1);
});

test("a lane queued behind another song releases its stale body without buffering it", async (t) => {
  const delayed = Promise.withResolvers();
  const ready = [];
  let cancelled = 0;
  t.mock.method(globalThis, "fetch", async (url) =>
    url === "old" ? delayed.promise : new Response(new Uint8Array(8)));
  const load = (url) => mixer.load([{ stem: "vocals", url }], 30, () => ready.push(url));
  const pending = load("old");
  assert.equal(await load("new"), true);
  delayed.resolve(new Response(new ReadableStream({
    start(controller) { controller.enqueue(new Uint8Array(8)); },
    pull(controller) { controller.close(); },
    cancel() { cancelled++; },
  })));
  assert.equal(await pending, false);
  assert.equal(cancelled, 1);
  assert.deepEqual(ready, ["new"]);
  assert.equal(mixer.channels.get("vocals").buffer.duration, 30);
});

test("closing during a body read still skips the obsolete decode", async (t) => {
  const body = Promise.withResolvers();
  let started = false;
  t.mock.method(globalThis, "fetch", async () => ({
    ok: true,
    arrayBuffer() {
      started = true;
      return body.promise;
    },
  }));
  t.mock.method(mixer.context, "decodeAudioData", () => assert.fail("stale decode"));
  const pending = mixer.load([{ stem: "vocals", url: "old" }], 30);
  await settle();
  assert.equal(started, true);
  mixer.dispose();
  body.resolve(new ArrayBuffer(8));
  assert.equal(await pending, false);
});

test("switching previews aborts both pending headers and in-flight audio reads", async (t) => {
  const waiting = [];
  const ready = [];
  t.mock.method(globalThis, "fetch", async (url, { signal }) => {
    if (url === "new") return new Response(new Uint8Array(8));
    const pending = () => new Promise((resolve, reject) => {
      waiting.push(signal);
      signal.addEventListener("abort", () => reject(signal.reason), { once: true });
    });
    return url === "headers" ? pending() : { ok: true, arrayBuffer: pending };
  });
  const old = mixer.load(["headers", "body"].map((stem) => ({ stem, url: stem })), 30, (stem) => ready.push(stem));
  await settle();
  assert.equal(waiting.length, 2);
  assert.ok(waiting.every((signal) => !signal.aborted));
  const next = mixer.load([{ stem: "headers", url: "headers" }], 20);
  assert.equal(waiting.length, 3);
  assert.ok(waiting[0].aborted && waiting[1].aborted);
  assert.equal(await old, false);
  // Cleanup of the old request must leave the new one cancellable.
  assert.equal(waiting[2].aborted, false);
  mixer.dispose();
  assert.equal(waiting[2].aborted, true);
  assert.equal(await next, false);
  assert.equal(await mixer.load([{ stem: "new", url: "new" }], 10, (stem) => ready.push(stem)), true);
  assert.deepEqual(ready, ["new"]);
});

test("a failed lane aborts the remaining audio requests without hiding the failure", async (t) => {
  const bad = Promise.withResolvers();
  let reading;
  t.mock.method(globalThis, "fetch", async (url, { signal }) => {
    if (url === "bad") return bad.promise;
    return {
      ok: true,
      arrayBuffer: () => new Promise((resolve, reject) => {
        reading = signal;
        signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      }),
    };
  });
  const loading = mixer.load(["bad", "slow"].map((stem) => ({ stem, url: stem })), 30);
  await settle();
  assert.equal(reading.aborted, false);
  bad.resolve({ ok: false, status: 404 });
  await assert.rejects(loading, /bad track answered 404/);
  assert.equal(reading.aborted, true);
});

test("failing to cancel an abandoned body does not fail the new session", async (t) => {
  const delayed = Promise.withResolvers();
  t.mock.method(globalThis, "fetch", async (url) =>
    url === "old" ? delayed.promise : new Response(new Uint8Array(8)));
  const load = (url) => mixer.load([{ stem: "vocals", url }], 30);
  const old = load("old");
  assert.equal(await load("new"), true);
  delayed.resolve(new Response(new ReadableStream({
    cancel() { throw new Error("old stream closed"); },
  })));
  assert.equal(await old, false);
  assert.equal(mixer.channels.get("vocals").buffer.duration, 30);
});

test("failed previews release decoded audio and ignore still loading lanes", async (t) => {
  const fail = Promise.withResolvers();
  const header = Promise.withResolvers();
  const body = Promise.withResolvers();
  const decode = Promise.withResolvers();
  const ready = [];
  let cancelled = 0;
  t.mock.method(globalThis, "fetch", async (url) => {
    if (url === "bad") return fail.promise;
    if (url === "queued") return header.promise;
    return { ok: true, arrayBuffer: async () => url === "reading" ? body.promise : url };
  });
  const calls = [];
  t.mock.method(mixer.context, "decodeAudioData", async (url) => {
    calls.push(url);
    if (url === "decoding") await decode.promise;
    return { duration: 30 };
  });
  const stems = ["first", "bad", "queued", "reading", "decoding"];
  const loading = mixer.load(stems.map((stem) => ({ stem, url: stem })), 30, (stem) => ready.push(stem));
  await settle();
  assert.equal(mixer.channels.get("first").buffer.duration, 30);
  fail.resolve({ ok: false, status: 404 });
  await assert.rejects(loading, /bad track answered 404/);
  assert.equal(mixer.channels.get("first").buffer, null);
  header.resolve({ ok: true, body: { cancel() { cancelled++; } } });
  body.resolve("reading");
  decode.resolve();
  await settle();
  assert.deepEqual(calls, ["first", "decoding"]);
  assert.deepEqual(ready, ["first"]);
  assert.equal(cancelled, 1);
  for (const channel of mixer.channels.values()) assert.equal(channel.buffer, null);
  mixer.set("first", { mute: true });
  assert.equal(gainOf("first"), 0);
});

test("a stale decode error cannot release a replacement preview", async (t) => {
  const decode = Promise.withResolvers();
  t.mock.method(globalThis, "fetch", async (url) => ({ ok: true, arrayBuffer: async () => url }));
  t.mock.method(mixer.context, "decodeAudioData", async (url) => url === "old" ? decode.promise : { duration: 20 });
  const old = mixer.load([{ stem: "vocals", url: "old" }], 30);
  await settle();
  assert.equal(await mixer.load([{ stem: "vocals", url: "new" }], 20), true);
  decode.reject(new Error("broken audio"));
  await assert.rejects(old, /broken audio/);
  await mixer.play();
  assert.equal(started.length, 1);
  assert.equal(started[0].buffer.duration, 20);
});

test("the first preview error returns before stale siblings settle, and a retry survives them", async (t) => {
  const first = Promise.withResolvers();
  const late = Promise.withResolvers();
  const queued = Promise.withResolvers();
  const ready = [];
  let cancelled = 0;
  t.mock.method(globalThis, "fetch", async (url) => {
    if (url === "queued") return queued.promise;
    return { ok: true, arrayBuffer: async () => url === "late" ? late.promise : url };
  });
  t.mock.method(mixer.context, "decodeAudioData", async (url) => url === "bad" ? first.promise : { duration: 10 });
  const stems = ["bad", "late", "queued"].map((stem) => ({ stem, url: stem }));
  const load = mixer.load(stems, 20, (stem) => ready.push(stem));
  await settle();
  const failure = new DOMException("broken first track", "AbortError");
  first.reject(failure);
  await assert.rejects(load, (error) => error === failure);
  assert.equal(await mixer.load([{ stem: "bad", url: "retry" }], 10, (stem) => ready.push(stem)), true);
  late.reject(new Error("delayed body failure"));
  queued.resolve({ ok: true, body: { cancel() { cancelled++; throw new Error("already closed"); } } });
  await settle();
  assert.equal(cancelled, 1);
  assert.deepEqual(ready, ["bad"]);
  assert.equal(mixer.channels.get("bad").buffer.duration, 10);
});

test("long previews still stream through media elements without fetching buffers", async (t) => {
  const previous = globalThis.Audio;
  globalThis.Audio = class {
    play() { this.running = true; }
    pause() { this.running = false; }
  };
  t.after(() => {
    if (previous === undefined) delete globalThis.Audio;
    else globalThis.Audio = previous;
  });
  t.mock.method(globalThis, "fetch", () => assert.fail("unexpected buffer fetch"));
  const elements = [];
  mixer.context.createMediaElementSource = (element) => { elements.push(element); return new FakeNode(); };
  const tracks = ["original", "vocals"].map((stem) => ({ stem, url: stem }));
  const ready = [];
  assert.equal(await mixer.load(tracks, 1801, (stem) => ready.push(stem)), true);
  assert.equal(mixer.mode, "media");
  assert.deepEqual(ready, ["original", "vocals"]);
  assert.deepEqual(elements.map((node) => node.src), ready);
  await mixer.play();
  assert.ok(elements.every((node) => node.running));
  const close = t.mock.fn();
  mixer.context.close = close;
  mixer.dispose();
  assert.equal(close.mock.callCount(), 1);
  assert.equal(mixer.context, null);
  assert.ok(elements.every((node) => !node.running && node.src === ""));

  const full = ["original", "vocals", "drums", "bass", "guitar", "piano", "other"];
  for (const count of [4, 5, 7]) {
    const lanes = full.slice(0, count);
    elements.length = 0;
    mixer.ensureContext().createMediaElementSource = (element) => { elements.push(element); return new FakeNode(); };
    assert.ok(await mixer.load(lanes.map((stem) => ({ stem, url: stem })), 1000));
    const expected = lanes;
    assert.deepEqual(elements.map((node) => node.src), expected);
    assert.ok(elements.every((node) => node.preload === (count === 4 ? "auto" : "metadata")));
    assert.ok(await mixer.play());
    mixer.dispose();
    assert.ok(elements.every((node) => !node.running && node.src === ""));
  }
});

test("a song past what one decode may hold streams, sooner on a faster device", async (t) => {
  streamingPreview(t);
  t.mock.method(globalThis, "fetch", async () => ({ ok: true, arrayBuffer: async () => "" }));
  const tracks = ["vocals", "instrumental"].map((stem) => ({ stem, url: stem }));
  for (const [sampleRate, duration, mode] of [
    [48000, 690, "buffer"], [48000, 700, "media"], [96000, 340, "buffer"], [96000, 350, "media"],
  ]) {
    const context = mixer.ensureContext();
    context.sampleRate = sampleRate;
    context.decodeAudioData = async () => ({ duration });
    context.createMediaElementSource = () => new FakeNode();
    assert.ok(await mixer.load(tracks, duration));
    assert.equal(mixer.mode, mode, `${duration} s at ${sampleRate} Hz`);
  }
});

test("a decode refused for its size streams instead and keeps the mix, a short broken one fails", async (t) => {
  const { elements } = streamingPreview(t);
  t.mock.method(globalThis, "fetch", async (url) => ({ ok: true, arrayBuffer: async () => url }));
  const refusal = new DOMException("Unable to decode audio data", "EncodingError");
  const context = mixer.ensureContext();
  context.decodeAudioData = async () => { throw refusal; };
  context.createMediaElementSource = () => new FakeNode();
  const tracks = ["original", "vocals"].map((stem) => ({ stem, url: stem }));
  const loading = mixer.load(tracks, 400);
  mixer.channels.get("original").mute = true;
  assert.equal(await loading, true);
  assert.equal(mixer.mode, "media");
  assert.deepEqual(elements.map((element) => element.src), ["original", "vocals"]);
  assert.equal(mixer.channels.get("original").mute, true);
  await assert.rejects(mixer.load(tracks, 100), refusal);
});

function streamingPreview(t) {
  const elements = [];
  const previous = globalThis.Audio;
  globalThis.Audio = class {
    constructor() { elements.push(this); }
    play() { this.running = true; }
    pause() { this.running = false; }
  };
  t.after(() => {
    if (previous === undefined) delete globalThis.Audio;
    else globalThis.Audio = previous;
  });
  const stems = ["original", "vocals", "drums", "bass", "guitar", "piano", "other"];
  const open = (id, onReady) => mixer.load(stems.map((stem) => ({ stem, url: id + "/" + stem })), 600, onReady);
  return { elements, open };
}

test("a failed media connection releases every URL including its own and idles the silent graph", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { elements, open } = streamingPreview(t);
  const ctx = mixer.context;
  ctx.state = "running";
  ctx.suspend = t.mock.fn();
  const failure = new DOMException("could not connect", "InvalidStateError");
  ctx.createMediaElementSource = (element) => {
    if (element === elements[3]) throw failure;
    return new FakeNode();
  };
  await assert.rejects(open("old"), (error) => error === failure);
  assert.equal(elements.length, 7);
  assert.ok(elements.every((el) => !el.running && el.src === ""));
  assert.ok([...mixer.channels.values()].every((c) => c.element === null));
  mixer.set("vocals", { mute: true });
  assert.equal(gainOf("vocals"), 0);
  t.mock.timers.tick(10000);
  assert.equal(ctx.suspend.mock.callCount(), 1);
  assert.ok(await open("retry"));
  assert.ok(await mixer.play());
  assert.ok(elements.slice(7).every((el) => el.running && el.src.startsWith("retry/")));
  mixer.dispose();
});

test("a replacement during media setup owns every lane even if the old callback throws", async (t) => {
  const { elements, open } = streamingPreview(t);
  mixer.context.createMediaElementSource = () => new FakeNode();
  let next;
  const old = open("old", () => {
    next = open("new");
    throw new Error("old preview failed");
  });
  await assert.rejects(old, /old preview failed/);
  assert.ok(await next);
  assert.equal(elements[0].src, "");
  assert.equal(elements.length, 8);
  assert.ok(await mixer.play());
  assert.ok(elements.slice(1).every((el) => el.running && el.src.startsWith("new/")));
  mixer.dispose();
  assert.ok(elements.every((el) => !el.running && el.src === ""));
});

function streamTracks(player) {
  player.mode = "media";
  return [...player.channels.values()].map((channel) => {
    const element = {
      running: false,
      play() { this.running = true; },
      pause() { this.running = false; },
    };
    channel.element = element;
    return element;
  });
}

test("metadata streams warm one paused seek; only a changed offset needs another read", async () => {
  const elements = streamTracks(mixer);
  const writes = elements.map((element) => {
    element.preload = "metadata";
    const times = [];
    Object.defineProperty(element, "currentTime", {
      get: () => times.at(-1) ?? 0,
      set: (value) => times.push(value),
    });
    return times;
  });
  mixer.seek(0);
  assert.ok(elements.every((element) => element.preload === "metadata"));
  mixer.seek(6);
  assert.ok(elements.every((element) => element.preload === "auto" && !element.running));
  mixer.seek(7);
  mixer.seek(8);
  assert.deepEqual(writes, [[6], [6], [6]]);
  assert.ok(await mixer.play());
  assert.deepEqual(writes, [[6, 8], [6, 8], [6, 8]]);
  mixer.pause();
  assert.ok(await mixer.play());
  assert.deepEqual(writes, [[6, 8], [6, 8], [6, 8]]);
});

test("preparing a streamed loop does not move the playhead or lock in a stale region", async () => {
  const elements = streamTracks(mixer);
  for (const element of elements) element.preload = "metadata";
  mixer.setRegion(5, 9);
  assert.equal(mixer.position(), 0);
  assert.ok(elements.every((element) => element.currentTime === 5 && !element.running));
  mixer.setRegion(15, 20);
  assert.equal(mixer.position(), 0);
  assert.ok(await mixer.play());
  assert.ok(elements.every((element) => element.currentTime === 15 && element.running));
});

test("a failed stream start pauses all lanes before a gesture retries, even with a late sibling", async () => {
  const elements = streamTracks(mixer);
  const late = Promise.withResolvers();
  const failure = new Error("could not play");
  elements[1].play = () => Promise.reject(failure);
  elements[2].play = () => late.promise;
  mixer.seek(4);
  await assert.rejects(mixer.play(), (error) => error === failure);
  assert.equal(mixer.playing, false);
  assert.ok(elements.every((el) => !el.running));
  assert.equal(mixer.position(), 4);
  for (const el of elements) el.play = function () { this.running = true; };
  assert.equal(await mixer.toggle(), true);
  late.reject(new Error("late rejection"));
  await settle();
  assert.ok(elements.every((el) => el.running && el.currentTime === 4));
});

test("pausing a pending stream start keeps its rejection out of a new attempt", async () => {
  const elements = streamTracks(mixer);
  const delayed = Promise.withResolvers();
  const errors = [];
  mixer.onPlayError = (error) => errors.push(error);
  const play = elements[0].play;
  elements[0].play = () => delayed.promise;
  const first = mixer.toggle();
  await settle();
  mixer.pause();
  assert.ok(elements.every((el) => !el.running));
  elements[0].play = play;
  mixer.seek(8);
  assert.equal(await mixer.toggle(), true);
  delayed.reject(new Error("old attempt"));
  assert.equal(await first, false);
  assert.ok(elements.every((el) => el.running && el.currentTime === 8));
  assert.deepEqual(errors, []);
});

test("a pending stream restart picks up later seeks and reports the next failure once", async () => {
  const elements = streamTracks(mixer);
  const delayed = Promise.withResolvers();
  const errors = [];
  mixer.onPlayError = (error) => errors.push(error);
  await mixer.play();
  elements[0].play = () => delayed.promise;
  mixer.seek(5);
  await settle();
  mixer.seek(12);
  delayed.resolve();
  await settle();
  assert.ok(elements.every((el) => el.currentTime === 12));
  const failure = new Error("playback stopped");
  elements[0].play = () => { throw failure; };
  mixer.seek(15);
  await settle();
  assert.deepEqual(errors, [failure]);
  assert.ok(elements.every((el) => !el.running));
  assert.equal(mixer.position(), 15);
});

test("an old start cannot report success or disturb the same tracks after reopening", async () => {
  const elements = streamTracks(mixer);
  const delayed = Promise.withResolvers();
  elements[0].play = () => delayed.promise;
  const first = mixer.toggle();
  await settle();
  const stems = [...mixer.channels.keys()].map((stem) => ({ stem, url: stem }));
  assert.equal(await mixer.load(stems, 30), true);
  assert.ok(elements.every((el) => !el.running && el.src === ""));
  mixer.seek(9);
  assert.equal(await mixer.toggle(), true);
  delayed.resolve();
  assert.equal(await first, false);
  assert.equal(mixer.playing, true);
  assert.deepEqual(started.map((source) => source.started.offset), [9, 9, 9]);
});

test("a failed buffered load invalidates a play still waiting for the audio context", async (t) => {
  const resume = Promise.withResolvers();
  t.mock.method(mixer.context, "resume", () => resume.promise);
  const load = mixer.load([{ stem: "vocals", url: "missing" }], 30);
  const play = mixer.toggle();
  await assert.rejects(load, /vocals track answered 404/);
  resume.resolve();
  assert.equal(await play, false);
  assert.equal(mixer.playing, false);
  assert.equal(started.length, 0);
});

test("playing during the grace period cancels suspension, even after pause", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const ctx = mixer.context;
  ctx.state = "running";
  ctx.suspend = t.mock.fn();
  assert.ok(await mixer.load([{ stem: "next", url: "next" }], 30));
  t.mock.timers.tick(9999);
  assert.ok(await mixer.play());
  t.mock.timers.tick(5000);
  mixer.pause();
  t.mock.timers.tick(15000);
  assert.equal(ctx.suspend.mock.callCount(), 0);
});

test("manual pause idles only after a quiet minute and resumes the same loop and balance", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const ctx = mixer.context;
  ctx.state = "running";
  ctx.suspend = t.mock.fn(async () => { ctx.state = "suspended"; });
  ctx.resume = async () => { ctx.state = "running"; };
  for (const { gain } of mixer.channels.values()) {
    gain.gain.cancelScheduledValues = () => {};
    gain.gain.setValueAtTime = (value) => { gain.gain.value = value; };
  }
  assert.ok(await mixer.play());
  ctx.currentTime += 2;
  mixer.pause();
  for (const edit of [
    () => mixer.seek(9),
    () => mixer.setRegion(7, 12),
    () => mixer.set("vocals", { mute: true }),
    () => mixer.set("drums", { db: -6 }),
  ]) {
    t.mock.timers.tick(59999);
    edit();
    assert.equal(ctx.suspend.mock.callCount(), 0);
  }
  t.mock.timers.tick(59999);
  assert.equal(ctx.state, "running");
  t.mock.timers.tick(1);
  await settle();
  assert.equal(ctx.state, "suspended");
  assert.equal(mixer.position(), 9);
  mixer.set("original", { mute: true });
  assert.ok(await mixer.play());
  assert.equal(ctx.state, "running");
  assert.deepEqual(started.slice(-3).map((s) => s.started.offset), [9, 9, 9]);
  assert.ok(started.slice(-3).every((s) => s.loop && s.loopStart === 7 && s.loopEnd === 12));
  assert.deepEqual(["original", "vocals", "drums"].map(gainOf), [0, 0, 10 ** (-6 / 20)]);
  t.mock.timers.tick(120000);
  assert.equal(ctx.suspend.mock.callCount(), 1);
});

test("resuming or switching songs cancels the long pause timer", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const ctx = mixer.context;
  ctx.state = "running";
  ctx.suspend = t.mock.fn();
  assert.ok(await mixer.play());
  mixer.pause();
  t.mock.timers.tick(59999);
  assert.ok(await mixer.play());
  t.mock.timers.tick(60001);
  assert.equal(ctx.suspend.mock.callCount(), 0);
  mixer.pause();
  t.mock.timers.tick(59000);
  assert.ok(await mixer.load([{ stem: "vocals", url: "next" }], 30));
  t.mock.timers.tick(9999);
  assert.equal(ctx.suspend.mock.callCount(), 0);
  t.mock.timers.tick(1);
  assert.equal(ctx.suspend.mock.callCount(), 1);
});

test("a natural end idles the device, but an immediate replay and live loop stay warm", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const ctx = mixer.context;
  ctx.state = "running";
  ctx.suspend = t.mock.fn(async () => { ctx.state = "suspended"; });
  await mixer.play();
  ctx.currentTime += 31;
  mixer.tick();
  assert.equal(mixer.position(), 0);
  t.mock.timers.tick(9999);
  mixer.setRegion(3, 5);
  assert.ok(await mixer.play());
  ctx.currentTime += 35;
  mixer.tick();
  t.mock.timers.tick(20000);
  assert.equal(ctx.suspend.mock.callCount(), 0);
  mixer.setLooping(false);
  await settle();
  ctx.currentTime += 31;
  mixer.tick();
  assert.equal(mixer.playing, false);
  t.mock.timers.tick(9999);
  assert.equal(ctx.state, "running");
  t.mock.timers.tick(1);
  await settle();
  assert.equal(ctx.state, "suspended");
  assert.equal(ctx.suspend.mock.callCount(), 1);
});

test("a failed decode idles only its own silent graph", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const ctx = mixer.context;
  ctx.state = "running";
  ctx.suspend = t.mock.fn();
  const fail = () => mixer.load([{ stem: "vocals", url: "missing" }], 30);
  await assert.rejects(fail(), /404/);
  t.mock.timers.tick(10000);
  assert.equal(ctx.suspend.mock.callCount(), 1);
  await assert.rejects(fail(), /404/);
  t.mock.timers.tick(9999);
  await mixer.load([{ stem: "vocals", url: "next" }], 30);
  assert.ok(await mixer.play());
  t.mock.timers.tick(15000);
  assert.equal(ctx.suspend.mock.callCount(), 1);
});

test("a failed stream start can retry before or during device suspension", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const ctx = mixer.context;
  ctx.state = "running";
  const pending = Promise.withResolvers();
  ctx.suspend = t.mock.fn(() => pending.promise);
  const elements = streamTracks(mixer);
  const play = elements[0].play;
  const fail = () => { throw new Error("offline"); };
  elements[0].play = fail;
  await assert.rejects(mixer.play(), /offline/);
  t.mock.timers.tick(9999);
  elements[0].play = play;
  assert.ok(await mixer.play());
  t.mock.timers.tick(20000);
  assert.equal(ctx.suspend.mock.callCount(), 0);
  mixer.pause();
  elements[0].play = fail;
  await assert.rejects(mixer.play(), /offline/);
  t.mock.timers.tick(10000);
  elements[0].play = play;
  const retry = mixer.play();
  await settle();
  assert.equal(ctx.suspend.mock.callCount(), 1);
  assert.ok(elements.every((el) => !el.running));
  pending.resolve();
  assert.ok(await retry);
  assert.ok(elements.every((el) => el.running));
});

test("first play sets the current mix before starting a suspended preview", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const ctx = mixer.context;
  ctx.state = "running";
  ctx.suspend = async () => { ctx.state = "suspended"; };
  const resume = Promise.withResolvers();
  ctx.resume = async () => { await resume.promise; ctx.state = "running"; };
  const names = ["original", "vocals", "drums"];
  assert.ok(await mixer.load(names.map((stem) => ({ stem, url: stem })), 30));
  t.mock.timers.tick(9999);
  assert.equal(ctx.state, "running");
  t.mock.timers.tick(1);
  await settle();
  assert.equal(ctx.state, "suspended");
  const events = [];
  for (const [stem, { gain }] of mixer.channels) {
    gain.gain.setTargetAtTime = () => {}; // no time passed for a ramp
    gain.gain.cancelScheduledValues = (at) => events.push([stem, "cancel", at]);
    gain.gain.setValueAtTime = (value, at) => events.push([stem, value, at]);
  }
  ctx.createBufferSource = () => { events.push("source"); return new FakeSource(); };
  mixer.set("original", { mute: true });
  const playing = mixer.play();
  mixer.set("drums", { db: -6 });
  resume.resolve();
  assert.ok(await playing);
  assert.deepEqual(events, [
    ["original", "cancel", 0], ["original", 0, ctx.currentTime],
    ["vocals", "cancel", 0], ["vocals", 1, ctx.currentTime],
    ["drums", "cancel", 0], ["drums", 10 ** (-6 / 20), ctx.currentTime],
    "source", "source", "source",
  ]);
  mixer.pause();
  assert.equal(ctx.state, "running");
});

test("cancel while the device is settling never wakes it or starts a stale session", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const idle = Promise.withResolvers();
  const ctx = mixer.context;
  ctx.state = "running";
  ctx.suspend = () => idle.promise;
  ctx.resume = () => assert.fail("stale resume");
  assert.ok(await mixer.load([{ stem: "slow", url: "slow" }], 30));
  t.mock.timers.tick(10000);
  const first = mixer.play();
  await settle();
  ctx.close = async () => {};
  mixer.dispose();
  assert.ok(await mixer.load([{ stem: "next", url: "next" }], 30));
  assert.ok(await mixer.play());
  idle.resolve();
  assert.equal(await first, false);
  assert.equal(started.length, 1);
  assert.equal(mixer.playing, true);
});

test("a host refusing suspension can still load, play and seek", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  mixer.context.state = "running";
  mixer.context.suspend = async () => { throw new Error("not supported"); };
  assert.ok(await mixer.load([{ stem: "next", url: "next" }], 30));
  t.mock.timers.tick(10000);
  mixer.seek(4);
  assert.ok(await mixer.play());
  assert.equal(started.at(-1).started.offset, 4);
});

function stereoBuffer() {
  const samples = [new Float32Array(16), new Float32Array(16)];
  return { samples, numberOfChannels: 2, getChannelData: (i) => samples[i] };
}

test("closing an unplayed preview releases all PCM and a late close cannot disturb a new session", async () => {
  const closed = Promise.withResolvers();
  let calls = 0;
  mixer.context.close = () => { calls++; return closed.promise; };
  const tracks = [...mixer.channels.values()].map((channel) => (channel.buffer = stereoBuffer()));
  mixer.seek(4);
  const bytes = tracks.flatMap((track) => track.samples.map((s) => s.buffer));
  assert.ok(bytes.every((b) => b.byteLength === 64));
  mixer.dispose();
  mixer.dispose();
  assert.ok(bytes.every((b) => !b.byteLength));
  assert.equal(calls, 1);
  assert.equal(mixer.context, null);
  assert.equal(mixer.master, null);
  await mixer.load([{ stem: "next", url: "next" }], 10);
  const replacement = mixer.context;
  closed.reject(new Error("already closed"));
  await settle();
  assert.equal(mixer.context, replacement);
  assert.equal(await mixer.play(), true);
});

test("a host that disallows transfer or rejects close cannot block the next preview", async () => {
  const old = mixer.channels.get("original");
  const valid = stereoBuffer();
  old.buffer = { numberOfChannels: 1, getChannelData() { throw new TypeError("not transferable"); } };
  mixer.channels.get("vocals").buffer = valid;
  mixer.context.close = () => { throw new Error("context gone"); };
  assert.equal(await mixer.load([{ stem: "next", url: "next" }], 30), true);
  assert.equal(old.buffer, null);
  assert.ok(valid.samples.every((s) => !s.byteLength));
  assert.equal(await mixer.play(), true);
});

test("unsupported transfer falls back to collection without reading the sample data", (t) => {
  const original = Object.getOwnPropertyDescriptor(ArrayBuffer.prototype, "transfer");
  t.after(() => Object.defineProperty(ArrayBuffer.prototype, "transfer", original));
  delete ArrayBuffer.prototype.transfer;
  let reads = 0;
  const lane = mixer.channels.get("drums");
  lane.buffer = { numberOfChannels: 1, getChannelData() { reads++; } };
  mixer.dispose();
  assert.equal(reads, 0);
  assert.equal(lane.buffer, null);
});

test("never read back samples acquired for playback, even after pause; cleanup resets on reload", async () => {
  let reads = 0;
  const lane = mixer.channels.get("drums");
  lane.buffer = { numberOfChannels: 2, getChannelData() { reads++; } };
  await mixer.play();
  mixer.pause();
  mixer.dispose();
  assert.equal(reads, 0);
  assert.equal(lane.buffer, null);
  await mixer.load([{ stem: "next", url: "next" }], 10);
  const track = stereoBuffer();
  mixer.channels.get("next").buffer = track;
  mixer.dispose();
  assert.ok(track.samples.every((s) => !s.byteLength));
});

test("pause keeps a played graph ready; disposal closes it without waiting to reopen", async (t) => {
  const closed = Promise.withResolvers();
  const old = mixer.context;
  old.close = t.mock.fn(() => closed.promise);
  assert.ok(await mixer.play());
  mixer.pause();
  assert.equal(old.close.mock.callCount(), 0);
  assert.ok(await mixer.play());
  mixer.dispose();
  mixer.dispose();
  assert.equal(old.close.mock.callCount(), 1);
  assert.equal(mixer.context, null);
  assert.ok(await mixer.load([{ stem: "next", url: "next" }], 30));
  const replacement = mixer.context;
  assert.notEqual(replacement, old);
  assert.ok(await mixer.play());
  closed.resolve();
  await settle();
  assert.equal(mixer.context, replacement);
  assert.equal(mixer.playing, true);
});

test("discard during a pending start never touches the replacement graph", async () => {
  const resume = Promise.withResolvers();
  const old = mixer.context;
  old.resume = () => resume.promise;
  old.close = async () => {};
  const play = mixer.play();
  const track = stereoBuffer();
  mixer.channels.get("drums").buffer = track;
  mixer.dispose();
  await mixer.load([{ stem: "next", url: "next" }], 10);
  assert.notEqual(mixer.context, old);
  assert.equal(await mixer.play(), true);
  resume.resolve();
  assert.equal(await play, false);
  assert.ok(track.samples.every((s) => !s.byteLength));
  assert.equal(started.length, 1);
  assert.equal(mixer.playing, true);
});

test("closing mid-decode discards ready lanes without releasing a replacement's data", async (t) => {
  const delayed = Promise.withResolvers();
  const ready = stereoBuffer();
  const old = mixer.context;
  t.mock.method(globalThis, "fetch", async (url) => ({ ok: true, arrayBuffer: async () => url }));
  old.decodeAudioData = (url) => url === "slow" ? delayed.promise : ready;
  const loading = mixer.load(["ready", "slow"].map((stem) => ({ stem, url: stem })), 10);
  await settle();
  assert.equal(mixer.channels.get("ready").buffer, ready);
  old.close = async () => {};
  mixer.dispose();
  assert.ok(ready.samples.every((s) => !s.byteLength));
  assert.equal(await mixer.load([{ stem: "slow", url: "next" }], 10), true);
  const replacement = mixer.channels.get("slow").buffer;
  delayed.resolve(stereoBuffer());
  assert.equal(await loading, false);
  assert.equal(mixer.channels.get("slow").buffer, replacement);
  assert.equal(await mixer.play(), true);
});

test("failed previews release ready and late PCM without touching an already playing retry", async (t) => {
  const fail = Promise.withResolvers(), delayed = Promise.withResolvers();
  const ready = stereoBuffer(), late = stereoBuffer(), retry = stereoBuffer();
  t.mock.method(globalThis, "fetch", async (url) => {
    if (url === "bad") return fail.promise;
    return { ok: true, arrayBuffer: async () => url };
  });
  const results = { ready, late: delayed.promise, retry };
  mixer.context.decodeAudioData = (url) => results[url];
  const loading = mixer.load(["ready", "late", "bad"].map((stem) => ({ stem, url: stem })), 10);
  await settle();
  assert.equal(mixer.channels.get("ready").buffer, ready);
  fail.resolve({ ok: false, status: 404 });
  await assert.rejects(loading, /bad track answered 404/);
  assert.ok(ready.samples.every((s) => !s.byteLength));
  assert.equal(await mixer.load([{ stem: "late", url: "retry" }], 10), true);
  assert.equal(await mixer.play(), true);
  delayed.resolve(late);
  await settle();
  assert.ok(late.samples.every((s) => !s.byteLength));
  assert.ok(retry.samples.every((s) => s.byteLength === 64));
  assert.equal(mixer.channels.get("late").buffer, retry);
  assert.equal(mixer.playing, true);
});

test("closing before the first decode finishes releases its private samples too", async (t) => {
  const delayed = Promise.withResolvers();
  const late = stereoBuffer();
  t.mock.method(mixer.context, "decodeAudioData", () => delayed.promise);
  const loading = mixer.load([{ stem: "first", url: "first" }], 10);
  await settle();
  mixer.dispose();
  delayed.resolve(late);
  assert.equal(await loading, false);
  assert.ok(late.samples.every((s) => !s.byteLength));
});

