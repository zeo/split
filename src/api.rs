use crate::catalog;
use crate::files;
use crate::queue::{Queue, Record, Status};
use crate::updates::Updates;
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::Arc;

// the mixer's faders top out at +6 dB
const MAX_MIX_GAIN: f64 = 2.0;

pub struct Api {
    pub queue: Arc<Queue>,
    pub updates: Arc<Updates>,
    pub quit: Box<dyn Fn() + Send + Sync>,
}

#[derive(Deserialize)]
struct Call {
    method: String,
    url: String,
    #[serde(default)]
    body: Value,
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct Spec {
    task: String,
    tier: Option<String>,
    isolate: bool,
    lead_back: bool,
    mode: Option<String>,
    stems: Vec<String>,
    format: Option<String>,
    paths: Vec<PathBuf>,
    stems_of: Vec<Stem>,
}

#[derive(Deserialize)]
struct Stem {
    job: String,
    stem: String,
}

#[derive(Deserialize)]
struct Paths {
    paths: Vec<PathBuf>,
}

#[derive(Deserialize)]
struct Folder {
    folder: PathBuf,
}

#[derive(Deserialize)]
struct Destination {
    path: PathBuf,
}

#[derive(Deserialize)]
struct Mix {
    gains: BTreeMap<String, f64>,
    path: PathBuf,
}

fn read<T: serde::de::DeserializeOwned>(body: Value) -> Result<T, String> {
    serde_json::from_value(body).map_err(|error| format!("Bad request: {error}"))
}

impl Api {
    pub fn answer(&self, payload: &str) -> Result<String, String> {
        let call: Call = serde_json::from_str(payload).map_err(|error| format!("Bad request: {error}"))?;
        let parts: Vec<&str> = call.url.trim_start_matches("/api/").split('/').collect();
        self.route(&call.method, &parts, call.body)
            .map(|reply| reply.to_string())
    }

    fn route(&self, method: &str, parts: &[&str], body: Value) -> Result<Value, String> {
        let queue = &self.queue;
        Ok(match (method, parts) {
            ("GET", ["catalog"]) => self.catalog(),
            ("GET", ["system"]) => {
                let (device, fatal) = queue.device_state();
                json!({
                    "version": env!("CARGO_PKG_VERSION"),
                    "device": device,
                    "fatal": fatal,
                    "data_dir": queue.root,
                    "jobs_url": file_url(&queue.root.join("jobs")),
                    "extensions": files::EXTENSIONS,
                })
            }
            ("GET", ["state"]) => queue.snapshot(),
            ("POST", ["engine"]) => {
                queue.install_engine();
                Value::Null
            }
            ("POST", ["jobs"]) => self.submit(read(body)?)?,
            ("POST", ["warm"]) => {
                queue.warm();
                Value::Null
            }
            ("POST", ["scan"]) => json!({"paths": files::collect(&read::<Paths>(body)?.paths)?}),
            ("DELETE", ["jobs"]) => json!({"deleted": queue.clear()}),
            ("POST", ["export"]) => {
                let finished = queue.finished();
                if finished.is_empty() {
                    return Err("No finished jobs to export".into());
                }
                let folder = read::<Folder>(body)?.folder;
                let mut count = 0;
                for job in &finished {
                    count += self.export(job, &folder)?.len();
                }
                json!({"count": count})
            }
            ("POST", ["update"]) => {
                if queue.busy() {
                    return Err("Finish or cancel the queue first, then install the update".into());
                }
                let version = self.updates.install()?;
                (self.quit)();
                json!({"installing": version})
            }
            ("DELETE", ["models", "unused"]) => json!({"freed": queue.store.remove_unused()}),
            (_, ["models", model, action @ ..]) => {
                catalog::files(model).ok_or("No such model")?;
                match (method, action) {
                    ("POST", ["download"]) => queue.download(model),
                    ("POST", ["cancel"]) => queue.cancel_download(model),
                    ("DELETE", []) => queue.store.remove(model).map_err(|error| error.to_string())?,
                    _ => return Err("No such request".into()),
                }
                Value::Null
            }
            (_, ["jobs", id, action @ ..]) => {
                let job = queue.get(id).ok_or("No such job")?;
                self.job(method, action, job, body)?
            }
            _ => return Err("No such request".into()),
        })
    }

    fn catalog(&self) -> Value {
        let mut catalog = catalog::public();
        let (status, unused) = self.queue.store.inventory();
        for (model, state) in status {
            if let (Some(entry), Value::Object(state)) = (catalog["models"][model].as_object_mut(), state) {
                entry.extend(state);
            }
        }
        catalog["unused"] = unused;
        catalog
    }

    fn job(&self, method: &str, action: &[&str], job: Record, body: Value) -> Result<Value, String> {
        let queue = &self.queue;
        let id = &job.id;
        Ok(match (method, action) {
            ("GET", []) => json!(job),
            ("DELETE", []) => {
                queue.delete(id)?;
                Value::Null
            }
            ("GET", ["rate"]) => json!(self.rate(&job)),
            ("GET", ["log"]) => {
                let log =
                    fs::read(queue.folder(id).join("error.log")).map_err(|_| "This job left no error log")?;
                json!({"log": String::from_utf8_lossy(&log)})
            }
            ("POST", ["cancel"]) => {
                queue.cancel(id);
                Value::Null
            }
            ("POST", ["pause"]) => json!({"accepted": queue.pause(id, true)}),
            ("POST", ["resume"]) => json!({"accepted": queue.pause(id, false)}),
            ("POST", ["retry"]) => json!({"id": queue.retry(id)?}),
            ("POST", ["stems", stem]) => {
                let target = read::<Destination>(body)?.path;
                files::copy(&self.output(&job, stem)?, &target)
                    .map_err(|error| format!("Could not save {}: {error}", target.display()))?;
                Value::Null
            }
            ("POST", ["mixdown"]) => {
                self.mix(&job, read(body)?)?;
                Value::Null
            }
            ("POST", ["zip"]) => {
                ready(&job)?;
                let stems: Vec<Value> = job
                    .finished_stems()
                    .iter()
                    .map(|(stem, file)| {
                        json!({
                            "path": queue.folder(id).join(file),
                            "name": format!("{} - {stem}.{}", job.name, job.format),
                        })
                    })
                    .collect();
                let request = json!({"files": stems, "dest": read::<Destination>(body)?.path});
                queue.launch()?.once("zip", &request)?;
                Value::Null
            }
            ("POST", ["export"]) => json!({"files": self.export(&job, &read::<Folder>(body)?.folder)?}),
            ("POST", ["reveal"]) => {
                let folder = queue.folder(id);
                let first = job.finished_stems().first().map(|(_, file)| folder.join(file));
                ceri::opener::reveal(first.unwrap_or(folder))?;
                Value::Null
            }
            _ => return Err("No such request".into()),
        })
    }

    fn output(&self, job: &Record, stem: &str) -> Result<PathBuf, String> {
        job.outputs
            .get(stem)
            .map(|file| self.queue.folder(&job.id).join(file))
            .filter(|path| job.status == Status::Done && path.is_file())
            .ok_or_else(|| "That stem is not ready".into())
    }

    // the song's own sample rate, from the header of the copy kept to compare the stems with
    fn rate(&self, job: &Record) -> Option<u32> {
        let mut head = [0; 21];
        File::open(self.queue.folder(&job.id).join(job.original.as_ref()?))
            .and_then(|mut original| original.read_exact(&mut head))
            .ok()?;
        // the top 20 of these 24 bits
        head.starts_with(b"fLaC")
            .then(|| u32::from_be_bytes([0, head[18], head[19], head[20]]) >> 4)
    }

    // the lossless copy kept beside an mp3, so mixing or splitting it again does not add up its losses
    fn lossless(&self, job: &Record, stem: &str) -> Result<PathBuf, String> {
        let path = self.output(job, stem)?;
        let lossless = self
            .queue
            .folder(&job.id)
            .join("lossless")
            .join(path.file_name().unwrap_or_default())
            .with_extension("flac");
        Ok(if lossless.is_file() { lossless } else { path })
    }

    fn submit(&self, spec: Spec) -> Result<Value, String> {
        let template = validate(&spec)?;
        let sources = if spec.paths.is_empty() {
            Vec::new()
        } else {
            files::collect(&spec.paths)?
        };
        let stems = spec
            .stems_of
            .iter()
            .map(|item| {
                let job = self.queue.get(&item.job).ok_or("No such job")?;
                let path = self.lossless(&job, &item.stem)?;
                Ok((job, path))
            })
            .collect::<Result<Vec<_>, String>>()?;
        if sources.is_empty() && stems.is_empty() {
            return Err("Add at least one file".into());
        }
        let stem_of = |path: &Path| {
            path.file_stem()
                .unwrap_or_default()
                .to_string_lossy()
                .into_owned()
        };
        let mut records: Vec<Record> = sources
            .into_iter()
            .map(|source| Record {
                name: files::safe_name(&stem_of(&source)),
                source,
                ..template.clone()
            })
            .collect();
        let mut copies = Vec::new();
        let queued = stems
            .into_iter()
            .try_for_each(|(job, path)| {
                let copy = self.queue.keep_copy(&path)?;
                copies.push(copy.clone());
                records.push(Record {
                    name: files::safe_name(&format!("{} ({})", job.name, stem_of(&path))),
                    source: copy,
                    owns_source: true,
                    ..template.clone()
                });
                Ok(())
            })
            .and_then(|()| self.queue.add(records));
        let ids = queued.map_err(|error: std::io::Error| {
            for copy in copies {
                let _ = fs::remove_file(copy);
            }
            format!("Could not queue the songs: {error}")
        })?;
        Ok(json!({"first_id": ids[0], "count": ids.len()}))
    }

    fn mix(&self, job: &Record, mix: Mix) -> Result<(), String> {
        let mut sources = Vec::new();
        let mut gains = Vec::new();
        for (stem, gain) in &mix.gains {
            if !job.outputs.contains_key(stem) || !(0.0..=MAX_MIX_GAIN).contains(gain) {
                return Err(format!("Bad gain for {stem}"));
            }
            if *gain > 0.0 {
                sources.push(self.lossless(job, stem)?);
                gains.push(gain);
            }
        }
        if sources.is_empty() {
            return Err("Every lane is silent".into());
        }
        self.queue.launch()?.once(
            "mix",
            &json!({
                "sources": sources,
                "gains": gains,
                "format": job.format,
                "dest": mix.path,
                "work": self.queue.folder(&job.id),
            }),
        )
    }

    fn export(&self, job: &Record, folder: &Path) -> Result<Vec<PathBuf>, String> {
        ready(job)?;
        if !folder.is_dir() {
            return Err("Pick a folder that exists".into());
        }
        let source = self.queue.folder(&job.id);
        files::export_stems(&source, &job.finished_stems(), folder, &job.name, &job.format)
            .map_err(|error| format!("Could not export {}: {error}", job.name))
    }
}

fn ready(job: &Record) -> Result<(), String> {
    if job.status == Status::Done {
        Ok(())
    } else {
        Err("Stems are not ready".into())
    }
}

fn validate(spec: &Spec) -> Result<Record, String> {
    let task = catalog::task(&spec.task).ok_or_else(|| format!("Unknown task {:?}", spec.task))?;
    let tier = spec.tier.as_ref().unwrap_or(&task.default_tier);
    if !task.has_tier(tier) {
        return Err(format!("{} has no {tier:?} tier", task.label));
    }
    let isolate = spec.isolate && task.isolatable;
    let lead_back = spec.lead_back && task.splittable;
    let mode = spec.mode.as_deref().unwrap_or("balanced");
    if !catalog::modes().iter().any(|known| known == mode) {
        return Err(format!("Mode must be one of {}", catalog::modes().join(", ")));
    }
    let allowed = task.stems_for(isolate, lead_back);
    if spec.stems.iter().any(|stem| !allowed.contains(&stem.as_str())) {
        return Err(format!("Pick stems from {}", allowed.join(", ")));
    }
    let format = spec.format.as_deref().unwrap_or("wav");
    if !catalog::formats().iter().any(|known| known == format) {
        return Err(format!("Format must be one of {}", catalog::formats().join(", ")));
    }
    Ok(Record {
        task: task.id.clone(),
        tier: tier.clone(),
        isolate,
        lead_back,
        mode: Some(mode.into()),
        stems: allowed
            .into_iter()
            .filter(|stem| spec.stems.is_empty() || spec.stems.iter().any(|picked| picked == stem))
            .map(str::to_string)
            .collect(),
        format: format.into(),
        ..Record::default()
    })
}

// where the page reads a file from, in the form the runtime's file host expects
fn file_url(path: &Path) -> String {
    let path = path.to_string_lossy().replace('\\', "/");
    let parts: Vec<String> = path
        .split('/')
        .enumerate()
        .map(|(index, part)| {
            let part = if index == 0 {
                part.trim_end_matches(':')
            } else {
                part
            };
            part.bytes()
                .map(|byte| match byte {
                    b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                        char::from(byte).to_string()
                    }
                    _ => format!("%{byte:02X}"),
                })
                .collect()
        })
        .collect();
    format!("https://files.ceri.invalid/{}", parts.join("/"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn open(name: &str) -> Api {
        Api {
            queue: Queue::open(files::scratch(name)).unwrap(),
            updates: Arc::default(),
            quit: Box::new(|| ()),
        }
    }

    fn call(api: &Api, method: &str, url: &str, body: Value) -> Result<Value, String> {
        api.answer(&json!({"method": method, "url": url, "body": body}).to_string())
            .map(|reply| serde_json::from_str(&reply).unwrap())
    }

    #[test]
    fn a_job_takes_defaults_and_refuses_what_its_task_cannot_do() {
        let api = open("api-submit");
        let song = api.queue.root.join("My: song.wav".replace(':', ""));
        fs::write(&song, "audio").unwrap();
        let submit = |extra: Value| {
            let mut body = json!({"task": "vocals", "paths": [song]});
            body.as_object_mut()
                .unwrap()
                .extend(extra.as_object().unwrap().clone());
            call(&api, "POST", "/api/jobs", body)
        };
        for (extra, error) in [
            (json!({"task": "nope"}), "Unknown task"),
            (json!({"tier": "nope"}), "has no"),
            (
                json!({"mode": "nope"}),
                "Mode must be one of balanced, clear, deep",
            ),
            (json!({"stems": ["drums"]}), "Pick stems from"),
            (json!({"format": "ogg"}), "Format must be one of wav, flac, mp3"),
            (json!({"paths": []}), "Add at least one file"),
            (
                json!({"stems_of": [{"job": "gone", "stem": "vocals"}]}),
                "No such job",
            ),
        ] {
            assert!(submit(extra).unwrap_err().contains(error), "{error}");
        }
        let id = submit(json!({})).unwrap()["first_id"]
            .as_str()
            .unwrap()
            .to_string();
        let job = call(&api, "GET", &format!("/api/jobs/{id}"), Value::Null).unwrap();
        assert_eq!((&job["name"], &job["format"]), (&json!("My song"), &json!("wav")));
        assert_eq!(job["mode"], "balanced");
        assert!(!job["stems"].as_array().unwrap().is_empty());
        let refused = call(
            &api,
            "POST",
            &format!("/api/jobs/{id}/zip"),
            json!({"path": "x.zip"}),
        );
        assert_eq!(refused.unwrap_err(), "Stems are not ready");
        fs::remove_dir_all(&api.queue.root).unwrap();
    }

    #[test]
    fn a_finished_job_exports_saves_and_feeds_another_job() {
        let root = files::scratch("api-done");
        let folder = root.join("jobs/abc");
        fs::create_dir_all(folder.join("lossless")).unwrap();
        fs::write(folder.join("vocals.mp3"), "lossy").unwrap();
        fs::write(folder.join("lossless/vocals.flac"), "lossless").unwrap();
        let record = json!({
            "id": "abc", "name": "Song", "task": "vocals", "tier": "ultra", "format": "mp3",
            "created": 4e9,
            "status": "done", "stems": ["vocals"], "outputs": {"vocals": "vocals.mp3"},
            "original": "original.flac",
        });
        fs::write(folder.join("job.json"), record.to_string()).unwrap();
        let api = Api {
            queue: Queue::open(root.clone()).unwrap(),
            updates: Arc::default(),
            quit: Box::new(|| ()),
        };
        let rate = || call(&api, "GET", "/api/jobs/abc/rate", Value::Null).unwrap();
        assert_eq!(rate(), Value::Null);
        // the start of a file ffmpeg made of a 44.1 kHz stereo song
        let head = b"fLaC\0\0\0\x22\x10\0\x10\0\0\0\0\0\0\0\x0a\xc4\x43\x70";
        fs::write(folder.join("original.flac"), head).unwrap();
        assert_eq!(rate(), 44100);
        let saved = root.join("saved.mp3");
        call(&api, "POST", "/api/jobs/abc/stems/vocals", json!({"path": saved})).unwrap();
        assert_eq!(fs::read_to_string(saved).unwrap(), "lossy");
        let out = root.join("out");
        fs::create_dir(&out).unwrap();
        let exported = call(&api, "POST", "/api/export", json!({"folder": out})).unwrap();
        assert_eq!(exported["count"], 1);
        let silent = json!({"gains": {"vocals": 0.0}, "path": out.join("mix.mp3")});
        assert_eq!(
            call(&api, "POST", "/api/jobs/abc/mixdown", silent).unwrap_err(),
            "Every lane is silent"
        );
        let loud = json!({"gains": {"vocals": 2.5}, "path": out.join("mix.mp3")});
        assert_eq!(
            call(&api, "POST", "/api/jobs/abc/mixdown", loud).unwrap_err(),
            "Bad gain for vocals"
        );
        let next = json!({"task": "dereverb", "stems_of": [{"job": "abc", "stem": "vocals"}]});
        let next = call(&api, "POST", "/api/jobs", next).unwrap();
        let next = api.queue.get(next["first_id"].as_str().unwrap()).unwrap();
        assert_eq!(next.name, "Song (vocals)");
        assert_eq!(fs::read_to_string(&next.source).unwrap(), "lossless");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_file_address_escapes_everything_but_plain_characters() {
        assert_eq!(
            file_url(Path::new(r"C:\Users\a b\é#1\jobs")),
            "https://files.ceri.invalid/C/Users/a%20b/%C3%A9%231/jobs"
        );
    }
}
