// Appended only to the fixture's temporary copy of app.js, after boot.
// Weak references observe collection without forcing it or keeping audio alive.
{
  const disposed = [];
  const contexts = new Set();
  const dispose = mixer.dispose.bind(mixer);
  let detachedBytes = 0;
  let closed = 0;

  mixer.dispose = () => {
    const buffers = [...mixer.channels.values()].map((channel) => channel.buffer).filter(Boolean);
    dispose();
    if (!buffers.length) return;
    for (const buffer of buffers) disposed.push(new WeakRef(buffer));
    const context = mixer.context;
    if (![...contexts].some((ref) => ref.deref() === context)) contexts.add(new WeakRef(context));
    if (!testCleanup) return;

    // Fixed experimental arm: only after disposal and only on this offline fixture.
    for (const buffer of buffers) {
      for (let i = 0; i < buffer.numberOfChannels; i++) {
        const samples = buffer.getChannelData(i).buffer;
        const size = samples.byteLength;
        samples.transfer(0);
        detachedBytes += size;
      }
    }
    mixer.master = null;
    mixer.context = null;
    context.close().then(() => closed++);
  };

  window.previewStats = () => ({
    disposed: disposed.length,
    live: disposed.filter((ref) => ref.deref()).length,
    contexts: [...contexts].map((ref) => ref.deref()?.state ?? "collected"),
    detachedBytes,
    closed,
  });
}
