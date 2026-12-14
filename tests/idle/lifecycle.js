// Appended to the fixture's temporary copy of app.js, after boot. Observe
// the production cleanup without forcing collection or keeping samples alive.
{
  const disposed = [];
  const contexts = [];
  const dispose = mixer.dispose.bind(mixer);
  let detachedBytes = 0;

  mixer.dispose = () => {
    const samples = [];
    for (const { buffer } of mixer.channels.values()) {
      if (!buffer) continue;
      disposed.push(new WeakRef(buffer));
      for (let i = 0; i < buffer.numberOfChannels; i++) {
        const data = buffer.getChannelData(i).buffer;
        samples.push({ data, size: data.byteLength });
      }
    }
    if (samples.length) contexts.push(new WeakRef(mixer.context));
    dispose();
    for (const { data, size } of samples) {
      if (data.byteLength) throw new Error("Unplayed test samples were not released");
      detachedBytes += size;
    }
  };

  window.previewStats = () => ({
    disposed: disposed.length,
    live: disposed.filter((ref) => ref.deref()).length,
    contexts: contexts.map((ref) => ref.deref()?.state ?? "collected"),
    detachedBytes,
  });
}
