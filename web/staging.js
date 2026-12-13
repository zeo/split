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
