// waveforms come precomputed from the server as per-bucket peak and rms values

const shape = (value) => Math.min(1, value ** 0.62);

export function drawWave(canvas, peaks, color, strength = 1) {
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const pen = canvas.getContext("2d");
  pen.setTransform(ratio, 0, 0, ratio, 0, 0);
  pen.clearRect(0, 0, width, height);
  if (!peaks?.peak?.length) return;

  const middle = height / 2;
  const reach = middle - 3;
  const buckets = peaks.peak.length;
  const columns = Math.max(1, Math.floor(width));
  const dim = getComputedStyle(canvas).getPropertyValue("--wave-dim") || 0.42;

  pen.fillStyle = color;
  for (const [values, alpha] of [[peaks.peak, Number(dim)], [peaks.rms, 1]]) {
    pen.globalAlpha = alpha * strength;
    pen.beginPath();
    for (let column = 0; column < columns; column++) {
      const from = Math.floor((column * buckets) / columns);
      const to = Math.max(from + 1, Math.floor(((column + 1) * buckets) / columns));
      let top = 0;
      for (let i = from; i < to && i < buckets; i++) top = Math.max(top, values[i]);
      const extent = Math.max(0.5, shape(top) * reach);
      pen.rect(column, middle - extent, 1, extent * 2);
    }
    pen.fill();
  }
  pen.globalAlpha = 1;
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

// Every lane observes resizes. Percentage positions stay valid until the duration or tick spacing changes.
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
