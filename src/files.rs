use std::collections::HashSet;
use std::ffi::OsStr;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufReader, Write};
use std::path::{Path, PathBuf};
use windows::Win32::Storage::FileSystem::GetDiskFreeSpaceExW;
use windows::core::HSTRING;

pub const EXTENSIONS: &[&str] = &[
    "mp3", "wav", "flac", "ogg", "opus", "m4a", "aac", "aif", "aiff", "wma", "mp4", "mkv", "mov", "webm",
];
const MAX_SCAN: usize = 500;

pub fn data_root() -> PathBuf {
    std::env::var_os("SPLIT_HOME").map_or_else(
        || PathBuf::from(std::env::var_os("LOCALAPPDATA").unwrap_or_default()).join("Split"),
        PathBuf::from,
    )
}

// writes beside the target first, so a full disk or a kill never leaves half a file behind
fn swap_in(path: &Path, write: impl FnOnce(&Path) -> io::Result<()>) -> io::Result<()> {
    let partial = path.with_added_extension("tmp");
    write(&partial)
        .and_then(|()| fs::rename(&partial, path))
        .inspect_err(|_| {
            let _ = fs::remove_file(&partial);
        })
}

pub fn replace(path: &Path, contents: &[u8]) -> io::Result<()> {
    swap_in(path, |partial| fs::write(partial, contents))
}

pub fn copy(source: &Path, target: &Path) -> io::Result<()> {
    swap_in(target, |partial| fs::copy(source, partial).map(drop))
}

// on windows io::copy moves a plain file 8 KB at a time
pub fn pour(source: File, target: &mut impl Write) -> io::Result<u64> {
    io::copy(&mut BufReader::with_capacity(1 << 20, source), target)
}

pub fn safe_name(name: &str) -> String {
    let spaced: String = name
        .chars()
        .map(|c| {
            if c.is_control() || r#"<>:"/\|?*"#.contains(c) {
                ' '
            } else {
                c
            }
        })
        .collect();
    let cleaned = spaced.split_whitespace().collect::<Vec<_>>().join(" ");
    let short: String = cleaned.trim_matches([' ', '.']).chars().take(120).collect();
    if short.is_empty() { "audio".into() } else { short }
}

pub fn readable_size(size: u64) -> String {
    let size = size as f64;
    if size >= 1e9 {
        format!("{:.1} GB", size / 1e9)
    } else {
        format!("{} MB", (size / 1e6).round().max(1.0))
    }
}

pub fn require_space(folder: &Path, needed: u64, purpose: &str) -> Result<(), String> {
    let mut free = 0;
    unsafe { GetDiskFreeSpaceExW(&HSTRING::from(folder), Some(&mut free), None, None) }
        .map_err(|error| format!("Could not read the free space on {}: {error}", folder.display()))?;
    if free >= needed {
        return Ok(());
    }
    let drive = folder.ancestors().last().unwrap_or(folder);
    Err(format!(
        "{purpose} needs about {} free on {}, and only {} is left",
        readable_size(needed),
        drive.display(),
        readable_size(free)
    ))
}

fn is_audio(path: &Path) -> bool {
    path.extension()
        .and_then(OsStr::to_str)
        .is_some_and(|ext| EXTENSIONS.iter().any(|known| ext.eq_ignore_ascii_case(known)))
}

// unreadable folders count as empty and linked folders are not followed, so a scan always ends
fn walk(folder: &Path, found: &mut Vec<PathBuf>) {
    for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
        let Ok(kind) = entry.file_type() else {
            continue;
        };
        let path = entry.path();
        if kind.is_dir() {
            walk(&path, found);
        } else if is_audio(&path) && path.is_file() {
            found.push(path);
        }
    }
}

// files as given plus every recording inside given folders, each once
pub fn collect(entries: &[PathBuf]) -> Result<Vec<PathBuf>, String> {
    let mut seen = HashSet::new();
    let mut files = Vec::new();
    for entry in entries {
        let mut found = Vec::new();
        if entry.is_dir() {
            walk(entry, &mut found);
            found.sort_by_key(|path| path.to_string_lossy().to_lowercase());
        } else if entry.is_file() {
            found.push(entry.clone());
        } else {
            return Err(format!("{} does not exist", entry.display()));
        }
        for path in found {
            // the page and the engine are both told about files in text
            if path.to_str().is_none() {
                return Err(format!(
                    "{} has a name with broken characters, rename it first",
                    path.display()
                ));
            }
            let resolved = fs::canonicalize(&path).unwrap_or_else(|_| path.clone());
            if seen.insert(resolved.to_string_lossy().to_lowercase()) {
                files.push(path);
            }
            if files.len() > MAX_SCAN {
                return Err(format!(
                    "That is more than {MAX_SCAN} files, add them in smaller batches"
                ));
            }
        }
    }
    Ok(files)
}

// copies a song's stems out under names nothing else uses; when any is taken the whole song moves to
// the next number, and a failure leaves none of them behind
pub fn export_stems(
    source: &Path,
    outputs: &[(&str, &str)],
    folder: &Path,
    name: &str,
    format: &str,
) -> io::Result<Vec<PathBuf>> {
    'number: for number in 1.. {
        let song = if number == 1 {
            name.to_string()
        } else {
            format!("{name} ({number})")
        };
        let mut written = Vec::new();
        let undo = |written: Vec<PathBuf>| written.iter().for_each(|path| drop(fs::remove_file(path)));
        for (stem, file) in outputs {
            let target = folder.join(format!("{song} - {stem}.{format}"));
            let mut dest = match OpenOptions::new().write(true).create_new(true).open(&target) {
                Ok(dest) => dest,
                Err(error) => {
                    undo(written);
                    if error.kind() == io::ErrorKind::AlreadyExists {
                        continue 'number;
                    }
                    return Err(error);
                }
            };
            written.push(target);
            let copied = File::open(source.join(file)).and_then(|stem| pour(stem, &mut dest));
            if let Err(error) = copied {
                drop(dest);
                undo(written);
                return Err(error);
            }
        }
        return Ok(written);
    }
    unreachable!()
}

#[cfg(test)]
pub fn scratch(name: &str) -> PathBuf {
    let folder = std::env::temp_dir().join(format!("split-{name}-{}", std::process::id()));
    let _ = fs::remove_dir_all(&folder);
    fs::create_dir_all(&folder).unwrap();
    folder
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_are_safe_for_a_file() {
        assert_eq!(safe_name("a/b:  c?."), "a b c");
        assert_eq!(safe_name(" ... "), "audio");
        assert_eq!(safe_name(&"x".repeat(300)).len(), 120);
    }

    #[test]
    fn a_failed_copy_leaves_the_old_file() {
        let root = scratch("copy");
        let (source, target) = (root.join("new"), root.join("song.wav"));
        fs::write(&target, "old").unwrap();
        assert!(copy(&source, &target).is_err());
        assert_eq!(fs::read(&target).unwrap(), b"old");
        fs::write(&source, "new").unwrap();
        copy(&source, &target).unwrap();
        assert_eq!(fs::read(&target).unwrap(), b"new");
        assert_eq!(fs::read_dir(&root).unwrap().count(), 2);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_name_that_is_not_text_is_refused() {
        use std::os::windows::ffi::OsStringExt;
        let root = scratch("surrogate");
        let name = std::ffi::OsString::from_wide(&[0xd800, 0x2e, 0x77, 0x61, 0x76]);
        fs::write(root.join(name), "").unwrap();
        assert!(
            collect(std::slice::from_ref(&root))
                .unwrap_err()
                .contains("rename it")
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn sizes_read_as_people_write_them() {
        assert_eq!(readable_size(1), "1 MB");
        assert_eq!(readable_size(1_480_000_000), "1.5 GB");
    }

    #[test]
    fn folders_are_scanned_once_in_order() {
        let root = scratch("scan");
        fs::create_dir(root.join("b")).unwrap();
        for file in ["b/two.MP3", "a.wav", "notes.txt"] {
            fs::write(root.join(file), "x").unwrap();
        }
        let found = collect(&[root.join("b/two.MP3"), root.clone()]).unwrap();
        assert_eq!(found, [root.join("b/two.MP3"), root.join("a.wav")]);
        assert!(
            collect(&[root.join("gone.wav")])
                .unwrap_err()
                .ends_with("does not exist")
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_taken_name_renumbers_the_whole_song() {
        let root = scratch("export");
        for (file, text) in [
            ("v.wav", "voice"),
            ("i.wav", "band"),
            ("Song - instrumental.wav", "mine"),
        ] {
            fs::write(root.join(file), text).unwrap();
        }
        let outputs = [("vocals", "v.wav"), ("instrumental", "i.wav")];
        let written = export_stems(&root, &outputs, &root, "Song", "wav").unwrap();
        assert_eq!(written[0], root.join("Song (2) - vocals.wav"));
        assert_eq!(
            fs::read_to_string(root.join("Song - instrumental.wav")).unwrap(),
            "mine"
        );
        assert!(!root.join("Song - vocals.wav").exists());
        let broken = [("vocals", "v.wav"), ("instrumental", "gone.wav")];
        assert!(export_stems(&root, &broken, &root, "Other", "wav").is_err());
        assert!(!root.join("Other - vocals.wav").exists());
        fs::remove_dir_all(root).unwrap();
    }
}
