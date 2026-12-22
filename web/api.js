const request = (method, url, body) => window.ceri.invoke("api", { method, url, body });

export const api = {
  get: (url) => request("GET", url),
  post: (url, body) => request("POST", url, body ?? {}),
  remove: (url) => request("DELETE", url),
};

// A job completion and a model action can refresh the catalog at the same time.
// Only a successful refresh supersedes the ones started before it.
export function catalogUpdates(apply) {
  let requested = 0, applied = 0, current;
  return async () => {
    const revision = ++requested;
    const catalog = await api.get("/api/catalog");
    if (revision < applied) return;
    applied = revision;
    // Applying an identical catalog would rebuild the controls under the user's focus.
    const text = JSON.stringify(catalog);
    if (text === current) return;
    current = text;
    apply(catalog);
  };
}

// All waveforms in one preview share its lifetime, independently of audio playback.
export async function waveform(url, signal, draw) {
  let peaks;
  try {
    const response = await fetch(url, { signal });
    if (signal.aborted) return;
    if (!response.ok) throw new Error(`${response.status} ${response.statusText}`);
    peaks = await response.json();
  } catch (error) {
    if (!signal.aborted) console.warn("Could not load waveform", error);
    return;
  }
  // Closing a session can race with JSON completion, even when fetch supports abort.
  if (!signal.aborted) draw(peaks);
}

// The app can offer files before the page connects. The last one staged is remembered
// for as long as the window lives, so a reload won't stage the same files again.
export function takeOffer(seq) {
  const previous = Number(sessionStorage.getItem("split.offer") ?? 0);
  sessionStorage.setItem("split.offer", seq);
  return seq !== previous;
}

// a full snapshot arrives whenever jobs, downloads or the device change,
// and lighter progress events with the running numbers in between
export async function subscribe(onSnapshot, onProgress) {
  let version = -1;
  const apply = (snapshot) => {
    if (snapshot.version <= version) return;
    version = snapshot.version;
    onSnapshot(snapshot);
  };
  await window.ceri.listen("state", (event) => apply(event.payload));
  await window.ceri.listen("progress", (event) => {
    if (version >= 0) onProgress(event.payload);
  });
  apply(await api.get("/api/state"));
}

export const pickFolder = (title) => window.ceri.invoke("dialog:open", { title, directory: true });

// A folder picker can outlive its preview. Never export the replacement song
// or put an earlier copy's confirmation on a freshly opened session.
export async function exportSession(state, saved) {
  const { session } = state;
  if (!session) return;
  const folder = await pickFolder("Export stems to");
  if (!folder || state.session !== session) return;
  const { files } = await api.post(`/api/jobs/${session.id}/export`, { folder });
  if (state.session === session) saved(files.length, folder);
}
