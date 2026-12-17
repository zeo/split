const token = document.querySelector('meta[name="split-token"]')?.content ?? "";

async function request(method, url, body, signal) {
  const headers = { "x-split-token": token };
  let payload = body;
  if (body && !(body instanceof FormData)) {
    headers["content-type"] = "application/json";
    payload = JSON.stringify(body);
  }
  const options = { method, headers, body: payload };
  if (signal) options.signal = signal;
  const response = await fetch(url, options);
  if (signal?.aborted) throw signal.reason;
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    throw new Error(detail.detail || `${response.status} ${response.statusText}`);
  }
  return response.json();
}

export const api = {
  get: (url) => request("GET", url),
  post: (url, body) => request("POST", url, body ?? {}),
  remove: (url) => request("DELETE", url),
  async exportFinished(folder) {
    const reply = await request("POST", "/api/export?receipt=true", { folder });
    return reply.count ?? reply.files.length;
  },
  async submit(body) {
    const reply = await request("POST", "/api/jobs?receipt=true", body);
    // A server from before receipts returns the full list.
    return reply.first_id ?? reply.jobs?.[0]?.id;
  },
};

// A job completion and a model action can refresh the catalog at the same time.
// Only a successful refresh supersedes the ones started before it.
export function catalogUpdates(apply) {
  let requested = 0, applied = 0, current;
  return async () => {
    const revision = ++requested;
    // A matching reply refers to the catalog we asked about, which may
    // no longer be the one on screen if two refreshes overlapped.
    const base = current;
    const url = base?.revision ? "/api/catalog?known=" + encodeURIComponent(base.revision) : "/api/catalog";
    const data = await api.get(url);
    if (revision < applied) return;
    const catalog = base?.revision && data.revision === base.revision ? base : data;
    if (catalog !== current) apply(catalog);
    current = catalog;
    applied = revision;
  };
}

// All waveforms in one preview share its lifetime, independently of audio playback.
export async function waveform(url, signal, draw) {
  let peaks;
  try {
    peaks = await request("GET", url, undefined, signal);
  } catch (error) {
    if (!signal.aborted) console.warn("Could not load waveform", error);
    return;
  }
  // Closing a session can race with JSON completion, even when fetch supports abort.
  if (!signal.aborted) draw(peaks);
}

// The desktop can offer files before the page connects. Consume its launch
// marker on the first snapshot so a reload won't stage the same files again.
export function takeOffer(state, seq) {
  let previous = state.openedSeq;
  if (previous === null && window.location.hash === "#launch") {
    const { history, location } = window;
    history.replaceState(history.state, "", location.pathname + location.search);
    previous = 0;
  }
  state.openedSeq = seq;
  return previous !== null && seq !== previous;
}

// one stream carries a full snapshot whenever jobs, downloads or the device change,
// and lighter progress events with the running numbers in between
export function subscribe(onSnapshot, onProgress) {
  const open = () => {
    const source = new EventSource("/api/events?compact=true&compact_offers=true&compact_progress=true&compact_slots=true");
    // Each stream starts fresh. Integers refer to unchanged rows in the
    // preceding snapshot, even after additions, removals or reordering.
    let previous = [];
    let version = null;
    let offer = null;
    const reconnect = () => {
      if (!previous) return;
      previous = null;
      offer = null;
      source.close();
      setTimeout(open, 1500);
    };
    source.onmessage = (event) => {
      if (!previous) return;
      let snapshot;
      try {
        snapshot = JSON.parse(event.data);
      } catch {
        return reconnect();
      }
      let jobs = snapshot?.jobs;
      if (Array.isArray(jobs)) {
        for (let i = 0; i < jobs.length; i++) {
          if (typeof jobs[i] === "number") jobs[i] = previous[jobs[i]];
          if (!jobs[i]?.id) return reconnect();
        }
      } else {
        // A patch only refers to this stream's last snapshot. Never mutate
        // that array or let an invalid row reach the mounted queue.
        const changes = jobs?.changes;
        if (!Number.isSafeInteger(version) || jobs?.base !== version || !Array.isArray(changes)) return reconnect();
        if (!Number.isSafeInteger(snapshot.version) || snapshot.version < version) return reconnect();
        jobs = previous.slice();
        let last = -1;
        for (const change of changes) {
          if (!Array.isArray(change) || change.length !== 2) return reconnect();
          const [i, row] = change;
          if (!Number.isSafeInteger(i) || i <= last || !row?.id || previous[i]?.id !== row.id) return reconnect();
          jobs[i] = row;
          last = i;
        }
        snapshot.jobs = jobs;
      }
      version = snapshot.version;
      // A sequence number refers to the last complete desktop offer on
      // this connection. Never reuse paths from a different launch or stream.
      const opened = snapshot.opened;
      if (typeof opened === "number") {
        if (opened !== offer?.seq) return reconnect();
        snapshot.opened = offer;
      } else {
        if (!Number.isSafeInteger(opened?.seq) || opened.seq < (offer?.seq ?? 0)) return reconnect();
        if (!Array.isArray(opened.paths) || !opened.paths.every((path) => typeof path === "string")) return reconnect();
        if (opened.error !== null && typeof opened.error !== "string") return reconnect();
        offer = opened;
      }
      previous = jobs;
      onSnapshot(snapshot);
    };
    source.addEventListener("progress", (event) => {
      if (!previous) return;
      let tick;
      try {
        tick = JSON.parse(event.data);
      } catch {
        return reconnect();
      }
      // A missed label change would make subsequent numbers misleading.
      if (!tick?.jobs || !tick.downloads) return reconnect();
      onProgress(tick);
    });
    source.onerror = reconnect;
  };
  open();
}

// pywebview injects window.pywebview after load; browser mode never has it
export function native() {
  return window.pywebview?.api ?? null;
}

// A folder picker can outlive its preview. Never export the replacement song
// or put an earlier copy's confirmation on a freshly opened session.
export async function exportSession(state, saved) {
  const bridge = native();
  const { session } = state;
  if (!bridge || !session) return;
  const folder = await bridge.pick_folder();
  if (!folder || state.session !== session) return;
  const { files } = await api.post(`/api/jobs/${session.id}/export`, { folder });
  if (state.session === session) saved(files.length, folder);
}

export function whenNative(callback) {
  if (native()) callback(native());
  else window.addEventListener("pywebviewready", () => callback(native()), { once: true });
}

// nothing playing and no input for `delay` ms lets the desktop host lower webview2's
// memory target; the next input, or coming back from the taskbar, ends the rest
export function restWhenIdle(page, bridge, busy, delay = 30_000) {
  const view = page.defaultView;
  let timer = null;
  let resting = false;
  const count = () => {
    view.clearTimeout(timer);
    timer = view.setTimeout(() => {
      if (busy()) return count();
      resting = true;
      bridge.rest(true);
    }, delay);
  };
  const wake = () => {
    if (page.hidden) return;
    if (resting) {
      resting = false;
      bridge.rest(false);
    }
    count();
  };
  for (const type of ["pointerdown", "keydown", "wheel", "visibilitychange"]) {
    page.addEventListener(type, wake, { capture: true, passive: true });
  }
  count();
}
