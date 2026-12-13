// Queue snapshots don't change the input list. Keep the existing buttons
// (including keyboard focus) and only touch the rows that actually change.
export class StagedList {
  constructor(list, title, onRemove) {
    this.list = list;
    this.title = title;
    this.rows = new Map();
    this.updateTitle();
    list.addEventListener("click", (event) => {
      const row = event.target.closest("button")?.parentElement;
      if (!this.rows.delete(row)) return;
      row.remove();
      this.updateTitle();
      onRemove();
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
    for (const id of jobRows.keys()) if (!live.has(id)) jobRows.delete(id);
  }
  if (reorder) list.replaceChildren(...jobs.map((j) => jobRows.get(j.id).row));
}
