// Match catalog.plan: keep every prerequisite up to the last selected output.
export function stepsForStems(steps, stems) {
  let end = steps.length;
  while (end > 1 && stems.length && !steps[end - 1].outputs.some((stem) => stems.includes(stem))) end--;
  return end === steps.length ? steps : steps.slice(0, end);
}

// The local multipart parser spools a whole request before the first
// file can enter the queue. Bound that extra copy, never split a song.
export function* uploadGroups(files) {
  // Preserve the server's rejection of an oversized selection as one unit.
  if (files.length > 1000) {
    yield files;
    return;
  }
  let group = [], bytes = 0;
  for (const item of files) {
    if (group.length && bytes + item.file.size > 16 * 1024 * 1024) {
      yield group;
      group = [];
      bytes = 0;
    }
    group.push(item);
    bytes += item.file.size;
  }
  if (group.length) yield group;
}

// Queue snapshots don't change the input list. Keep the existing buttons
// (including keyboard focus) and only touch the rows that actually change.
export class StagedList {
  constructor(list, title, onRemove, emptyFocus) {
    this.list = list;
    this.title = title;
    this.rows = new Map();
    this.updateTitle();
    list.addEventListener("click", (event) => {
      const button = event.target.closest("button");
      const row = button?.parentElement;
      if (!this.rows.delete(row)) return;
      // Enter on the page submits the batch. Keep it on Remove while files remain.
      const wasFocused = list.ownerDocument.activeElement === button;
      const neighbor = row.nextElementSibling ?? row.previousElementSibling;
      row.remove();
      this.updateTitle();
      onRemove();
      if (wasFocused) (neighbor?.querySelector("button") ?? emptyFocus).focus();
    });
  }

  get size() {
    return this.rows.size;
  }

  items() {
    return [...this.rows.values()];
  }

  updateTitle() {
    this.title.textContent = this.size === 1 ? "1 file ready" : `${this.size} files ready`;
  }

  add(items) {
    const known = new Set();
    for (const item of this.rows.values()) known.add(item.key);
    const doc = this.list.ownerDocument;
    for (const item of items) {
      if (known.has(item.key)) continue;
      const row = doc.createElement("li");
      const name = doc.createElement("span");
      name.textContent = item.name;
      const drop = doc.createElement("button");
      drop.type = "button";
      drop.textContent = "remove";
      row.append(name, drop);
      this.list.append(row);
      this.rows.set(row, item);
    }
    this.updateTitle();
  }

  remove(items) {
    const submitted = new Set(items);
    for (const [row, item] of this.rows) {
      if (!submitted.has(item)) continue;
      this.rows.delete(row);
      row.remove();
    }
    this.updateTitle();
  }

  clear() {
    this.rows.clear();
    this.list.replaceChildren();
    this.updateTitle();
  }
}

// The dock and detail buttons share a single pending retry per row. Keep
// keyboard focus on the active button and guard both activation paths here.
export function queueRetries(state, rows, detail, post, render) {
  let revision = 0;
  const pending = (button) => button?.getAttribute("aria-disabled") === "true";

  function selectJob(id) {
    revision++;
    state.selected = id;
  }

  // Follow the latest submit or retry only until another choice is made.
  // Staging more files counts even when the selection was already empty.
  function beginFollow() {
    const current = ++revision;
    return () => current === revision;
  }

  function showRetry(id) {
    const disabled = pending(rows.get(id)?.retry);
    if (pending(detail) === disabled) return;
    if (disabled) detail.setAttribute("aria-disabled", "true");
    else detail.removeAttribute("aria-disabled");
  }

  async function retryJob(id, button = rows.get(id)?.retry) {
    if (!button || rows.get(id)?.retry !== button || pending(button)) return;
    const stillFollowing = beginFollow();
    button.setAttribute("aria-disabled", "true");
    if (state.selected === id) showRetry(id);
    try {
      const job = await post(id);
      // A newer selection or a replacement row owns the view now.
      if (stillFollowing() && rows.get(id)?.retry === button) {
        selectJob(job.id);
        render();
      }
    } finally {
      button.removeAttribute("aria-disabled");
      showRetry(state.selected);
    }
  }

  return { selectJob, beginFollow, showRetry, retryJob };
}

const PAUSE_TEXT = { pausing: "Pausing…", paused: "Paused", resuming: "Resuming…" };

export function pauseText(job) {
  return PAUSE_TEXT[job.pause_state];
}

export function pauseAction(job) {
  if (job?.status !== "running") return null;
  return job.pause_state === "paused" || job.pause_state === "pausing" ? "resume" : "pause";
}

// The detail view and dock share a request per running job. Let the server
// snapshot drive the actual state; an accepted request may still be pausing.
export function queuePauses(findJob, post) {
  const pending = new Set();
  return async (id) => {
    const action = pauseAction(findJob(id));
    if (!action || pending.has(id)) return;
    pending.add(id);
    try {
      await post(id, action);
    } finally {
      pending.delete(id);
    }
  };
}

// Keep two handlers on the dock instead of one on each button and two on
// every row. Detached or replaced rows cannot route actions to a reused ID.
export function bindJobRows(list, rows, pick, act) {
  const jobId = Symbol("jobId");
  list.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const id = event.target[jobId];
    if (rows.get(id)?.row === event.target) pick(id);
  });
  list.addEventListener("click", (event) => {
    const row = event.target.closest("li");
    const id = row?.[jobId];
    const entry = rows.get(id);
    if (!entry || entry.row !== row) return;
    const button = event.target.closest("button");
    if (!button) return pick(id);
    event.stopPropagation();
    if (button.parentElement === entry.actions) act(id, entry, button);
  });
  return (row, id) => { row[jobId] = id; };
}

// The dock only shows progress for running jobs. Leave queued and completed
// rows with just the status text, including after a run ends.
export function updateJobBar(entry, job) {
  if (job.status !== "running") {
    if (entry.bar) {
      entry.bar.remove();
      entry.bar = null;
      entry.percent = null;
    }
    return;
  }
  const percent = Math.round((job.fraction || 0) * 100);
  if (!entry.bar) {
    const doc = entry.text.ownerDocument;
    entry.bar = doc.createElement("span");
    entry.bar.className = "bar";
    entry.bar.append(doc.createElement("span"));
    entry.text.before(entry.bar);
  }
  if (entry.percent !== percent) {
    entry.bar.firstChild.style.width = `${percent}%`;
    entry.percent = percent;
  }
}

// Progress updates mutate jobs in place. Keep only the fields used by taskLine;
// a catalog refresh can also rename a task or tier.
export function updateTaskLabel(entry, job, tasks, taskLine) {
  const { task, tier, lead_back, mode, format } = job;
  const prev = entry.label;
  if (!prev || prev.tasks !== tasks || prev.task !== task || prev.tier !== tier ||
      prev.lead_back !== lead_back || prev.mode !== mode || prev.format !== format) {
    const text = taskLine(job);
    if (entry.task.textContent !== text) entry.task.textContent = text;
    entry.label = { tasks, task, tier, lead_back, mode, format };
  }
}

// Keep the queue in snapshot order without detaching rows on a progress-only change.
export function syncJobRows(list, jobRows, jobs, create, fill) {
  if (!jobs.length) {
    jobRows.clear();
    list.innerHTML = '<li class="jobs-empty">Separated songs show up here and stay for a week.</li>';
    return;
  }
  // Don't rebuild a row array or move focused buttons just to update their text.
  const children = list.children;
  let reorder = children.length !== jobs.length;
  for (let i = 0; i < jobs.length; i++) {
    const job = jobs[i];
    let entry = jobRows.get(job.id);
    if (!entry) {
      entry = create(job.id);
      jobRows.set(job.id, entry);
    }
    fill(entry, job);
    if (!reorder && children[i] !== entry.row) reorder = true;
  }
  // Every current job is now present. Extra rows must belong to deleted jobs.
  if (jobRows.size > jobs.length) {
    const live = new Set(jobs.map((j) => j.id));
    // With no new rows, remove just the expired entries. Keep focus and
    // layout on the survivors unless the snapshot also changed their order.
    const shrinking = jobRows.size === children.length;
    for (const id of jobRows.keys()) {
      if (live.has(id)) continue;
      if (shrinking) jobRows.get(id).row.remove();
      jobRows.delete(id);
    }
    if (shrinking && jobs.every((job, i) => children[i] === jobRows.get(job.id).row)) return;
  }
  if (reorder) {
    if (jobs.length > children.length && extendJobRows(list, jobRows, jobs)) return;
    list.replaceChildren(...jobs.map((j) => jobRows.get(j.id).row));
  }
}

// Newest jobs normally arrive at the front. Tied timestamps can put them
// at the end. Leave focused controls attached only if all old rows match.
function extendJobRows(list, jobRows, jobs) {
  const children = list.children;
  const count = children.length;
  if (!count) return false;
  const added = jobs.length - count;
  const offset = children[0] === jobRows.get(jobs[0].id).row ? 0 : added;
  for (let i = count - 1; i >= 0; i--) {
    if (children[i] !== jobRows.get(jobs[offset + i].id).row) return false;
  }
  const start = offset ? 0 : count;
  const rows = [];
  for (let i = start; i < start + added; i++) rows.push(jobRows.get(jobs[i].id).row);
  if (offset) list.prepend(...rows);
  else list.append(...rows);
  return true;
}

export function downloading(entry) {
  return entry?.status === "queued" || entry?.status === "running";
}

// A snapshot can't change model metadata. Keep focused controls attached and
// rebuild only the side of a row whose actions or error message changed.
export function syncModelRows(sides, before, after, fill, paint) {
  for (const [id, side] of sides) {
    const prev = before[id], next = after[id];
    if (downloading(prev) && downloading(next)) {
      paint(id, Math.round((next.fraction || 0) * 100));
    } else if (prev?.status !== next?.status || prev?.error !== next?.error) {
      side.replaceChildren();
      fill(id, side);
    }
  }
}

// Keep live state while hidden, but only run the elapsed clock and paint
// progress when visible. Structural snapshots still render as usual.
export function queueProgress(page, state, { tick, paintJob, paintDownload }) {
  let timer = null;
  let running = false;
  function updateProgressTimer(active) {
    running = active;
    if (running && !page.hidden) {
      if (timer === null) timer = page.defaultView.setInterval(tick, 1000);
    } else if (timer !== null) {
      page.defaultView.clearInterval(timer);
      timer = null;
    }
  }

  page.addEventListener("visibilitychange", () => {
    updateProgressTimer(running);
    if (page.hidden) return;
    // Use the latest snapshot. Jobs can finish or disappear while hidden.
    const { jobs, downloads } = state.snapshot;
    for (const job of jobs) {
      if (job.status === "running") paintJob(job);
    }
    for (const [id, download] of Object.entries(downloads)) {
      if (download.status === "running") paintDownload(id, Math.round(download.fraction * 100));
    }
  });

  // Only one job runs at a time. Remember its slot, not the snapshot or
  // record: the next snapshot can replace, move or remove the same ID.
  let runningIndex = 0;
  function onProgress(progress) {
    const visible = !page.hidden;
    const { jobs, downloads } = state.snapshot;
    for (const [id, fields] of Object.entries(progress.jobs)) {
      if (jobs[runningIndex]?.id !== id) runningIndex = jobs.findIndex((j) => j.id === id);
      const job = jobs[runningIndex];
      if (!job) continue;
      Object.assign(job, fields);
      if (visible) paintJob(job);
    }
    for (const [id, { fraction }] of Object.entries(progress.downloads)) {
      const download = downloads[id];
      if (!download) continue;
      const previous = download.fraction;
      download.fraction = fraction;
      if (!visible) continue;
      const percent = Math.round(fraction * 100);
      if (percent !== Math.round(previous * 100)) paintDownload(id, percent);
    }
  }

  return { updateProgressTimer, onProgress };
}
