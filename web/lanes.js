// waveforms come precomputed from the server as per-bucket peak and rms values

const shape = (value) => Math.min(1, value ** 0.62);

export function drawWave(canvas, peaks, color) {
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const ratio = window.devicePixelRatio || 1;
  const pixelWidth = Math.round(width * ratio);
  const pixelHeight = Math.round(height * ratio);
  // Assigning either dimension resets the whole context, even to the same
  // value. Keep one reset on a repaint and only resize both when needed.
  const resizeHeight = canvas.height !== pixelHeight;
  if (!resizeHeight || canvas.width !== pixelWidth) canvas.width = pixelWidth;
  if (resizeHeight) canvas.height = pixelHeight;
  const pen = canvas.getContext("2d");
  pen.setTransform(ratio, 0, 0, ratio, 0, 0);
  pen.clearRect(0, 0, width, height);
  const dim = Number(getComputedStyle(canvas).getPropertyValue("--wave-dim") || 0.42);
  const middle = height / 2;
  const reach = middle - 3;
  const buckets = peaks.peak.length;
  const columns = Math.max(1, Math.floor(width));
  pen.fillStyle = color;
  for (const key of ["peak", "rms"]) {
    const values = peaks[key];
    pen.globalAlpha = key === "peak" ? dim : 1;
    const extents = [];
    let from = 0;
    for (let column = 0; column < columns; column++) {
      const next = Math.floor(((column + 1) * buckets) / columns);
      const to = Math.max(from + 1, next);
      let top = 0;
      for (let i = from; i < to && i < buckets; i++) top = Math.max(top, values[i]);
      // Wide canvases repeat buckets; the next start is the boundary, not the padded end.
      from = next;
      extents.push(Math.max(0.5, shape(top) * reach));
    }
    // one stepped outline fills many times faster than a rectangle per column
    pen.beginPath();
    pen.moveTo(0, middle);
    for (let column = 0; column < columns; column++) {
      pen.lineTo(column, middle - extents[column]);
      pen.lineTo(column + 1, middle - extents[column]);
    }
    for (let column = columns - 1; column >= 0; column--) {
      pen.lineTo(column + 1, middle + extents[column]);
      pen.lineTo(column, middle + extents[column]);
    }
    pen.fill();
  }
}

// A lane starts blank and receives one waveform. ResizeObserver can
// run first, or a file can be missing. Don't allocate empty bitmaps.
export function drawLaneWave(lane, colorOf) {
  if (lane.peaks?.peak?.length) drawWave(lane.canvas, lane.peaks, colorOf(lane.stem));
}

// Only the pointer that started a timeline gesture can move or finish it.
// A lost capture, cancellation or session switch must not commit a draft loop.
const DRAG_END = ["pointerup", "pointercancel", "lostpointercapture"];

export class TimelineDrag {
  current = null;

  get active() {
    return this.current !== null;
  }

  owns(node, pointerId) {
    return this.active && this.current.node === node && this.current.pointerId === pointerId;
  }

  start(node, pointerId, finish) {
    if (this.active) return false;
    node.setPointerCapture(pointerId);
    const stop = (event) => {
      if (event && event.pointerId !== pointerId) return;
      // A child canvas can lose an implicit touch capture to its parent.
      if (event?.type === "lostpointercapture" && event.target !== node) return;
      this.current = null;
      for (const type of DRAG_END) node.removeEventListener(type, stop);
      if (!event && node.hasPointerCapture(pointerId)) node.releasePointerCapture(pointerId);
      finish?.(event?.type === "pointerup" ? event : null);
    };
    this.current = { node, pointerId, stop };
    for (const type of DRAG_END) node.addEventListener(type, stop);
    return true;
  }

  cancel() {
    this.current?.stop();
  }
}

// Resize and paused seeks need one paint. Only a running transport needs the next one.
export function playbackFrames(mixer, draw) {
  let pending = false;
  function request() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(frame);
  }
  function frame() {
    pending = false;
    mixer.tick();
    draw();
    if (mixer.playing) request();
  }
  return request;
}

export const snapToPixel = (x, ratio = 1) => Math.round(x * ratio) / ratio;

export function formatTime(seconds, precise = false) {
  const safe = Math.max(0, seconds || 0);
  const minutes = Math.floor(safe / 60);
  const rest = safe - minutes * 60;
  const whole = Math.floor(rest).toString().padStart(2, "0");
  return precise ? `${minutes}:${whole}.${Math.floor((rest % 1) * 10)}` : `${minutes}:${whole}`;
}

// ruler marks: the smallest step that keeps labels about 70px apart, with four minor marks between
const RULER_STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600];

function rulerStep(duration, width) {
  if (!duration || !width) return 0;
  return RULER_STEPS.find((s) => (s / duration) * width >= 70) ?? 900;
}

export function rulerTicks(duration, width) {
  return ticksAtStep(duration, rulerStep(duration, width));
}

function ticksAtStep(duration, step) {
  if (!step) return [];
  const ticks = [];
  for (let i = 0; i * (step / 5) <= duration + 1e-9; i++) ticks.push({ time: i * (step / 5), major: i % 5 === 0 });
  return ticks;
}

// All lanes share the ruler and loop overlay. Resize them once per delivery, after drawing changed lanes.
export function observeLanes(lanes, renderRuler, stack) {
  const targets = new Map(lanes.map((lane) => [lane.canvas, { lane }]));
  const observer = new ResizeObserver((entries) => {
    let changed = false;
    const ratio = window.devicePixelRatio || 1;
    for (const { target } of entries) {
      if (target === stack) {
        changed = true;
        continue;
      }
      const previous = targets.get(target);
      if (!previous) continue;
      const { lane } = previous;
      const width = target.clientWidth, height = target.clientHeight;
      try {
        // ResizeObserver reports fractional CSS geometry, but drawWave uses the
        // integer client sizes. Theme and peaks draws are independent.
        if (width !== previous.width || height !== previous.height || ratio !== previous.ratio) {
          lane.draw();
          previous.width = width;
          previous.height = height;
          previous.ratio = ratio;
        }
        changed = true;
      } catch (error) {
        // A broken canvas must not hide errors or skip the other lanes.
        queueMicrotask(() => { throw error; });
      }
    }
    if (changed && targets.size) renderRuler();
  });
  for (const canvas of targets.keys()) observer.observe(canvas);
  // A lane at its maximum height won't follow every stack resize.
  if (stack) observer.observe(stack);
  return () => {
    observer.disconnect();
    targets.clear();
  };
}

// Removing a lane alone can leave its high-DPI bitmap alive until GC.
// Drop the backing store as soon as the session closes.
export function removeLanes(lanes) {
  for (const { canvas, node } of lanes) {
    canvas.width = 0;
    node.remove();
  }
}

// Percentage positions stay valid until the duration or tick spacing changes.
export function rulerRenderer(ticks) {
  let lastDuration, lastStep;
  return (duration) => {
    const step = rulerStep(duration, ticks.clientWidth);
    if (duration === lastDuration && step === lastStep) return;
    ticks.querySelectorAll(".tick").forEach((n) => n.remove());
    for (const { time, major } of ticksAtStep(duration, step)) {
      const tick = ticks.ownerDocument.createElement("span");
      tick.className = major ? "tick" : "tick minor";
      tick.style.left = `${(time / duration) * 100}%`;
      if (major) tick.textContent = formatTime(time);
      ticks.append(tick);
    }
    lastDuration = duration;
    lastStep = step;
  };
}
