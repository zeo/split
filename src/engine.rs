use crate::catalog::WeightFile;
use crate::files;
use crate::store::{self, Failure};
use serde::Deserialize;
use serde_json::{Value, json};
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{Receiver, channel};
use std::time::{Duration, Instant};
use windows::Win32::Foundation::HANDLE;
use windows::Win32::System::JobObjects::*;

pub const NO_WINDOW: u32 = 0x0800_0000;
// the encoders the engine starts inherit it
const BELOW_NORMAL_PRIORITY: u32 = 0x4000;
const LOG_LIMIT: u64 = 5 << 20;

// the release build compiles in where its engine is and what it must hash to, so the signature on the
// app covers the engine too
#[derive(Deserialize)]
pub struct Manifest {
    pub version: String,
    unpacked: u64,
    parts: Vec<WeightFile>,
}

impl Manifest {
    pub fn embedded() -> Option<Self> {
        option_env!("SPLIT_ENGINE_MANIFEST")
            .map(|text| serde_json::from_str(text).expect("the engine manifest is valid"))
    }

    pub fn size(&self) -> u64 {
        self.parts.iter().map(|part| part.size).sum()
    }

    fn home(&self, root: &Path) -> PathBuf {
        root.join("engine").join(&self.version)
    }

    pub fn installed(&self, root: &Path) -> Option<PathBuf> {
        Some(self.home(root).join("split-engine.exe")).filter(|exe| exe.is_file())
    }

    // downloads the parts, unpacks them beside the final folder and only then gives it its name
    pub fn install(
        &self,
        root: &Path,
        progress: &mut dyn FnMut(u64, u64) -> bool,
    ) -> Result<PathBuf, Failure> {
        let engines = root.join("engine");
        let parts = engines.join(format!("{}.parts", self.version));
        let unpacking = engines.join(format!("{}.unpacking", self.version));
        fs::create_dir_all(&parts)?;
        // what an interrupted unpack left takes room the check below needs
        if unpacking.exists() {
            fs::remove_dir_all(&unpacking)?;
        }
        let total = self.size();
        let held: u64 = fs::read_dir(&parts)?
            .flatten()
            .filter_map(|entry| entry.metadata().ok())
            .map(|meta| meta.len())
            .sum();
        files::require_space(
            root,
            total.saturating_sub(held) + self.unpacked,
            "Setting up the engine",
        )
        .map_err(Failure::Disk)?;
        let mut done = 0;
        for part in &self.parts {
            let target = parts.join(&part.name);
            // a finished part only has its name because its hash matched
            if !target.is_file() {
                store::download(part, &target, &mut |written| progress(done + written, total))?;
            }
            done += part.size;
        }
        fs::create_dir_all(&unpacking)?;
        self.unpack(&parts, &unpacking)?;
        let home = self.home(root);
        if home.exists() {
            fs::remove_dir_all(&home)?;
        }
        fs::rename(&unpacking, &home)?;
        self.tidy(root);
        self.installed(root)
            .ok_or_else(|| Failure::Damaged("The engine is incomplete, try again".into()))
    }

    // engines from earlier versions and finished downloads only waste space
    pub fn tidy(&self, root: &Path) {
        let home = self.home(root);
        for entry in fs::read_dir(root.join("engine")).into_iter().flatten().flatten() {
            if entry.path() != home {
                let _ = fs::remove_dir_all(entry.path());
            }
        }
    }

    fn unpack(&self, parts: &Path, dest: &Path) -> Result<(), Failure> {
        let tar = PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_default()).join("System32\\tar.exe");
        let mut child = Command::new(tar)
            .args(["-xzf", "-", "-C"])
            .arg(dest)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .creation_flags(NO_WINDOW)
            .spawn()?;
        let mut stdin = child.stdin.take().expect("tar was started with a pipe");
        let mut stderr = child.stderr.take().expect("tar was started with a pipe");
        // a tar with much to complain about would otherwise wait for a reader while we wait for it
        let complaints = std::thread::spawn(move || {
            let mut text = Vec::new();
            let _ = stderr.read_to_end(&mut text);
            text
        });
        let copied = self
            .parts
            .iter()
            .try_for_each(|part| io::copy(&mut File::open(parts.join(&part.name))?, &mut stdin).map(drop));
        drop(stdin);
        let status = child.wait()?;
        let complaints = complaints.join().unwrap_or_default();
        if !status.success() {
            let reason = String::from_utf8_lossy(&complaints);
            let reason = reason.lines().last().unwrap_or("no reason given").to_string();
            return Err(Failure::Disk(format!("Could not unpack the engine: {reason}")));
        }
        Ok(copied?)
    }
}

// how to start the engine: the installed one, or any Python that has split when developing
#[derive(Clone)]
pub struct Launch {
    program: PathBuf,
    root: PathBuf,
}

impl Launch {
    pub fn new(program: PathBuf, root: &Path) -> Self {
        Self {
            program,
            root: root.to_path_buf(),
        }
    }

    fn command(&self) -> io::Result<Command> {
        let logs = self.root.join("logs");
        fs::create_dir_all(&logs)?;
        let log = logs.join("worker.log");
        if fs::metadata(&log).is_ok_and(|meta| meta.len() > LOG_LIMIT) {
            let _ = fs::remove_file(&log);
        }
        let mut command = Command::new(&self.program);
        if self
            .program
            .file_stem()
            .is_some_and(|stem| stem.eq_ignore_ascii_case("python"))
        {
            command.args(["-m", "split.worker"]);
        }
        command
            .env("SPLIT_HOME", &self.root)
            .env("PYTHONIOENCODING", "utf-8")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(OpenOptions::new().create(true).append(true).open(log)?)
            .creation_flags(NO_WINDOW | BELOW_NORMAL_PRIORITY);
        Ok(command)
    }

    pub fn worker(&self) -> io::Result<Worker> {
        let mut child = self.command()?.spawn()?;
        // without it only a cancel during encoding leaves something behind
        let group = Group::around(&child).ok();
        let stdin = child.stdin.take().expect("the engine was started with a pipe");
        let stdout = child.stdout.take().expect("the engine was started with a pipe");
        let (sender, replies) = channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines() {
                let Ok(line) = line else { return };
                if let Ok(reply) = serde_json::from_str(&line)
                    && sender.send(reply).is_err()
                {
                    return;
                }
            }
        });
        Ok(Worker {
            child,
            group,
            stdin,
            replies,
        })
    }

    // answers one request in a process of its own, away from the one holding the models
    pub fn once(&self, mode: &str, request: &Value) -> Result<(), String> {
        let unavailable = |error: io::Error| format!("Could not start the engine: {error}");
        let mut child = self
            .command()
            .and_then(|mut command| command.arg(mode).spawn())
            .map_err(unavailable)?;
        let mut stdin = child.stdin.take().expect("the engine was started with a pipe");
        // a process that died early says why below
        let _ = writeln!(stdin, "{request}");
        let output = child.wait_with_output().map_err(unavailable)?;
        let reply: Value = serde_json::from_slice(&output.stdout)
            .map_err(|_| "The engine stopped unexpectedly, try again".to_string())?;
        match reply["message"].as_str() {
            Some(message) => Err(message.to_string()),
            None => Ok(()),
        }
    }
}

pub struct Worker {
    child: Child,
    // the encoders the engine starts, which would outlive it and hold a cancelled job's files
    group: Option<Group>,
    stdin: ChildStdin,
    // disconnects once the process is gone and everything it said was read
    pub replies: Receiver<Value>,
}

impl Worker {
    pub fn send(&mut self, request: &Value) -> io::Result<()> {
        writeln!(self.stdin, "{request}")
    }
}

impl Drop for Worker {
    fn drop(&mut self) {
        let _ = self.child.kill();
        if let Some(group) = &self.group {
            group.stop();
        }
        let _ = self.child.wait();
    }
}

struct Group(OwnedHandle);

impl Group {
    // closing the handle, by a crash of the app too, ends every process in the group
    fn around(child: &Child) -> windows::core::Result<Self> {
        let limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION {
            BasicLimitInformation: JOBOBJECT_BASIC_LIMIT_INFORMATION {
                LimitFlags: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
                ..Default::default()
            },
            ..Default::default()
        };
        unsafe {
            let group = Self(OwnedHandle::from_raw_handle(CreateJobObjectW(None, None)?.0));
            SetInformationJobObject(
                group.handle(),
                JobObjectExtendedLimitInformation,
                (&raw const limits).cast(),
                size_of_val(&limits) as u32,
            )?;
            AssignProcessToJobObject(group.handle(), HANDLE(child.as_raw_handle()))?;
            Ok(group)
        }
    }

    fn handle(&self) -> HANDLE {
        HANDLE(self.0.as_raw_handle())
    }

    fn running(&self) -> u32 {
        let mut usage = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION::default();
        let asked = unsafe {
            QueryInformationJobObject(
                Some(self.handle()),
                JobObjectBasicAccountingInformation,
                (&raw mut usage).cast(),
                size_of_val(&usage) as u32,
                None,
            )
        };
        asked.map_or(0, |()| usage.ActiveProcesses)
    }

    // waits a moment for them to be gone, since they hold files of the job being cleaned up
    fn stop(&self) {
        let _ = unsafe { TerminateJobObject(self.handle(), 1) };
        let deadline = Instant::now() + Duration::from_secs(2);
        while self.running() > 0 && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
    }
}

// what the engine said about the device last time, with everything that could change the answer
pub struct Device {
    file: PathBuf,
    key: String,
}

impl Device {
    pub fn new(root: &Path, engine: &str) -> Self {
        let variable = |name| format!("{name}={}", std::env::var(name).unwrap_or_default());
        let mut parts = vec![
            engine.to_string(),
            variable("SPLIT_DEVICE"),
            variable("CUDA_VISIBLE_DEVICES"),
        ];
        parts.extend(adapters());
        Self {
            file: root.join("device.json"),
            key: parts.join("\n"),
        }
    }

    pub fn known(&self) -> Option<Value> {
        if std::env::var("SPLIT_DEVICE").is_ok_and(|device| device == "cpu") {
            return Some(json!({"kind": "cpu", "name": "CPU", "memory": 0, "note": ""}));
        }
        let mut saved: Value = serde_json::from_slice(&fs::read(&self.file).ok()?).ok()?;
        (saved["key"] == self.key.as_str() && saved["device"].is_object()).then(|| saved["device"].take())
    }

    // a failed write only means the engine starts early next time
    pub fn remember(&self, device: &Value) {
        if self.known().as_ref() != Some(device) {
            let record = json!({"key": self.key, "device": device}).to_string();
            let _ = files::replace(&self.file, record.as_bytes());
        }
    }
}

fn adapters() -> Vec<String> {
    const DISPLAY: &str = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}";
    let mut found: Vec<String> = (0..32)
        .filter_map(|index| {
            let key = format!("{DISPLAY}\\{index:04}");
            Some(format!(
                "{} {}",
                registry_text(&key, "DriverDesc")?,
                registry_text(&key, "DriverVersion")?
            ))
        })
        .collect();
    found.sort();
    found
}

fn registry_text(key: &str, value: &str) -> Option<String> {
    use windows::Win32::System::Registry::{HKEY_LOCAL_MACHINE, RRF_RT_REG_SZ, RegGetValueW};
    use windows::core::HSTRING;
    let mut text = [0u16; 256];
    let mut size = size_of_val(&text) as u32;
    unsafe {
        RegGetValueW(
            HKEY_LOCAL_MACHINE,
            &HSTRING::from(key),
            &HSTRING::from(value),
            RRF_RT_REG_SZ,
            None,
            Some(text.as_mut_ptr().cast()),
            Some(&mut size),
        )
    }
    .ok()
    .ok()?;
    let length = text.iter().position(|unit| *unit == 0)?;
    Some(String::from_utf16_lossy(&text[..length]))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_device_is_only_known_while_nothing_changed() {
        let root = files::scratch("device");
        let device = json!({"kind": "cuda", "name": "Card"});
        Device::new(&root, "1").remember(&device);
        assert_eq!(Device::new(&root, "1").known(), Some(device));
        assert_eq!(Device::new(&root, "2").known(), None);
        assert!(!adapters().is_empty());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn the_committed_engine_is_one_a_build_can_reuse() {
        let engine: Manifest = serde_json::from_str(include_str!("../packaging/engine.json")).unwrap();
        assert!(engine.size() > 0 && engine.unpacked > 0);
        for part in &engine.parts {
            assert!(part.url.ends_with(&format!("/v{}/{}", engine.version, part.name)));
            assert_eq!(part.sha256.len(), 64);
        }
    }

    #[test]
    fn an_engine_split_in_parts_unpacks_and_replaces_the_old_one() {
        let root = files::scratch("install");
        let source = root.join("source");
        fs::create_dir_all(&source).unwrap();
        fs::write(source.join("split-engine.exe"), "engine").unwrap();
        let archive = root.join("engine.tar.gz");
        let tar = r"C:\Windows\System32\tar.exe";
        let packed = Command::new(tar)
            .args(["-czf"])
            .arg(&archive)
            .arg("-C")
            .arg(&source)
            .arg(".")
            .status();
        assert!(packed.unwrap().success());
        let bytes = fs::read(&archive).unwrap();
        let parts = root.join("engine/2.parts");
        fs::create_dir_all(&parts).unwrap();
        fs::create_dir_all(root.join("engine/1")).unwrap();
        let (first, second) = bytes.split_at(bytes.len() / 2);
        let part = |name: &str, bytes: &[u8]| {
            fs::write(parts.join(name), bytes).unwrap();
            WeightFile {
                name: name.into(),
                url: String::new(),
                size: bytes.len() as u64,
                sha256: String::new(),
            }
        };
        let manifest = Manifest {
            version: "2".into(),
            unpacked: 6,
            parts: vec![part("a", first), part("b", second)],
        };
        assert!(manifest.installed(&root).is_none());
        let exe = manifest.install(&root, &mut |_, _| true).unwrap();
        assert_eq!(fs::read_to_string(exe).unwrap(), "engine");
        assert_eq!(fs::read_dir(root.join("engine")).unwrap().count(), 1);
        fs::remove_dir_all(root).unwrap();
    }
}
