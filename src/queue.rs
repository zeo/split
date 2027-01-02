use crate::catalog;
use crate::engine::{Device, Launch, Manifest, Worker};
use crate::files;
use crate::store::{Failure, Prefetch, Store};
use ring::rand::{SecureRandom, SystemRandom};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::mpsc::{RecvTimeoutError, TryRecvError};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const KEEP_SECONDS: f64 = 7.0 * 86400.0;
const KEEP_JOBS: usize = 40;
const IDLE_WORKER: Duration = Duration::from_secs(120);
const POLL: Duration = Duration::from_millis(250);

const CRASHED: &str = "The separation process stopped unexpectedly. Try again, or pick a lighter tier.";
const INTERRUPTED: &str = "Split closed before this job finished";

#[derive(Clone, Copy, Debug, Default, Deserialize, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Status {
    #[default]
    Queued,
    Running,
    Done,
    Error,
    Cancelled,
}

impl Status {
    pub fn active(self) -> bool {
        matches!(self, Status::Queued | Status::Running)
    }
}

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(default)]
pub struct Record {
    pub id: String,
    pub name: String,
    pub source: PathBuf,
    pub owns_source: bool,
    pub task: String,
    pub tier: String,
    pub isolate: bool,
    pub lead_back: bool,
    pub mode: Option<String>,
    pub stems: Vec<String>,
    pub format: String,
    pub status: Status,
    pub phase: String,
    pub detail: String,
    pub fraction: f64,
    pub phase_fraction: Option<f64>,
    pub device: Option<String>,
    pub error: Option<String>,
    pub error_kind: Option<String>,
    pub outputs: BTreeMap<String, String>,
    pub original: Option<String>,
    pub duration: Option<f64>,
    pub trim_db: f64,
    pub notes: Vec<String>,
    pub created: f64,
    pub started: Option<f64>,
    pub finished: Option<f64>,
    // these three only exist while the job runs
    #[serde(skip_deserializing, skip_serializing_if = "Option::is_none")]
    pub pause_state: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub paused_at: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub paused_seconds: Option<f64>,
}

impl Record {
    // finished stems in the order the job lists them
    pub fn finished_stems(&self) -> Vec<(&str, &str)> {
        self.stems
            .iter()
            .filter_map(|stem| Some((stem.as_str(), self.outputs.get(stem)?.as_str())))
            .collect()
    }

    // what the page shows until the engine confirms what was asked for
    fn show_pause(&mut self, wanted: bool) {
        self.pause_state = match (wanted, self.paused_at.is_some()) {
            (true, true) => Some("paused"),
            (true, false) => Some("pausing"),
            (false, true) => Some("resuming"),
            (false, false) => None,
        };
    }

    fn requeue(&mut self) {
        self.status = Status::Queued;
        self.phase = "queued".into();
        self.detail = "Waiting".into();
        self.fraction = 0.0;
        self.phase_fraction = None;
        self.device = None;
        self.error = None;
        self.error_kind = None;
        self.started = None;
        self.finished = None;
    }
}

#[derive(Clone, Serialize)]
struct Download {
    status: Status,
    fraction: f64,
    error: Option<String>,
}

#[derive(Clone, Debug, PartialEq)]
enum Work {
    Job(String),
    Download(String),
}

#[derive(Clone, Serialize)]
struct Setup {
    status: &'static str,
    fraction: f64,
    size: u64,
    error: Option<String>,
}

#[derive(Clone, Default, Serialize)]
struct Opened {
    seq: u64,
    paths: Vec<PathBuf>,
    error: Option<String>,
}

struct Inner {
    version: u64,
    records: HashMap<String, Record>,
    pending: VecDeque<Work>,
    downloads: BTreeMap<String, Download>,
    device: Option<Value>,
    fatal: Option<String>,
    setup: Setup,
    launch: Option<Launch>,
    opened: Opened,
    update: Value,
    warm: bool,
    // these apply to the job that is running, and are cleared when the next one starts
    cancel: bool,
    pause: bool,
    changed: bool,
    ticked: bool,
}

pub struct Queue {
    pub root: PathBuf,
    pub store: Arc<Store>,
    device: Device,
    manifest: Option<Manifest>,
    inner: Mutex<Inner>,
    work: Condvar,
    news: Condvar,
}

pub enum News {
    State(Value),
    Progress(Value),
}

enum Outcome {
    Done(Value),
    Cancelled,
    Failed {
        kind: String,
        message: String,
        trace: Option<String>,
    },
}

impl From<Failure> for Outcome {
    fn from(failure: Failure) -> Self {
        match failure {
            Failure::Cancelled => Outcome::Cancelled,
            failure => Outcome::Failed {
                kind: failure.kind().into(),
                message: failure.message(),
                trace: None,
            },
        }
    }
}

fn internal(error: impl std::fmt::Display) -> Outcome {
    Outcome::Failed {
        kind: "internal".into(),
        message: error.to_string(),
        trace: None,
    }
}

fn crashed() -> Outcome {
    Outcome::Failed {
        kind: "crash".into(),
        message: CRASHED.into(),
        trace: None,
    }
}

pub fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |since| since.as_secs_f64())
}

fn new_id() -> String {
    let mut bytes = [0; 6];
    SystemRandom::new()
        .fill(&mut bytes)
        .expect("Windows provides random numbers");
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn load(jobs: &Path) -> HashMap<String, Record> {
    let mut records = HashMap::new();
    for entry in fs::read_dir(jobs).into_iter().flatten().flatten() {
        let folder = entry.path();
        let Ok(text) = fs::read(folder.join("job.json")) else {
            continue;
        };
        let Ok(mut record) = serde_json::from_slice::<Record>(&text) else {
            continue;
        };
        if entry.file_name().to_string_lossy() != record.id {
            continue;
        }
        if record.status.active() {
            record.status = Status::Error;
            record.error = Some(INTERRUPTED.into());
            record.error_kind = Some("interrupted".into());
            let _ = fs::remove_dir_all(folder.join("work"));
        }
        records.insert(record.id.clone(), record);
    }
    records
}

impl Queue {
    pub fn open(root: PathBuf) -> io::Result<Arc<Self>> {
        let jobs = root.join("jobs");
        fs::create_dir_all(jobs.join("uploads"))?;
        let store = Arc::new(Store::open(root.join("models"))?);
        let manifest = Manifest::embedded();
        let program = std::env::var_os("SPLIT_ENGINE")
            .map(PathBuf::from)
            .or_else(|| manifest.as_ref()?.installed(&root));
        let engine = manifest
            .as_ref()
            .map_or("development", |manifest| &manifest.version);
        let device = Device::new(&root, engine);
        let known = device.known();
        let queue = Arc::new(Self {
            inner: Mutex::new(Inner {
                version: 0,
                records: load(&jobs),
                pending: VecDeque::new(),
                downloads: BTreeMap::new(),
                warm: known.is_none(),
                device: known,
                fatal: None,
                setup: Setup {
                    status: if program.is_some() { "ready" } else { "missing" },
                    fraction: 0.0,
                    size: manifest.as_ref().map_or(0, Manifest::size),
                    error: None,
                },
                launch: program.map(|program| Launch::new(program, &root)),
                opened: Opened::default(),
                update: crate::updates::nothing(),
                cancel: false,
                pause: false,
                changed: true,
                ticked: false,
            }),
            root,
            store,
            device,
            manifest,
            work: Condvar::new(),
            news: Condvar::new(),
        });
        // the browser profile 0.5 and earlier kept
        let _ = fs::remove_dir_all(queue.root.join("webview"));
        if let Some(manifest) = &queue.manifest
            && manifest.installed(&queue.root).is_some()
        {
            manifest.tidy(&queue.root);
        }
        queue.sweep(true);
        queue.drop_stray_uploads();
        Ok(queue)
    }

    pub fn start(self: &Arc<Self>) {
        let leftovers = self.leftovers();
        std::thread::spawn(move || {
            for folder in leftovers {
                let _ = fs::remove_dir_all(folder);
            }
        });
        let queue = self.clone();
        std::thread::spawn(move || queue.run());
        if self.lock().launch.is_none() {
            self.install_engine();
        }
    }

    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    fn change<T>(&self, change: impl FnOnce(&mut Inner) -> T) -> T {
        let mut inner = self.lock();
        let result = change(&mut inner);
        inner.version += 1;
        inner.changed = true;
        self.news.notify_all();
        self.work.notify_all();
        result
    }

    fn tick(&self, change: impl FnOnce(&mut Inner)) {
        let mut inner = self.lock();
        change(&mut inner);
        inner.ticked = true;
        self.news.notify_all();
    }

    // waits for something the page has not seen; several changes in a row arrive as one
    pub fn news(&self) -> News {
        let mut inner = self
            .news
            .wait_while(self.lock(), |inner| !inner.changed && !inner.ticked)
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        inner.ticked = false;
        if std::mem::take(&mut inner.changed) {
            return News::State(snapshot(&inner));
        }
        let jobs: HashMap<&String, Value> = inner
            .records
            .values()
            .filter(|record| record.status == Status::Running)
            .map(|record| {
                let progress = json!({
                    "phase": record.phase,
                    "detail": record.detail,
                    "fraction": record.fraction,
                    "phase_fraction": record.phase_fraction,
                    "duration": record.duration,
                    "device": record.device,
                });
                (&record.id, progress)
            })
            .collect();
        let downloads: HashMap<&String, Value> = inner
            .downloads
            .iter()
            .filter(|(_, download)| download.status == Status::Running)
            .map(|(model, download)| (model, json!({"fraction": download.fraction})))
            .collect();
        News::Progress(json!({
            "jobs": jobs,
            "downloads": downloads,
            "engine": inner.setup.fraction,
        }))
    }

    pub fn snapshot(&self) -> Value {
        snapshot(&self.lock())
    }

    pub fn device_state(&self) -> (Option<Value>, Option<String>) {
        let inner = self.lock();
        (inner.device.clone(), inner.fatal.clone())
    }

    pub fn folder(&self, id: &str) -> PathBuf {
        self.root.join("jobs").join(id)
    }

    pub fn uploads(&self) -> PathBuf {
        self.root.join("jobs").join("uploads")
    }

    pub fn get(&self, id: &str) -> Option<Record> {
        self.lock().records.get(id).cloned()
    }

    // oldest first, so a later song of the same name is the one that gets renumbered
    pub fn finished(&self) -> Vec<Record> {
        let mut done: Vec<Record> = self
            .lock()
            .records
            .values()
            .filter(|record| record.status == Status::Done)
            .cloned()
            .collect();
        done.sort_by(|a, b| a.created.total_cmp(&b.created));
        done
    }

    pub fn busy(&self) -> bool {
        let inner = self.lock();
        inner.records.values().any(|record| record.status.active())
            || inner.downloads.values().any(|download| download.status.active())
    }

    pub fn launch(&self) -> Result<Launch, String> {
        self.lock()
            .launch
            .clone()
            .ok_or_else(|| "The engine is still being set up".into())
    }

    pub fn warm(&self) {
        self.lock().warm = true;
        self.work.notify_all();
    }

    pub fn offer(&self, paths: Vec<PathBuf>, error: Option<String>) {
        self.change(|inner| {
            inner.opened = Opened {
                seq: inner.opened.seq + 1,
                paths,
                error,
            }
        });
    }

    pub fn set_update(&self, update: Value) {
        if self.lock().update != update {
            self.change(|inner| inner.update = update);
        }
    }

    fn save(&self, record: &Record) -> io::Result<()> {
        files::replace(
            &self.folder(&record.id).join("job.json"),
            &serde_json::to_vec(record)?,
        )
    }

    // every job is on disk before any of them is queued, so a full disk queues none
    pub fn add(&self, mut records: Vec<Record>) -> io::Result<Vec<String>> {
        for index in 0..records.len() {
            let record = &mut records[index];
            record.id = new_id();
            record.created = now() + index as f64 * 1e-6;
            record.requeue();
            let folder = self.folder(&record.id);
            if let Err(error) = fs::create_dir(&folder).and_then(|()| self.save(&records[index])) {
                for record in &records[..=index] {
                    let _ = fs::remove_dir_all(self.folder(&record.id));
                }
                return Err(error);
            }
        }
        let ids: Vec<String> = records.iter().map(|record| record.id.clone()).collect();
        self.change(|inner| {
            for record in records {
                inner.pending.push_back(Work::Job(record.id.clone()));
                inner.records.insert(record.id.clone(), record);
            }
        });
        self.sweep(false);
        Ok(ids)
    }

    pub fn cancel(&self, id: &str) {
        let queued = {
            let mut inner = self.lock();
            match inner.records.get(id).map(|record| record.status) {
                Some(Status::Running) => {
                    inner.cancel = true;
                    false
                }
                Some(Status::Queued) => {
                    inner.pending.retain(|work| *work != Work::Job(id.into()));
                    // the queue may have just taken this job out to start it
                    if let Some(record) = inner.records.get_mut(id) {
                        record.status = Status::Cancelled;
                    }
                    true
                }
                _ => false,
            }
        };
        if queued {
            self.finish(id, Outcome::Cancelled);
        }
    }

    pub fn pause(&self, id: &str, paused: bool) -> bool {
        self.change(|inner| {
            let cancelled = inner.cancel;
            let Some(record) = inner
                .records
                .get_mut(id)
                .filter(|record| record.status == Status::Running && !cancelled)
            else {
                return false;
            };
            record.show_pause(paused);
            inner.pause = paused;
            true
        })
    }

    pub fn retry(&self, id: &str) -> Result<String, String> {
        let mut record = self.get(id).ok_or("No such job")?;
        if record.status.active() {
            return Err("This job is still in the queue".into());
        }
        if record.owns_source {
            if !record.source.is_file() {
                return Err("The uploaded file for this job was cleaned up, add it again".into());
            }
            let copy = self
                .keep_copy(&record.source)
                .map_err(|error| error.to_string())?;
            record.source = copy;
        }
        let fresh = Record {
            outputs: BTreeMap::new(),
            original: None,
            duration: None,
            trim_db: 0.0,
            notes: Vec::new(),
            ..record
        };
        let owned = fresh.owns_source.then(|| fresh.source.clone());
        let mut ids = self.add(vec![fresh]).map_err(|error| {
            if let Some(copy) = owned {
                let _ = fs::remove_file(copy);
            }
            error.to_string()
        })?;
        Ok(ids.remove(0))
    }

    // a job made from another job's stem must survive that job being deleted
    pub fn keep_copy(&self, source: &Path) -> io::Result<PathBuf> {
        let mut target = self.uploads().join(new_id());
        if let Some(extension) = source.extension() {
            target.set_extension(extension);
        }
        fs::copy(source, &target).inspect_err(|_| {
            let _ = fs::remove_file(&target);
        })?;
        Ok(target)
    }

    pub fn delete(&self, id: &str) -> Result<(), String> {
        let record = self.forget(id)?;
        let _ = fs::remove_dir_all(self.folder(id));
        if record.owns_source {
            let _ = fs::remove_file(record.source);
        }
        Ok(())
    }

    // the record goes first: what is left without one is never listed again, and goes at the next launch
    fn forget(&self, id: &str) -> Result<Record, String> {
        let record = self.get(id).ok_or("No such job")?;
        if record.status.active() {
            return Err("Cancel the job before deleting it".into());
        }
        let removed = fs::remove_file(self.folder(id).join("job.json"));
        if let Err(error) = removed
            && error.kind() != io::ErrorKind::NotFound
        {
            return Err(format!("Could not delete this job: {error}"));
        }
        self.change(|inner| inner.records.remove(id));
        Ok(record)
    }

    // folders of deleted jobs, kept until now by another program that held one of their files
    fn leftovers(&self) -> Vec<PathBuf> {
        fs::read_dir(self.root.join("jobs"))
            .into_iter()
            .flatten()
            .flatten()
            .filter(|entry| {
                let name = entry.file_name();
                let name = name.to_string_lossy();
                name.len() == 12 && name.bytes().all(|byte| byte.is_ascii_hexdigit())
            })
            .map(|entry| entry.path())
            .filter(|folder| folder.join("job.json").try_exists().is_ok_and(|found| !found))
            .collect()
    }

    pub fn clear(&self) -> usize {
        let done: Vec<String> = {
            let inner = self.lock();
            let settled = inner.records.values().filter(|record| !record.status.active());
            settled.map(|record| record.id.clone()).collect()
        };
        done.iter().filter(|id| self.delete(id).is_ok()).count()
    }

    // finished jobs go after a week; at launch, so do those past the newest few of earlier sessions
    fn sweep(&self, startup: bool) {
        let limit = now() - KEEP_SECONDS;
        let mut settled: Vec<(f64, String)> = {
            let inner = self.lock();
            let settled = inner.records.values().filter(|record| !record.status.active());
            settled
                .map(|record| (record.created, record.id.clone()))
                .collect()
        };
        settled.sort_by(|a, b| b.0.total_cmp(&a.0));
        for (index, (created, id)) in settled.into_iter().enumerate() {
            if startup && (created < limit || index >= KEEP_JOBS) {
                // the window waits for this one, so start() removes the folders
                let _ = self.forget(&id);
            } else if created < limit {
                let _ = self.delete(&id);
            }
        }
    }

    fn drop_stray_uploads(&self) {
        let inner = self.lock();
        for entry in fs::read_dir(self.uploads()).into_iter().flatten().flatten() {
            let path = entry.path();
            if !inner.records.values().any(|record| record.source == path) {
                let _ = fs::remove_file(path);
            }
        }
    }

    pub fn download(&self, model: &str) {
        self.change(|inner| {
            if inner
                .downloads
                .get(model)
                .is_some_and(|download| download.status.active())
            {
                return;
            }
            let queued = Download {
                status: Status::Queued,
                fraction: 0.0,
                error: None,
            };
            inner.downloads.insert(model.into(), queued);
            inner.pending.push_back(Work::Download(model.into()));
        });
    }

    pub fn cancel_download(&self, model: &str) {
        self.change(|inner| {
            if let Some(download) = inner.downloads.get_mut(model)
                && download.status.active()
            {
                download.status = Status::Cancelled;
                inner.pending.retain(|work| *work != Work::Download(model.into()));
            }
        });
    }

    pub fn install_engine(self: &Arc<Self>) {
        let mut inner = self.lock();
        if inner.launch.is_some() || inner.setup.status == "installing" {
            return;
        }
        inner.setup = Setup {
            status: "installing",
            fraction: 0.0,
            error: None,
            size: inner.setup.size,
        };
        drop(inner);
        self.change(|_| ());
        let queue = self.clone();
        std::thread::spawn(move || {
            let installed = match &queue.manifest {
                None => Err("This build has no engine, set SPLIT_ENGINE to a Python that has split".into()),
                Some(manifest) => manifest
                    .install(&queue.root, &mut |done, total| {
                        queue.tick(|inner| inner.setup.fraction = done as f64 / total as f64);
                        true
                    })
                    .map_err(|failure| match failure {
                        Failure::Network(_) => {
                            "Could not download the engine. Check your connection and try again.".into()
                        }
                        failure => failure.message(),
                    }),
            };
            queue.change(|inner| match installed {
                Ok(program) => {
                    inner.setup.status = "ready";
                    inner.launch = Some(Launch::new(program, &queue.root));
                }
                Err(error) => {
                    inner.setup.status = "error";
                    inner.setup.error = Some(error);
                }
            });
        });
    }

    fn run(&self) {
        let mut worker = None;
        loop {
            match self.next(&mut worker) {
                Work::Download(model) => self.run_download(&model),
                Work::Job(id) => {
                    let mut prefetch = None;
                    let outcome = self.run_job(&id, &mut worker, &mut prefetch);
                    self.finish(&id, outcome);
                    if let Some(prefetch) = prefetch {
                        prefetch.stop();
                    }
                }
            }
        }
    }

    fn next(&self, worker: &mut Option<Worker>) -> Work {
        let mut idle = Instant::now();
        let mut inner = self.lock();
        loop {
            let ready = inner.launch.is_some();
            let found = inner
                .pending
                .iter()
                .position(|work| ready || matches!(work, Work::Download(_)));
            if let Some(work) = found.and_then(|index| inner.pending.remove(index)) {
                return work;
            }
            if ready && std::mem::take(&mut inner.warm) {
                idle = Instant::now();
                if worker.is_none() {
                    let launch = inner.launch.clone();
                    drop(inner);
                    // a failure here shows up again, with its reason, when a job needs the engine
                    *worker = launch.and_then(|launch| launch.worker().ok());
                    inner = self.lock();
                    continue;
                }
            }
            let Some(running) = worker else {
                inner = self
                    .work
                    .wait(inner)
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                continue;
            };
            let reply = running.replies.try_recv();
            if reply != Err(TryRecvError::Empty) || idle.elapsed() > IDLE_WORKER {
                // ending the engine takes a moment the page must not wait for
                drop(inner);
                if reply.map_or(true, |reply| self.note(&reply).is_some()) {
                    *worker = None;
                }
                inner = self.lock();
                continue;
            }
            inner = self
                .work
                .wait_timeout(inner, POLL)
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .0;
        }
    }

    // takes in what the engine says about itself; a reason it cannot run at all comes back
    fn note(&self, reply: &Value) -> Option<Outcome> {
        match reply["type"].as_str() {
            Some("ready") => {
                self.device.remember(&reply["device"]);
                self.change(|inner| {
                    inner.device = Some(reply["device"].clone());
                    inner.fatal = None;
                });
                None
            }
            Some("fatal") => {
                let message = reply["message"].as_str().unwrap_or(CRASHED).to_string();
                self.change(|inner| inner.fatal = Some(message.clone()));
                let kind = reply["kind"].as_str().unwrap_or("internal").into();
                Some(Outcome::Failed {
                    kind,
                    message,
                    trace: None,
                })
            }
            _ => None,
        }
    }

    fn run_download(&self, model: &str) {
        let running = self.change(|inner| match inner.downloads.get_mut(model) {
            Some(download) if download.status == Status::Queued => {
                download.status = Status::Running;
                true
            }
            _ => false,
        });
        if !running {
            return;
        }
        let result = self.store.fetch(model, &mut |done, total| {
            let mut going = false;
            self.tick(|inner| {
                if let Some(download) = inner.downloads.get_mut(model) {
                    going = download.status == Status::Running;
                    download.fraction = done as f64 / total.max(1) as f64;
                }
            });
            going
        });
        self.change(|inner| {
            let Some(download) = inner.downloads.get_mut(model) else {
                return;
            };
            // asked for again while the cancelled one was still winding down
            if result.is_err() && download.status == Status::Queued {
                return;
            }
            match result {
                Ok(()) => {
                    *download = Download {
                        status: Status::Done,
                        fraction: 1.0,
                        error: None,
                    }
                }
                Err(Failure::Cancelled) => download.status = Status::Cancelled,
                Err(failure) => {
                    download.status = Status::Error;
                    download.error = Some(failure.message());
                }
            }
        });
    }

    fn fetch_for(&self, id: &str, model: &str) -> Result<(), Failure> {
        let detail = format!("Downloading {}", catalog::label(model));
        self.store.fetch(model, &mut |done, total| {
            let mut going = false;
            self.tick(|inner| {
                going = !inner.cancel;
                if let Some(record) = inner.records.get_mut(id) {
                    record.phase = "download".into();
                    record.detail.clone_from(&detail);
                    record.phase_fraction = Some(done as f64 / total.max(1) as f64);
                }
            });
            going
        })
    }

    fn run_job(&self, id: &str, worker: &mut Option<Worker>, prefetch: &mut Option<Prefetch>) -> Outcome {
        let started = self.change(|inner| {
            inner.cancel = false;
            inner.pause = false;
            let record = inner
                .records
                .get_mut(id)
                .filter(|record| record.status == Status::Queued)?;
            record.status = Status::Running;
            record.phase = "starting".into();
            record.detail = "Starting".into();
            record.started = Some(now());
            Some(record.clone())
        });
        let Some(record) = started else {
            return Outcome::Cancelled;
        };
        if let Err(error) = self.save(&record) {
            return internal(error);
        }
        for model in models(&record) {
            if let Err(failure) = self.fetch_for(id, model) {
                return failure.into();
            }
        }
        *prefetch = self.prefetch_next();
        match self.separate(&record, worker) {
            Outcome::Done(result) => match self.publish(id, &result) {
                Ok(()) => Outcome::Done(result),
                Err(error) => internal(error),
            },
            // whatever stopped it may have left the engine mid-song
            outcome => outcome,
        }
    }

    fn prefetch_next(&self) -> Option<Prefetch> {
        let next = {
            let inner = self.lock();
            let mut jobs = inner.pending.iter().filter_map(|work| match work {
                Work::Job(id) => inner.records.get(id),
                Work::Download(_) => None,
            });
            jobs.next().cloned()?
        };
        let models = models(&next).into_iter().map(String::from).collect();
        Some(Prefetch::start(self.store.clone(), models))
    }

    fn separate(&self, record: &Record, worker: &mut Option<Worker>) -> Outcome {
        let work = self.folder(&record.id).join("work");
        if work.exists()
            && let Err(error) = fs::remove_dir_all(&work)
        {
            return internal(error);
        }
        let mut request = json!(record);
        request["key"] = json!(record.id);
        request["job_dir"] = json!(work);
        // the record's own field says what a finished job kept; every job is asked to keep the mix
        request["original"] = json!(true);
        // an engine that idled may have died since; a fresh one gets the request once more
        let sent = worker
            .as_mut()
            .is_some_and(|worker| worker.send(&request).is_ok());
        if !sent {
            *worker = None;
            let fresh = self
                .launch()
                .and_then(|launch| launch.worker().map_err(|error| error.to_string()));
            match fresh {
                Ok(mut fresh) => {
                    if fresh.send(&request).is_err() {
                        return crashed();
                    }
                    *worker = Some(fresh);
                }
                Err(error) => {
                    return Outcome::Failed {
                        kind: "setup".into(),
                        message: error,
                        trace: None,
                    };
                }
            }
        }
        let mut paused = false;
        let outcome = loop {
            let Some(running) = worker.as_mut() else {
                return crashed();
            };
            let reply = running.replies.recv_timeout(POLL);
            let (cancel, pause) = {
                let inner = self.lock();
                (inner.cancel, inner.pause)
            };
            if cancel {
                break Outcome::Cancelled;
            }
            if pause != paused {
                let control = json!({"kind": "pause", "key": record.id, "paused": pause});
                if running.send(&control).is_err() {
                    break crashed();
                }
                paused = pause;
            }
            let reply = match reply {
                Ok(reply) => reply,
                Err(RecvTimeoutError::Timeout) => continue,
                Err(RecvTimeoutError::Disconnected) => break crashed(),
            };
            if let Some(fatal) = self.note(&reply) {
                break fatal;
            }
            if reply["key"] != record.id.as_str() {
                continue;
            }
            match reply["type"].as_str() {
                Some("progress") => self.tick(|inner| {
                    if let Some(record) = inner.records.get_mut(&record.id) {
                        progress(record, &reply);
                    }
                }),
                Some("pause") => self.change(|inner| {
                    let wanted = inner.pause;
                    let Some(record) = inner.records.get_mut(&record.id) else {
                        return;
                    };
                    if reply["paused"] == true {
                        record.paused_at = Some(now());
                    } else if let Some(since) = record.paused_at.take() {
                        let before = record.paused_seconds.unwrap_or(0.0);
                        record.paused_seconds = Some(before + (now() - since).max(0.0));
                    }
                    record.show_pause(wanted);
                }),
                Some("done") => return Outcome::Done(reply),
                Some("error") => {
                    let text = |field: &str| reply[field].as_str().map(String::from);
                    // the engine reported this itself, so it is still good for the next job
                    let _ = fs::remove_dir_all(&work);
                    return Outcome::Failed {
                        kind: text("kind").unwrap_or_else(|| "internal".into()),
                        message: text("message").unwrap_or_else(|| CRASHED.into()),
                        trace: text("trace"),
                    };
                }
                _ => {}
            }
        };
        *worker = None;
        let _ = fs::remove_dir_all(&work);
        outcome
    }

    // moves everything the engine wrote next to the record, or nothing
    fn publish(&self, id: &str, result: &Value) -> io::Result<()> {
        let folder = self.folder(id);
        let work = folder.join("work");
        let outputs = result["outputs"]
            .as_object()
            .into_iter()
            .flat_map(|outputs| outputs.values());
        let mut names: Vec<&str> = outputs
            .chain([&result["original"]])
            .filter_map(Value::as_str)
            .collect();
        if names.len() < 2 || !names.iter().all(|name| work.join(name).is_file()) {
            return Err(io::Error::other("Missing encoded output"));
        }
        names.extend(
            ["peaks", "lossless"]
                .into_iter()
                .filter(|name| work.join(name).exists()),
        );
        for (index, name) in names.iter().enumerate() {
            let target = folder.join(name);
            let moved = if target.exists() {
                Err(io::Error::other(format!("{name} already exists")))
            } else {
                fs::rename(work.join(name), target)
            };
            if let Err(error) = moved {
                for name in &names[..index] {
                    let _ = fs::rename(folder.join(name), work.join(name));
                }
                let _ = fs::remove_dir_all(&work);
                return Err(error);
            }
        }
        let _ = fs::remove_dir_all(work);
        Ok(())
    }

    fn finish(&self, id: &str, outcome: Outcome) {
        let mut log = None;
        let record = self.change(|inner| {
            let record = inner.records.get_mut(id)?;
            record.finished = Some(now());
            record.phase_fraction = None;
            record.pause_state = None;
            record.paused_at = None;
            record.paused_seconds = None;
            match outcome {
                Outcome::Done(result) => {
                    record.status = Status::Done;
                    record.phase = "done".into();
                    record.detail = "Done".into();
                    record.fraction = 1.0;
                    record.outputs = serde_json::from_value(result["outputs"].clone()).unwrap_or_default();
                    record.original = result["original"].as_str().map(String::from);
                    record.duration = result["duration"].as_f64().or(record.duration);
                    record.trim_db = result["trim_db"].as_f64().unwrap_or(0.0);
                    record.notes = serde_json::from_value(result["notes"].clone()).unwrap_or_default();
                }
                Outcome::Cancelled => {
                    record.status = Status::Cancelled;
                    record.phase = "cancelled".into();
                    record.detail = "Cancelled".into();
                }
                Outcome::Failed { kind, message, trace } => {
                    record.status = Status::Error;
                    record.phase = "error".into();
                    record.error = Some(message);
                    record.error_kind = Some(kind);
                    log = trace;
                }
            }
            Some(record.clone())
        });
        let Some(record) = record else { return };
        if let Some(trace) = log {
            let _ = fs::write(self.folder(id).join("error.log"), trace);
        }
        // when the disk is full the result stays usable until the app closes, and the song after that
        let saved = self.save(&record);
        if saved.is_ok() && record.status == Status::Done && record.owns_source {
            let _ = fs::remove_file(&record.source);
        }
    }
}

fn models(record: &Record) -> Vec<&'static str> {
    catalog::task(&record.task).map_or_else(Vec::new, |task| {
        task.planned_models(&record.tier, record.isolate, record.lead_back, &record.stems)
    })
}

fn progress(record: &mut Record, reply: &Value) {
    if let Some(phase) = reply["phase"].as_str() {
        record.phase = phase.into();
    }
    if let Some(detail) = reply["detail"].as_str() {
        record.detail = detail.into();
    }
    if let Some(fraction) = reply["fraction"].as_f64() {
        record.fraction = fraction;
    }
    if let Some(duration) = reply["duration"].as_f64() {
        record.duration = Some(duration);
    }
    if let Some(device) = reply["device"].as_str() {
        record.device = Some(device.into());
    }
    record.phase_fraction = reply["phase_fraction"].as_f64();
}

fn snapshot(inner: &Inner) -> Value {
    let mut jobs: Vec<&Record> = inner.records.values().collect();
    jobs.sort_by(|a, b| b.created.total_cmp(&a.created));
    json!({
        "version": inner.version,
        "jobs": jobs,
        "downloads": inner.downloads,
        "device": inner.device,
        "fatal": inner.fatal,
        "engine": inner.setup,
        "opened": inner.opened,
        "update": inner.update,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const ENGINE: &str = "queue::tests::a_stand_in_for_the_engine";

    // separates nothing: it answers the way the real one does, and holds a song until told to finish it
    #[test]
    #[ignore = "the other tests start this as their engine"]
    fn a_stand_in_for_the_engine() {
        let (sender, inbox) = std::sync::mpsc::channel::<Value>();
        std::thread::spawn(move || {
            for line in io::stdin().lines() {
                sender
                    .send(serde_json::from_str(&line.unwrap()).unwrap())
                    .unwrap();
            }
            std::process::exit(0);
        });
        let say = |reply: Value| println!("\n{reply}");
        say(json!({"type": "ready", "device": {"kind": "cpu", "name": "test"}}));
        for request in &inbox {
            if request["kind"] == "pause" {
                continue;
            }
            let key = &request["key"];
            let source = PathBuf::from(request["source"].as_str().unwrap());
            let work = PathBuf::from(request["job_dir"].as_str().unwrap());
            fs::create_dir(&work).unwrap();
            say(json!({"type": "progress", "key": key, "phase": "separate", "fraction": 0.5}));
            let script = fs::read_to_string(&source).unwrap();
            if script == "crash" {
                std::process::exit(1);
            }
            if script == "refuse" {
                say(
                    json!({"type": "error", "key": key, "kind": "media", "message": "No sound", "trace": "why"}),
                );
                continue;
            }
            let mut paused = false;
            while paused || !source.with_extension("go").exists() {
                if let Ok(control) = inbox.recv_timeout(Duration::from_millis(10)) {
                    paused = control["paused"] == true;
                    say(json!({"type": "pause", "key": key, "paused": paused}));
                }
            }
            fs::write(work.join("vocals.wav"), "vocals").unwrap();
            let original = (request["original"] == true).then_some("original.flac");
            if let Some(name) = original {
                fs::write(work.join(name), "mix").unwrap();
            }
            say(json!({
                "type": "done", "key": key, "outputs": {"vocals": "vocals.wav"}, "original": original,
                "duration": 1.5, "trim_db": -1.0, "notes": ["a note"],
            }));
        }
    }

    fn open(name: &str) -> Arc<Queue> {
        let root = files::scratch(name);
        let program = root.join("engine.cmd");
        let test = std::env::current_exe().unwrap();
        let line = format!("@\"{}\" --ignored --exact {ENGINE} --nocapture", test.display());
        fs::write(&program, line).unwrap();
        let queue = Queue::open(root.clone()).unwrap();
        queue.lock().launch = Some(Launch::new(program, &root));
        queue.start();
        queue
    }

    // no task of this name exists, so no weights are fetched for it
    fn add(queue: &Queue, name: &str, script: &str) -> String {
        let source = queue.root.join(format!("{name}.song"));
        fs::write(&source, script).unwrap();
        let record = Record {
            name: name.into(),
            source,
            task: "test".into(),
            stems: vec!["vocals".into()],
            ..Record::default()
        };
        queue.add(vec![record]).unwrap().remove(0)
    }

    fn release(queue: &Queue, name: &str) {
        fs::write(queue.root.join(format!("{name}.go")), "").unwrap();
    }

    fn when(queue: &Queue, id: &str, what: &str, holds: impl Fn(&Record) -> bool) -> Record {
        let started = Instant::now();
        loop {
            let record = queue.get(id).unwrap();
            if holds(&record) {
                return record;
            }
            assert!(
                started.elapsed() < Duration::from_secs(20),
                "never {what}: {record:?}"
            );
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    fn separating(queue: &Queue, id: &str) {
        when(queue, id, "separating", |record| record.fraction == 0.5);
    }

    fn on_disk(queue: &Queue, id: &str) -> Value {
        serde_json::from_slice(&fs::read(queue.folder(id).join("job.json")).unwrap()).unwrap()
    }

    #[test]
    fn a_job_publishes_its_stems_and_the_mix_they_came_from() {
        let queue = open("queue-done");
        release(&queue, "song");
        let id = add(&queue, "song", "");
        let done = when(&queue, &id, "done", |record| record.status == Status::Done);
        assert_eq!(done.original.as_deref(), Some("original.flac"));
        assert_eq!(
            (done.duration, done.trim_db, done.notes.len()),
            (Some(1.5), -1.0, 1)
        );
        let folder = queue.folder(&id);
        assert!(folder.join("vocals.wav").is_file() && folder.join("original.flac").is_file());
        assert!(!folder.join("work").exists());
        assert_eq!(queue.device_state().0.unwrap()["name"], "test");
        assert!(
            queue.root.join("song.song").is_file(),
            "a song the user picked is never removed"
        );
    }

    #[test]
    fn a_failed_or_crashed_job_says_so_and_the_next_one_still_runs() {
        let queue = open("queue-fail");
        release(&queue, "last");
        let refused = add(&queue, "refused", "refuse");
        let crashed = add(&queue, "crashed", "crash");
        let last = add(&queue, "last", "");
        when(&queue, &last, "done", |record| record.status == Status::Done);
        let refused = queue.get(&refused).unwrap();
        assert_eq!(refused.error.as_deref(), Some("No sound"));
        let log = fs::read_to_string(queue.folder(&refused.id).join("error.log")).unwrap();
        assert_eq!(log, "why");
        assert_eq!(queue.get(&crashed).unwrap().error_kind.as_deref(), Some("crash"));
        assert!(!queue.folder(&crashed).join("work").exists());
    }

    #[test]
    fn pausing_holds_only_the_running_job_and_leaves_no_trace_once_it_is_done() {
        let queue = open("queue-pause");
        let first = add(&queue, "first", "");
        let second = add(&queue, "second", "");
        separating(&queue, &first);
        assert!(!queue.pause(&second, true), "a waiting job cannot be paused");
        assert!(queue.pause(&first, true) && queue.pause(&first, true));
        let paused = when(&queue, &first, "paused", |record| {
            record.pause_state == Some("paused")
        });
        assert_eq!((paused.status, paused.fraction), (Status::Running, 0.5));
        assert!(on_disk(&queue, &first).get("paused_at").is_none());
        release(&queue, "first");
        std::thread::sleep(Duration::from_millis(300));
        assert_eq!(queue.get(&first).unwrap().status, Status::Running);
        assert!(queue.pause(&first, false) && queue.pause(&first, false));
        when(&queue, &first, "done", |record| record.status == Status::Done);
        for record in [json!(queue.get(&first)), on_disk(&queue, &first)] {
            for field in ["pause_state", "paused_at", "paused_seconds"] {
                assert!(record.get(field).is_none(), "{field}");
            }
        }
        separating(&queue, &second);
        assert!(queue.get(&second).unwrap().pause_state.is_none());
    }

    #[test]
    fn cancelling_a_paused_job_cleans_up_and_unblocks_the_next() {
        let queue = open("queue-cancel");
        release(&queue, "next");
        let paused = add(&queue, "paused", "");
        let waiting = add(&queue, "waiting", "");
        let next = add(&queue, "next", "");
        separating(&queue, &paused);
        queue.pause(&paused, true);
        when(&queue, &paused, "paused", |record| {
            record.pause_state == Some("paused")
        });
        queue.cancel(&waiting);
        assert_eq!(queue.get(&waiting).unwrap().status, Status::Cancelled);
        queue.cancel(&paused);
        assert!(!queue.pause(&paused, false), "a cancelled job does not resume");
        when(&queue, &next, "done", |record| record.status == Status::Done);
        assert_eq!(on_disk(&queue, &paused)["status"], "cancelled");
        assert!(!queue.folder(&paused).join("work").exists());
        let again = queue.retry(&paused).unwrap();
        separating(&queue, &again);
    }

    #[test]
    fn a_job_cut_short_by_closing_the_app_is_listed_as_interrupted() {
        let root = files::scratch("queue-interrupted");
        let folder = root.join("jobs").join("abc");
        fs::create_dir_all(folder.join("work")).unwrap();
        let record = json!({"id": "abc", "status": "running", "created": now(), "paused_at": 1.0});
        fs::write(folder.join("job.json"), record.to_string()).unwrap();
        let queue = Queue::open(root).unwrap();
        let record = queue.get("abc").unwrap();
        assert_eq!(record.error_kind.as_deref(), Some("interrupted"));
        assert!(!folder.join("work").exists());
    }

    #[test]
    fn what_a_deleted_job_left_behind_goes_at_the_next_launch() {
        use std::os::windows::fs::OpenOptionsExt;
        let root = files::scratch("queue-leftovers");
        let song = |id: &str, created: f64| {
            let folder = root.join("jobs").join(id);
            fs::create_dir_all(&folder).unwrap();
            fs::write(folder.join("vocals.wav"), "vocals").unwrap();
            let record = json!({"id": id, "status": "done", "created": created});
            fs::write(folder.join("job.json"), record.to_string()).unwrap();
            folder
        };
        let kept = song("00000000000a", now());
        let held = song("00000000000b", now());
        let expired = song("00000000000c", now() - KEEP_SECONDS - 60.0);
        let other = root.join("jobs").join("not a job");
        fs::create_dir(&other).unwrap();

        let editor = fs::OpenOptions::new()
            .read(true)
            .share_mode(0)
            .open(held.join("vocals.wav"))
            .unwrap();
        let queue = Queue::open(root.clone()).unwrap();
        queue.delete("00000000000b").unwrap();
        assert!(held.join("vocals.wav").exists());
        drop(editor);

        let queue = Queue::open(root).unwrap();
        assert_eq!(queue.finished().len(), 1);
        queue.start();
        let started = Instant::now();
        while held.exists() || expired.exists() {
            assert!(started.elapsed() < Duration::from_secs(20), "still there");
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(kept.join("vocals.wav").exists() && other.exists());
    }
}
