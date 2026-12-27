// decoded buffers keep every stem on one sample clock; past this much audio we
// stream through media elements instead and nudge them back into line
const BUFFER_LIMIT_STEM_MINUTES = 60;
// ceri refuses to decode a stereo file past this many frames, at the device's rate or the
// file's own, whichever is higher; stems keep the rate of their song, which the page can't see
const BUFFER_LIMIT_FRAMES = 32 * 1024 * 1024;
const HIGHEST_FILE_RATE = 192000;
const DRIFT_TOLERANCE = 0.035;
// ceri resamples every track it decodes to the rate its speakers opened at; opened at the song's
// own rate, windows converts the one finished mix instead. rarer rates keep the device's
const SPEAKER_RATES = [44100, 48000];

const toGain = (db) => (db <= -60 ? 0 : 10 ** (db / 20));
const MIN_LOOP = 0.25;
const UNUSED_PREVIEW_MS = 10_000;
const PAUSED_PREVIEW_MS = 60_000;

// where playback is after `elapsed` seconds of a source that loops between start and end
export function wrap(elapsed, loop) {
  if (!loop || elapsed < loop.end) return elapsed;
  return loop.start + ((elapsed - loop.start) % (loop.end - loop.start));
}

// Browsers can keep a discarded AudioBuffer alive for minutes. Detach only
// private, unplayed samples: reading channels after a source has acquired
// them can make the browser copy the whole track just to discard it.
function discardSamples(buffer) {
  if (typeof ArrayBuffer.prototype.transfer !== "function") return;
  try {
    for (let i = 0; i < buffer.numberOfChannels; i++) {
      buffer.getChannelData(i).buffer.transfer(0);
    }
  } catch {
    // Non-transferable backing stores fall back to normal collection.
  }
}

async function suspendContext(context) {
  try {
    await context.suspend();
  } catch {
    // An unsupported or closing host can keep the normal playback path.
  }
}

async function closeContext(context) {
  try {
    await context.close();
  } catch {
    // The browser may already have torn down this context.
  }
}

export class Mixer {
  constructor({ onEnded, onPositionChange, onPlayError } = {}) {
    this.onPlayError = onPlayError;
    this.onPositionChange = onPositionChange;
    this.onEnded = onEnded;
    this.context = null;
    this.idleTimer = null;
    this.pauseGrace = false;
    this.suspending = null;
    this.channels = new Map();
    this.duration = 0;
    this.offset = 0;
    this.startedAt = 0;
    this.playing = false;
    this.starting = null;
    this.mode = "buffer";
    this.samplesUsed = false;
    this.generation = 0;
    this.audioRequests = null;
    this.region = null;
    this.looping = false;
    // the stem a/b compares against; while on, it is the only thing heard
    this.referenceStem = null;
    this.reference = false;
  }

  get loop() {
    return this.looping && this.region ? this.region : null;
  }

  // the playhead is read before the loop changes, since position() wraps by the current loop
  setRegion(start, end) {
    const at = this.position();
    const from = Math.max(0, Math.min(start, end));
    const to = Math.min(this.duration, Math.max(start, end));
    this.region = to - from >= MIN_LOOP ? { start: from, end: to } : null;
    this.looping = Boolean(this.region);
    this.restart(at);
  }

  setLooping(on) {
    const at = this.position();
    this.looping = Boolean(on && this.region);
    this.restart(at);
  }

  setReference(on) {
    this.reference = Boolean(on && this.referenceStem && this.channels.has(this.referenceStem));
    this.applyGains();
  }

  restart(at = this.position()) {
    if (this.playing) this.seek(at);
    else this.warmStart();
  }

  ensureContext(rate) {
    if (!this.context) {
      const sampleRate = SPEAKER_RATES.includes(rate) ? rate : undefined;
      this.context = new AudioContext({ latencyHint: "interactive", sampleRate });
      this.master = this.context.createGain();
      this.master.connect(this.context.destination);
    }
    return this.context;
  }

  async load(stems, duration, onReady, rate) {
    this.dispose();
    const generation = ++this.generation;
    const context = this.ensureContext(rate);
    this.duration = duration;
    const tooMuch = (duration / 60) * stems.length > BUFFER_LIMIT_STEM_MINUTES;
    const tooLong = duration * context.sampleRate > BUFFER_LIMIT_FRAMES;
    this.mode = tooMuch || tooLong ? "media" : "buffer";
    for (const { stem } of stems) {
      const gain = context.createGain();
      const analyser = context.createAnalyser();
      analyser.fftSize = 1024;
      gain.connect(analyser).connect(this.master);
      this.channels.set(stem, { gain, analyser, db: 0, solo: false, mute: false, buffer: null, source: null, element: null, scratch: new Float32Array(1024) });
    }
    // A generation check skips stale decodes, but cannot stop an arrayBuffer()
    // already reading a large stem. Cancel those reads together with queued fetches.
    const requests = this.mode === "buffer" ? new AbortController() : null;
    this.audioRequests = requests;
    const loading = stems.map(async ({ stem, url }) => {
      // A synchronous media onReady callback can already have opened another song.
      if (generation !== this.generation) return;
      const channel = this.channels.get(stem);
      if (this.mode === "media") {
        this.stream(channel, url, stems.length);
      } else {
        const response = await fetch(url, { signal: requests.signal });
        if (!response.ok) throw new Error(`the ${stem} track answered ${response.status}`);
        // The user may have switched songs while this lane was still waiting for headers.
        if (generation !== this.generation) {
          try {
            await response.body?.cancel();
          } catch {
            // The abandoned stream may already have failed.
          }
          return;
        }
        const bytes = await response.arrayBuffer();
        if (generation !== this.generation) return;
        const buffer = await context.decodeAudioData(bytes);
        // Decoding cannot be aborted. This late result never reached a
        // source, even if a replacement session has already started playing.
        if (generation !== this.generation) {
          discardSamples(buffer);
          return;
        }
        channel.buffer = buffer;
      }
      if (generation === this.generation) onReady?.(stem);
    });
    try {
      await Promise.all(loading);
    } catch (error) {
      if (requests?.signal.aborted && error?.name === "AbortError") return false;
      // A partial preview cannot play. Keep the faders usable, but release
      // streams and decoded audio before late siblings can fill them back in.
      if (generation === this.generation) {
        this.generation++;
        requests?.abort();
        this.releaseTracks();
        const refused = this.mode === "buffer" && error?.name === "EncodingError";
        if (refused && duration * HIGHEST_FILE_RATE > BUFFER_LIMIT_FRAMES) {
          this.mode = "media";
          for (const { stem, url } of stems) this.stream(this.channels.get(stem), url, stems.length);
          this.applyGains();
          this.idleAfterSilence();
          return true;
        }
        this.idleAfterSilence();
      }
      throw error;
    } finally {
      if (this.audioRequests === requests) this.audioRequests = null;
    }
    if (generation !== this.generation) return false;
    this.applyGains();
    this.idleAfterSilence();
    return true;
  }

  stream(channel, url, lanes) {
    const element = new Audio();
    // Keep ownership even if connecting the graph fails after setting the URL.
    channel.element = element;
    // Keep only a small head start on crowded sessions until the user
    // picks a position or plays. Short ranges let every lane get a turn.
    element.preload = lanes >= 5 ? "metadata" : "auto";
    element.src = url;
    this.context.createMediaElementSource(element).connect(channel.gain);
  }

  // Keep the device ready for quick plays and retries, but don't render
  // silence indefinitely on an unused, failed or finished preview.
  // Give paused editing sessions a longer grace period.
  idleAfterSilence(delay = UNUSED_PREVIEW_MS) {
    const context = this.context;
    if (context?.state !== "running" || !context.suspend || this.playing || this.starting) return;
    const generation = this.generation;
    clearTimeout(this.idleTimer);
    this.pauseGrace = delay === PAUSED_PREVIEW_MS;
    this.idleTimer = setTimeout(async () => {
      this.idleTimer = null;
      if (generation !== this.generation || this.playing || this.starting) return;
      const pending = suspendContext(context);
      this.suspending = pending;
      await pending;
      if (this.suspending === pending) this.suspending = null;
    }, delay);
  }

  extendPause() {
    if (this.idleTimer !== null && this.pauseGrace) this.idleAfterSilence(PAUSED_PREVIEW_MS);
  }

  position() {
    if (!this.playing) return this.offset;
    if (this.mode === "media") {
      const first = this.channels.values().next().value;
      return first?.element?.currentTime ?? this.offset;
    }
    return Math.min(this.duration, wrap(this.context.currentTime - this.startedAt, this.loop));
  }

  startPosition() {
    const at = this.offset >= this.duration - 0.01 ? 0 : this.offset;
    const loop = this.loop;
    return loop && (at < loop.start || at >= loop.end) ? loop.start : at;
  }

  // Warm the first paused seek or loop, not every intermediate drag position.
  // Leave the displayed offset alone until playback actually starts.
  warmStart() {
    this.extendPause();
    if (this.mode !== "media" || this.starting) return;
    const at = this.startPosition();
    if (!at) return;
    for (const { element } of this.channels.values()) {
      if (element?.preload !== "metadata" || element.error) continue;
      element.currentTime = at;
      element.preload = "auto";
    }
  }

  async play() {
    if (this.playing || this.starting || !this.channels.size) return false;
    clearTimeout(this.idleTimer);
    this.idleTimer = null;
    const context = this.ensureContext();
    const attempt = {};
    this.starting = attempt;
    try {
      if (this.suspending) {
        await this.suspending;
        if (this.starting !== attempt) return false;
      }
      const suspended = context.state === "suspended";
      await context.resume();
      if (this.starting !== attempt) return false;
      // The clock was frozen, so ramps may not have reached their targets.
      // Set the current balance before any source can sound.
      if (suspended) this.applyGains(true);
      const loop = this.loop;
      this.offset = this.startPosition();
      if (this.mode === "media") {
        const offset = this.offset;
        for (const { element } of this.channels.values()) {
          if (element.currentTime !== offset) element.currentTime = offset;
        }
        await Promise.all([...this.channels.values()].map(async (c) => c.element.play()));
        if (this.starting !== attempt) return false;
        // A seek or loop edit can arrive while a slow track is still starting.
        if (this.offset !== offset || this.loop !== loop) {
          this.offset = this.startPosition();
          for (const channel of this.channels.values()) channel.element.currentTime = this.offset;
        }
      } else {
        this.samplesUsed = true;
        const when = context.currentTime + 0.04;
        for (const channel of this.channels.values()) {
          const source = context.createBufferSource();
          source.buffer = channel.buffer;
          if (loop) Object.assign(source, { loop: true, loopStart: loop.start, loopEnd: loop.end });
          source.connect(channel.gain);
          source.start(when, this.offset);
          channel.source = source;
        }
        this.startedAt = when - this.offset;
      }
    } catch (error) {
      // Some lanes may already be audible. Only stop this attempt, never a later retry.
      if (this.starting !== attempt) return false;
      this.halt();
      this.idleAfterSilence();
      if (!this.onPlayError) throw error;
      this.onPlayError(error);
      return false;
    }
    this.starting = null;
    this.playing = true;
    // A media seek can take several frames to finish restarting playback.
    this.onPositionChange?.();
    return true;
  }

  pause() {
    if (!this.playing && !this.starting) return;
    this.offset = this.position();
    this.halt();
    this.idleAfterSilence(PAUSED_PREVIEW_MS);
    this.onPositionChange?.();
  }

  halt() {
    this.starting = null;
    for (const channel of this.channels.values()) {
      if (channel.source) {
        channel.source.onended = null;
        channel.source.stop();
        channel.source.disconnect();
        channel.source = null;
      }
      channel.element?.pause();
    }
    this.playing = false;
  }

  toggle() {
    return this.playing || this.starting ? (this.pause(), false) : this.play();
  }

  seek(seconds) {
    const wasPlaying = this.playing;
    if (wasPlaying) this.halt();
    this.offset = Math.max(0, Math.min(this.duration, seconds));
    this.onPositionChange?.();
    if (wasPlaying) this.play();
    else this.warmStart();
  }

  // called every animation frame by the ui
  tick() {
    if (!this.playing) return;
    const now = this.position();
    const loop = this.loop;
    if (loop && this.mode === "media" && now >= loop.end) {
      this.seek(loop.start);
      return;
    }
    if (!loop && now >= this.duration - 0.005) {
      this.halt();
      this.offset = 0;
      this.idleAfterSilence();
      this.onEnded?.();
      return;
    }
    if (this.mode === "media") {
      for (const channel of this.channels.values()) {
        if (Math.abs(channel.element.currentTime - now) > DRIFT_TOLERANCE) channel.element.currentTime = now;
      }
    }
  }

  set(stem, change) {
    Object.assign(this.channels.get(stem), change);
    this.applyGains();
  }

  audible(stem) {
    return this.reference ? stem === this.referenceStem : this.balanced(stem);
  }

  balanced(stem) {
    const soloing = [...this.channels.values()].some((c) => c.solo);
    return soloing ? this.channels.get(stem).solo : !this.channels.get(stem).mute;
  }

  // each stem's share of the balance set on the faders, whatever the a/b switch says
  levels() {
    return Object.fromEntries(
      [...this.channels]
        .filter(([stem]) => stem !== this.referenceStem)
        .map(([stem, channel]) => [stem, this.balanced(stem) ? toGain(channel.db) : 0]),
    );
  }

  applyGains(immediate = false) {
    this.extendPause();
    if (!this.context) return;
    for (const [stem, channel] of this.channels) {
      const target = this.audible(stem) ? toGain(channel.db) : 0;
      const param = channel.gain.gain;
      if (immediate) {
        param.cancelScheduledValues(0);
        param.setValueAtTime(target, this.context.currentTime);
      } else {
        param.setTargetAtTime(target, this.context.currentTime, 0.012);
      }
    }
  }

  level(stem) {
    const channel = this.channels.get(stem);
    if (!channel || !this.playing) return 0;
    const samples = channel.scratch;
    channel.analyser.getFloatTimeDomainData(samples);
    // each read of a typed array's length is a getter call in ceri, slower than reading a sample
    const { length } = samples;
    let sum = 0;
    for (let i = 0; i < length; i++) {
      const value = samples[i];
      sum += value * value;
    }
    const rms = Math.sqrt(sum / length);
    return Math.max(0, Math.min(1, (20 * Math.log10(rms + 1e-9) + 54) / 54));
  }

  releaseTracks() {
    this.halt();
    for (const channel of this.channels.values()) {
      if (channel.buffer && !this.samplesUsed) discardSamples(channel.buffer);
      channel.buffer = null;
      if (channel.element) {
        channel.element.src = "";
        channel.element = null;
      }
    }
  }

  dispose() {
    this.generation++;
    this.audioRequests?.abort();
    this.audioRequests = null;
    clearTimeout(this.idleTimer);
    this.idleTimer = null;
    this.pauseGrace = false;
    this.suspending = null;
    this.releaseTracks();
    for (const channel of this.channels.values()) {
      channel.gain.disconnect();
      channel.analyser.disconnect();
    }
    this.channels.clear();
    this.samplesUsed = false;
    if (this.context?.close) {
      // A silent graph can still run the audio device after playback.
      // Detach it now so a late close cannot affect the next preview.
      const context = this.context;
      this.context = this.master = null;
      closeContext(context);
    }
    this.offset = 0;
    this.region = null;
    this.looping = false;
    this.reference = false;
  }
}
