use crate::catalog::{self, WeightFile};
use crate::files;
use ring::digest::{Context, SHA256};
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{RecvTimeoutError, channel, sync_channel};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant, UNIX_EPOCH};

const CHUNK: usize = 1 << 20;
const ALWAYS_HASHED: u64 = 8 << 10;
const SPARE: u64 = 64 << 20;
const STALLED: Duration = Duration::from_secs(60);
const POLL: Duration = Duration::from_millis(200);
const WAITS: [u64; 3] = if cfg!(test) { [0; 3] } else { [2, 4, 8] };

#[derive(Debug, PartialEq)]
pub enum Failure {
    Cancelled,
    // a dropped connection or a busy server, worth another try
    Network(String),
    Disk(String),
    Damaged(String),
}

impl Failure {
    pub fn kind(&self) -> &'static str {
        match self {
            Failure::Cancelled => "cancelled",
            Failure::Network(_) => "network",
            Failure::Disk(_) => "disk",
            Failure::Damaged(_) => "model",
        }
    }

    pub fn message(&self) -> String {
        match self {
            Failure::Cancelled => "Cancelled".into(),
            Failure::Network(_) => {
                "Could not download the model. Check your connection and try again.".into()
            }
            Failure::Disk(text) => {
                format!("{text}. Free some space or remove old jobs, then try again.")
            }
            Failure::Damaged(text) => text.clone(),
        }
    }
}

impl From<io::Error> for Failure {
    fn from(error: io::Error) -> Self {
        Failure::Disk(error.to_string())
    }
}

type Ledger = HashMap<String, (u64, u64, String)>;

// the weights on disk, with a ledger of the files whose hash was already checked at their current
// size and modification time
pub struct Store {
    dir: PathBuf,
    ledger: Mutex<Ledger>,
    // the files being downloaded, which removing a model must leave alone
    fetching: Mutex<Vec<&'static str>>,
}

fn stamp(file: &Path) -> Option<(u64, u64)> {
    let meta = fs::metadata(file).ok().filter(|meta| meta.is_file())?;
    let modified = meta.modified().ok()?.duration_since(UNIX_EPOCH).ok()?;
    Some((meta.len(), modified.as_nanos() as u64))
}

fn feed(context: &mut Context, mut source: impl Read) -> io::Result<()> {
    let mut buffer = vec![0; CHUNK];
    loop {
        match source.read(&mut buffer)? {
            0 => return Ok(()),
            read => context.update(&buffer[..read]),
        }
    }
}

fn hex(context: Context) -> String {
    context
        .finish()
        .as_ref()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn sha256(path: &Path) -> io::Result<String> {
    let mut context = Context::new(&SHA256);
    feed(&mut context, File::open(path)?)?;
    Ok(hex(context))
}

fn part(target: &Path) -> PathBuf {
    target.with_added_extension("part")
}

fn length(path: &Path) -> u64 {
    fs::metadata(path).map_or(0, |meta| meta.len())
}

impl Store {
    pub fn open(dir: PathBuf) -> io::Result<Self> {
        fs::create_dir_all(&dir)?;
        // empty files 0.4 used to keep two processes from fetching the same weights
        for entry in fs::read_dir(&dir)?.flatten() {
            if entry
                .path()
                .extension()
                .is_some_and(|extension| extension == "lock")
            {
                let _ = fs::remove_file(entry.path());
            }
        }
        let ledger = fs::read(dir.join("verified.json"))
            .ok()
            .and_then(|text| serde_json::from_slice(&text).ok())
            .unwrap_or_default();
        Ok(Self {
            dir,
            ledger: Mutex::new(ledger),
            fetching: Mutex::default(),
        })
    }

    fn fetching(&self) -> MutexGuard<'_, Vec<&'static str>> {
        self.fetching
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn ledger(&self) -> MutexGuard<'_, Ledger> {
        self.ledger
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn record(&self, change: impl FnOnce(&mut Ledger)) {
        let mut ledger = self.ledger();
        change(&mut ledger);
        // a ledger that cannot be saved only costs another hash later
        if let Ok(text) = serde_json::to_vec(&*ledger) {
            let _ = files::replace(&self.dir.join("verified.json"), &text);
        }
    }

    fn known(&self, file: &WeightFile, (size, modified): (u64, u64)) -> bool {
        self.ledger()
            .get(&file.name)
            .is_some_and(|(s, m, hash)| (*s, *m) == (size, modified) && *hash == file.sha256)
    }

    fn trusted(&self, file: &WeightFile) -> bool {
        let path = self.dir.join(&file.name);
        let Some(stamp) = stamp(&path).filter(|(size, _)| *size == file.size) else {
            return false;
        };
        if file.size > ALWAYS_HASHED && self.known(file, stamp) {
            return true;
        }
        if sha256(&path).ok().as_deref() != Some(&file.sha256) {
            return false;
        }
        self.record(|ledger| {
            ledger.insert(file.name.clone(), (stamp.0, stamp.1, file.sha256.clone()));
        });
        true
    }

    pub fn fetch(&self, model: &str, progress: &mut dyn FnMut(u64, u64) -> bool) -> Result<(), Failure> {
        let files = catalog::files(model).unwrap_or_default();
        *self.fetching() = files.iter().map(|file| file.name.as_str()).collect();
        let fetched = self.fetch_files(model, files, progress);
        self.fetching().clear();
        fetched
    }

    fn fetch_files(
        &self,
        model: &str,
        files: &[WeightFile],
        progress: &mut dyn FnMut(u64, u64) -> bool,
    ) -> Result<(), Failure> {
        let todo: Vec<_> = files.iter().filter(|file| !self.trusted(file)).collect();
        let total: u64 = todo.iter().map(|file| file.size).sum();
        let held: u64 = todo
            .iter()
            .map(|file| length(&part(&self.dir.join(&file.name))).min(file.size))
            .sum();
        if !todo.is_empty() {
            let purpose = format!("Downloading {}", catalog::label(model));
            files::require_space(&self.dir, total - held + SPARE, &purpose).map_err(Failure::Disk)?;
        }
        let mut done = 0;
        for file in todo {
            let target = self.dir.join(&file.name);
            download(file, &target, &mut |written| progress(done + written, total))?;
            if let Some((size, modified)) = stamp(&target) {
                self.record(|ledger| {
                    ledger.insert(file.name.clone(), (size, modified, file.sha256.clone()));
                });
            }
            done += file.size;
        }
        Ok(())
    }

    // file names the catalog does not know: weights a later version replaced, or their leftovers
    fn unused(&self) -> Vec<PathBuf> {
        let known: HashSet<&str> = catalog::models()
            .filter_map(|model| catalog::files(model))
            .flatten()
            .map(|file| file.name.as_str())
            .collect();
        fs::read_dir(&self.dir)
            .into_iter()
            .flatten()
            .flatten()
            .filter(|entry| {
                let name = entry.file_name();
                let name = name.to_string_lossy();
                let base = name.strip_suffix(".part").unwrap_or(&name);
                name != "verified.json" && !known.contains(base)
            })
            .map(|entry| entry.path())
            .filter(|path| path.is_file())
            .collect()
    }

    fn present(&self, file: &WeightFile) -> bool {
        length(&self.dir.join(&file.name)) == file.size
    }

    pub fn inventory(&self) -> (HashMap<&'static str, Value>, Value) {
        let status = catalog::models()
            .map(|model| {
                let files = catalog::files(model).unwrap_or_default();
                let size: u64 = files.iter().map(|file| file.size).sum();
                let absent = files.iter().filter(|file| !self.present(file));
                let (missing, held) = absent.fold((0, 0), |(missing, held), file| {
                    let partial = length(&part(&self.dir.join(&file.name))).min(file.size);
                    (missing + file.size, held + partial)
                });
                let status = json!({
                    "present": missing == 0,
                    "size": size,
                    "missing": missing,
                    "stored": size - missing + held,
                });
                (model.as_str(), status)
            })
            .collect();
        let unused = self.unused();
        let size: u64 = unused.iter().map(|path| length(path)).sum();
        (status, json!({"count": unused.len(), "size": size}))
    }

    pub fn remove(&self, model: &str) -> io::Result<()> {
        let files = catalog::files(model).unwrap_or_default();
        let fetching = self.fetching();
        if files.iter().any(|file| fetching.contains(&file.name.as_str())) {
            return Err(io::Error::other(
                "This model is being downloaded, cancel that or wait for it first",
            ));
        }
        let shared: HashSet<&str> = catalog::models()
            .filter(|other| *other != model)
            .filter_map(|other| catalog::files(other))
            .filter(|files| files.iter().all(|file| self.present(file)))
            .flatten()
            .map(|file| file.name.as_str())
            .collect();
        for file in files {
            if shared.contains(file.name.as_str()) {
                continue;
            }
            let target = self.dir.join(&file.name);
            for path in [part(&target), target] {
                if path.exists() {
                    fs::remove_file(path)?;
                }
            }
            self.record(|ledger| {
                ledger.remove(&file.name);
            });
        }
        Ok(())
    }

    pub fn remove_unused(&self) -> u64 {
        self.unused()
            .into_iter()
            .map(|path| (length(&path), path))
            .filter(|(_, path)| fs::remove_file(path).is_ok())
            .map(|(size, _)| size)
            .sum()
    }
}

fn transient(error: ureq::Error) -> Failure {
    Failure::Network(error.to_string())
}

// fetches one pinned file, resuming a partial one, and only gives it its name once its hash matches
pub fn download(
    file: &WeightFile,
    target: &Path,
    progress: &mut dyn FnMut(u64) -> bool,
) -> Result<(), Failure> {
    let mut waits = WAITS.iter();
    let mut furthest = 0;
    loop {
        match attempt(file, target, progress) {
            Err(Failure::Network(reason)) => {
                let held = length(&part(target));
                // a connection that keeps dropping still gets there as long as each try adds something
                if held > furthest {
                    furthest = held;
                    waits = WAITS.iter();
                }
                let Some(wait) = waits.next() else {
                    return Err(Failure::Network(reason));
                };
                let resume = Instant::now() + Duration::from_secs(*wait);
                while Instant::now() < resume {
                    if !progress(held) {
                        return Err(Failure::Cancelled);
                    }
                    std::thread::sleep(POLL);
                }
            }
            result => return result,
        }
    }
}

fn attempt(file: &WeightFile, target: &Path, progress: &mut dyn FnMut(u64) -> bool) -> Result<(), Failure> {
    let partial = part(target);
    let mut output = OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(&partial)?;
    let mut context = Context::new(&SHA256);
    let mut written = length(&partial);
    if written > file.size {
        output.set_len(0)?;
        written = 0;
    }
    feed(&mut context, &mut output)?;
    if !progress(written) {
        return Err(Failure::Cancelled);
    }
    if written < file.size {
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .http_status_as_error(false)
            .user_agent("split-stem-separator")
            .timeout_connect(Some(STALLED))
            .timeout_recv_response(Some(STALLED))
            .tls_config(
                ureq::tls::TlsConfig::builder()
                    .root_certs(ureq::tls::RootCerts::PlatformVerifier)
                    .build(),
            )
            .build()
            .into();
        let mut request = agent.get(&file.url).header("accept-encoding", "identity");
        if written > 0 {
            request = request.header("range", format!("bytes={written}-"));
        }
        // asked on its own thread, so a dead network cannot hold up a cancel
        let (sender, answer) = channel();
        std::thread::spawn(move || sender.send(request.call()));
        let response = loop {
            match answer.recv_timeout(POLL) {
                Ok(response) => break response.map_err(transient)?,
                Err(RecvTimeoutError::Timeout) if progress(written) => {}
                Err(RecvTimeoutError::Timeout) => return Err(Failure::Cancelled),
                Err(RecvTimeoutError::Disconnected) => {
                    return Err(Failure::Network("the request was dropped".into()));
                }
            }
        };
        let status = response.status().as_u16();
        match status {
            206 => {}
            200 => {
                output.set_len(0)?;
                output.rewind()?;
                context = Context::new(&SHA256);
                written = 0;
            }
            429 | 500.. => return Err(Failure::Network(format!("the server answered {status}"))),
            _ => {
                return Err(Failure::Damaged(format!(
                    "{} could not be downloaded, the server answered {status}",
                    file.name
                )));
            }
        }
        // the body is read on its own thread so a stalled connection can neither hang the queue nor
        // hold up a cancel
        let mut body = response.into_body().into_reader();
        let (sender, chunks) = sync_channel::<io::Result<Vec<u8>>>(4);
        std::thread::spawn(move || {
            loop {
                let mut chunk = vec![0; CHUNK];
                let read = body.read(&mut chunk);
                let last = !matches!(read, Ok(1..));
                let message = read.map(|size| {
                    chunk.truncate(size);
                    chunk
                });
                if sender.send(message).is_err() || last {
                    return;
                }
            }
        });
        let mut heard = Instant::now();
        loop {
            match chunks.recv_timeout(POLL) {
                Ok(Ok(chunk)) if chunk.is_empty() => break,
                Ok(Ok(chunk)) => {
                    heard = Instant::now();
                    written += chunk.len() as u64;
                    if written > file.size {
                        drop(output);
                        fs::remove_file(&partial)?;
                        return Err(Failure::Damaged(format!("{} is larger than expected", file.name)));
                    }
                    output.write_all(&chunk)?;
                    context.update(&chunk);
                }
                Ok(Err(error)) => return Err(Failure::Network(error.to_string())),
                Err(RecvTimeoutError::Timeout) if heard.elapsed() < STALLED => {}
                Err(_) => return Err(Failure::Network("the connection stalled".into())),
            }
            if !progress(written) {
                return Err(Failure::Cancelled);
            }
        }
        if written < file.size {
            return Err(Failure::Network(format!(
                "{} stopped after {written} of {} bytes",
                file.name, file.size
            )));
        }
    }
    output.sync_all()?;
    drop(output);
    if hex(context) != file.sha256 {
        fs::remove_file(&partial)?;
        return Err(Failure::Damaged(format!(
            "{} failed its integrity check, try downloading again",
            file.name
        )));
    }
    fs::rename(&partial, target)?;
    Ok(())
}

// fetches weights for a job that is still waiting, so its download overlaps the one running now
pub struct Prefetch {
    stop: Arc<AtomicBool>,
    thread: std::thread::JoinHandle<()>,
}

impl Prefetch {
    pub fn start(store: Arc<Store>, models: Vec<String>) -> Self {
        let stop = Arc::new(AtomicBool::new(false));
        let stopped = stop.clone();
        let thread = std::thread::spawn(move || {
            for model in models {
                let mut going = |_, _| !stopped.load(Ordering::Relaxed);
                // the job itself reports a failure when its turn comes
                if !going(0, 0) || store.fetch(&model, &mut going).is_err() {
                    return;
                }
            }
        });
        Self { stop, thread }
    }

    // leaves a partial file that the next fetch resumes
    pub fn stop(self) {
        self.stop.store(true, Ordering::Relaxed);
        let _ = self.thread.join();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader};
    use std::net::TcpListener;

    fn hash(bytes: &[u8]) -> String {
        let mut context = Context::new(&SHA256);
        context.update(bytes);
        hex(context)
    }

    // answers each connection with the next reply and hands back the range it was asked for
    fn serve(replies: Vec<Vec<u8>>) -> (String, std::thread::JoinHandle<Vec<Option<String>>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/model", listener.local_addr().unwrap());
        let thread = std::thread::spawn(move || {
            let mut ranges = Vec::new();
            for reply in replies {
                let (mut stream, _) = listener.accept().unwrap();
                let mut range = None;
                for line in BufReader::new(stream.try_clone().unwrap()).lines() {
                    let line = line.unwrap().to_lowercase();
                    if line.is_empty() {
                        break;
                    }
                    range = line.strip_prefix("range: ").map(str::to_string).or(range);
                }
                ranges.push(range);
                stream.write_all(&reply).unwrap();
                // a process another test starts can inherit this socket and keep it open past the drop
                stream.shutdown(std::net::Shutdown::Both).unwrap();
            }
            ranges
        });
        (url, thread)
    }

    fn reply(status: &str, length: usize, body: &[u8]) -> Vec<u8> {
        let head = format!("HTTP/1.1 {status}\r\ncontent-length: {length}\r\nconnection: close\r\n\r\n");
        [head.as_bytes(), body].concat()
    }

    #[test]
    fn a_dropped_download_resumes_where_it_stopped() {
        let root = files::scratch("resume");
        let bytes: Vec<u8> = (0..9000u32).map(|n| n as u8).collect();
        let (url, server) = serve(vec![
            reply("200 OK", bytes.len(), &bytes[..4000]),
            reply("206 Partial Content", bytes.len() - 4000, &bytes[4000..]),
        ]);
        let file = WeightFile {
            name: "m".into(),
            url,
            size: 9000,
            sha256: hash(&bytes),
        };
        download(&file, &root.join("m"), &mut |_| true).unwrap();
        assert_eq!(fs::read(root.join("m")).unwrap(), bytes);
        assert_eq!(server.join().unwrap(), [None, Some("bytes=4000-".into())]);
        assert!(!root.join("m.part").exists());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_connection_that_keeps_dropping_still_gets_there() {
        let root = files::scratch("drops");
        let bytes: Vec<u8> = (0..6000u32).map(|n| n as u8).collect();
        let replies = (0..6).map(|n| {
            let status = if n == 0 { "200 OK" } else { "206 Partial Content" };
            reply(status, 6000 - n * 1000, &bytes[n * 1000..][..1000])
        });
        let (url, server) = serve(replies.collect());
        let file = WeightFile {
            name: "m".into(),
            url,
            size: 6000,
            sha256: hash(&bytes),
        };
        download(&file, &root.join("m"), &mut |_| true).unwrap();
        assert_eq!(fs::read(root.join("m")).unwrap(), bytes);
        assert_eq!(server.join().unwrap().len(), 6);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_server_that_never_answers_can_be_cancelled() {
        let root = files::scratch("silent");
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let file = WeightFile {
            name: "m".into(),
            url: format!("http://{}/m", listener.local_addr().unwrap()),
            size: 4,
            sha256: hash(b"good"),
        };
        let mut asked = 0;
        let begun = Instant::now();
        let stopped = download(&file, &root.join("m"), &mut |_| {
            asked += 1;
            asked < 3
        });
        assert_eq!(stopped, Err(Failure::Cancelled));
        assert!(begun.elapsed() < Duration::from_secs(10));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_model_being_downloaded_is_not_removed() {
        let root = files::scratch("fetching");
        let store = Store::open(root.clone()).unwrap();
        let name = catalog::files("leap-xe-voc").unwrap()[0].name.as_str();
        fs::write(root.join(name), b"1").unwrap();
        store.fetching().push(name);
        assert!(store.remove("leap-xe-voc").is_err());
        assert!(root.join(name).exists());
        store.fetching().clear();
        store.remove("leap-xe-voc").unwrap();
        assert!(!root.join(name).exists());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn wrong_bytes_never_get_the_name() {
        let root = files::scratch("damaged");
        let (url, server) = serve(vec![reply("200 OK", 4, b"evil")]);
        let file = WeightFile {
            name: "m".into(),
            url,
            size: 4,
            sha256: hash(b"good"),
        };
        let failure = download(&file, &root.join("m"), &mut |_| true).unwrap_err();
        assert_eq!(failure.kind(), "model");
        assert_eq!(fs::read_dir(&root).unwrap().count(), 0);
        server.join().unwrap();
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_finished_partial_needs_no_connection() {
        let root = files::scratch("finished");
        fs::write(root.join("m.part"), b"good").unwrap();
        let file = WeightFile {
            name: "m".into(),
            url: "http://127.0.0.1:1/".into(),
            size: 4,
            sha256: hash(b"good"),
        };
        download(&file, &root.join("m"), &mut |_| true).unwrap();
        assert_eq!(fs::read(root.join("m")).unwrap(), b"good");
        fs::write(root.join("m.part"), b"go").unwrap();
        assert_eq!(
            download(&file, &root.join("m"), &mut |_| false),
            Err(Failure::Cancelled)
        );
        assert_eq!(fs::read(root.join("m.part")).unwrap(), b"go");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_file_changed_after_its_check_is_hashed_again() {
        let root = files::scratch("ledger");
        let bytes = vec![7; 10_000];
        let file = WeightFile {
            name: "m".into(),
            url: String::new(),
            size: 10_000,
            sha256: hash(&bytes),
        };
        let store = Store::open(root.clone()).unwrap();
        assert!(!store.trusted(&file));
        fs::write(root.join("m"), &bytes).unwrap();
        assert!(store.trusted(&file));
        assert!(
            Store::open(root.clone())
                .unwrap()
                .known(&file, stamp(&root.join("m")).unwrap())
        );
        std::thread::sleep(Duration::from_millis(20));
        fs::write(root.join("m"), vec![8; 10_000]).unwrap();
        assert!(!store.trusted(&file));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn files_no_model_uses_are_counted_and_removed() {
        let root = files::scratch("unused");
        let store = Store::open(root.clone()).unwrap();
        fs::write(root.join("old.ckpt"), b"12345").unwrap();
        let known = &catalog::files("leap-xe-voc").unwrap()[0].name;
        fs::write(root.join(known), b"1").unwrap();
        let (status, unused) = store.inventory();
        assert_eq!(unused, json!({"count": 1, "size": 5}));
        assert_eq!(status["leap-xe-voc"]["present"], false);
        assert_eq!(store.remove_unused(), 5);
        assert!(root.join(known).exists());
        store.remove("leap-xe-voc").unwrap();
        assert!(!root.join(known).exists());
        fs::remove_dir_all(root).unwrap();
    }
}
