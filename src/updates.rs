use crate::engine::NO_WINDOW;
use crate::queue::Queue;
use serde_json::{Value, json};
use std::cmp::Ordering;
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::Duration;

const CHECK_EVERY: Duration = Duration::from_secs(6 * 3600);
const CREATE_NEW_CONSOLE: u32 = 0x10;
const INVALID: &str = "The rot installer returned an invalid Split release response";

struct Release {
    version: String,
    notes: String,
    root: PathBuf,
    installer: PathBuf,
}

#[derive(Default)]
pub struct Updates {
    ready: Mutex<Option<Release>>,
}

pub fn nothing() -> Value {
    json!({"available": false, "version": null, "notes": "", "error": null})
}

impl Updates {
    pub fn start(self: &Arc<Self>, queue: Arc<Queue>) {
        let updates = self.clone();
        std::thread::spawn(move || {
            loop {
                queue.set_update(updates.refresh());
                std::thread::sleep(CHECK_EVERY);
            }
        });
    }

    fn refresh(&self) -> Value {
        let found = check(&installers()).and_then(|release| {
            let available = newer(&release.version, env!("CARGO_PKG_VERSION")).ok_or(INVALID)?;
            Ok((available, release))
        });
        let (state, release) = match found {
            Ok((available, release)) => (
                json!({
                    "available": available,
                    "version": release.version,
                    "notes": release.notes,
                    "error": null,
                }),
                available.then_some(release),
            ),
            Err(error) => (
                json!({"available": false, "version": null, "notes": "", "error": error}),
                None,
            ),
        };
        *self.ready.lock().unwrap_or_else(PoisonError::into_inner) = release;
        state
    }

    // the installer waits for this process to exit, then opens split again
    pub fn install(&self) -> Result<String, String> {
        let ready = self.ready.lock().unwrap_or_else(PoisonError::into_inner);
        let release = ready.as_ref().ok_or("There is no update to install")?;
        // a console of its own shows the download; a failure stays on screen until a key is pressed
        let script = format!(
            r#"/s /c "title Updating Split & "{}" update split --wait-pid {} && start "" "{}" || pause""#,
            release.installer.display(),
            std::process::id(),
            release.root.join("split.exe").display(),
        );
        Command::new("cmd.exe")
            .raw_arg(script)
            .creation_flags(CREATE_NEW_CONSOLE)
            .spawn()
            .map_err(|error| format!("Could not start the installer: {error}"))?;
        Ok(release.version.clone())
    }
}

fn installers() -> Vec<PathBuf> {
    const NAME: &str = "rot-installer.exe";
    let mut candidates = Vec::new();
    if let Ok(exe) = std::env::current_exe()
        && let Some(folder) = exe.parent()
    {
        candidates.extend([folder.join(NAME), folder.join("installer").join(NAME)]);
    }
    if let Some(root) = std::env::var_os("PROGRAMFILES") {
        candidates.push(PathBuf::from(root).join(r"rot\installer").join(NAME));
    }
    if let Some(root) = std::env::var_os("LOCALAPPDATA") {
        candidates.push(PathBuf::from(root).join(r"Programs\rot-installer").join(NAME));
    }
    candidates.retain(|candidate| candidate.is_file());
    candidates
}

fn ask(installer: &Path, question: &str) -> Result<Output, String> {
    Command::new(installer)
        .args([question, "split", "--json"])
        .creation_flags(NO_WINDOW)
        .output()
        .map_err(|error| error.to_string())
}

fn install_root(status: &Output) -> Option<PathBuf> {
    if !status.status.success() {
        return None;
    }
    let receipts: Vec<Value> = serde_json::from_slice(&status.stdout).ok()?;
    receipts
        .iter()
        .filter_map(|receipt| receipt["install_root"].as_str())
        .find(|root| !root.trim().is_empty())
        .map(PathBuf::from)
}

fn check(candidates: &[PathBuf]) -> Result<Release, String> {
    if candidates.is_empty() {
        return Err("The rot installer is not on this computer".into());
    }
    // an older shared installer may not know split yet while a per-user one owns the install
    let (installer, root) = candidates
        .iter()
        .find_map(|installer| Some((installer, install_root(&ask(installer, "status").ok()?)?)))
        .ok_or("This copy of Split was not installed by the rot installer")?;
    let answer = ask(installer, "check")?;
    if !answer.status.success() {
        let reason = String::from_utf8_lossy(&answer.stderr);
        let reason = reason.trim().lines().last().unwrap_or("the update check failed");
        return Err(reason.into());
    }
    let release: Value = serde_json::from_slice(&answer.stdout).map_err(|_| INVALID)?;
    let version = release["version"]
        .as_str()
        .filter(|version| !version.trim().is_empty())
        .ok_or(INVALID)?;
    Ok(Release {
        version: version.into(),
        notes: release["notes"].as_str().unwrap_or_default().into(),
        root,
        installer: installer.clone(),
    })
}

fn newer(candidate: &str, current: &str) -> Option<bool> {
    fn parts(version: &str) -> Option<(Vec<u64>, &str)> {
        let version = version.split('+').next()?;
        let (core, pre) = version.split_once('-').unwrap_or((version, ""));
        let core = core
            .split('.')
            .map(|part| part.parse().ok())
            .collect::<Option<_>>()?;
        Some((core, pre))
    }
    let (core, pre) = parts(candidate)?;
    let (current_core, current_pre) = parts(current)?;
    // a release sorts above its own pre-releases
    let order = core
        .cmp(&current_core)
        .then(pre.is_empty().cmp(&current_pre.is_empty()))
        .then(pre.cmp(current_pre));
    Some(order == Ordering::Greater)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn versions_compare_by_number_and_a_release_beats_its_pre_releases() {
        for (candidate, current) in [
            ("0.3.1", "0.3.0"),
            ("0.10.0", "0.9.9"),
            ("0.4.0", "0.4.0-rc.1"),
            ("0.4.0-rc.1", "0.3.0"),
        ] {
            assert_eq!(newer(candidate, current), Some(true), "{candidate} {current}");
            assert_eq!(newer(current, candidate), Some(false), "{current} {candidate}");
        }
        assert_eq!(newer("0.4.0+build", "0.4.0"), Some(false));
        assert_eq!(newer("latest", "0.4.0"), None);
    }
}
