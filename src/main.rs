#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod api;
mod catalog;
mod engine;
mod files;
mod queue;
mod store;
mod updates;

use api::Api;
use ceri::{App, AppHandle, Capabilities, Grant, MessageDialog, MessageLevel, WindowAction, WindowConfig};
use queue::{News, Queue};
use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::sync::{Arc, OnceLock};
use std::time::Duration;
use updates::Updates;

// songs dropped on the app's icon or opened with it
fn launched(args: Vec<OsString>, folder: &Path) -> Vec<PathBuf> {
    args.into_iter()
        .filter(|arg| !arg.to_string_lossy().starts_with('-'))
        .map(|arg| folder.join(arg))
        .filter(|path| path.exists())
        .collect()
}

fn offer(queue: &Queue, paths: &[PathBuf]) {
    if paths.is_empty() {
        return;
    }
    match files::collect(paths) {
        Ok(songs) => queue.offer(songs, None),
        Err(error) => queue.offer(Vec::new(), Some(error)),
    }
}

fn broadcast(queue: &Queue, app: &AppHandle) {
    loop {
        match queue.news() {
            News::State(state) => app.emit("state", state),
            News::Progress(progress) => app.emit("progress", progress),
        }
        // a download reports far more often than the page needs to draw
        std::thread::sleep(Duration::from_millis(100));
    }
}

fn start(app: &AppHandle) -> Result<Api, String> {
    let root = files::data_root();
    let queue =
        Queue::open(root.clone()).map_err(|error| format!("Could not open {}: {error}", root.display()))?;
    app.files().allow(root.join("jobs"))?;
    let folder = std::env::current_dir().unwrap_or_default();
    offer(&queue, &launched(std::env::args_os().skip(1).collect(), &folder));
    queue.start();
    let updates = Arc::new(Updates::default());
    if engine::Manifest::embedded().is_some() {
        updates.start(queue.clone());
    }
    std::thread::spawn({
        let (queue, app) = (queue.clone(), app.clone());
        move || broadcast(&queue, &app)
    });
    let app = app.clone();
    Ok(Api {
        queue,
        updates,
        quit: Box::new(move || {
            let app = app.clone();
            // the page gets its answer first
            std::thread::spawn(move || {
                std::thread::sleep(Duration::from_millis(500));
                app.exit();
            });
        }),
    })
}

fn main() -> Result<(), String> {
    // the runtime starts this program again for its page process, and a second launch ends inside
    // run, so nothing before the start hook may touch the library
    let api = Arc::new(OnceLock::<Api>::new());
    App::new()
        .identifier("split")
        .name("split")
        .version(env!("CARGO_PKG_VERSION"))
        .icon(include_bytes!("../assets/icon-1024.png"))
        .assets(ceri::embedded_assets!())
        .devtools(cfg!(debug_assertions))
        .window(WindowConfig {
            title: "split".into(),
            width: 1320,
            height: 860,
            minimum_width: 980,
            minimum_height: 640,
            background: [0x0f, 0x13, 0x17],
            decorations: false,
            visible: std::env::var_os("SPLIT_WINDOW").is_none_or(|window| window != "hidden"),
            ..WindowConfig::default()
        })
        .single_instance({
            let api = api.clone();
            move |app, args, folder| {
                offer(&api.wait().queue, &launched(args, &folder));
                if let Some(windows) = app.windows() {
                    windows.act("main", WindowAction::Focus);
                }
            }
        })
        .on_file_drop({
            let api = api.clone();
            move |_, _, paths| {
                let (api, paths) = (api.clone(), paths.to_vec());
                std::thread::spawn(move || offer(&api.wait().queue, &paths));
            }
        })
        .on_start({
            let api = api.clone();
            move |app| match start(app) {
                Ok(started) => drop(api.set(started)),
                Err(error) => {
                    let _ = MessageDialog {
                        title: "split could not start".into(),
                        text: error,
                        level: MessageLevel::Error,
                        ..MessageDialog::default()
                    }
                    .show();
                    app.exit();
                }
            }
        })
        .blocking_json_command("api", move |call| {
            api.wait().answer(&call.payload).map_err(Into::into)
        })
        .capabilities(Capabilities::new(vec![Grant {
            windows: vec!["main".into()],
            origins: vec![ceri::APP_ORIGIN.into()],
            commands: vec!["api".into(), "dialog:*".into(), "opener:*".into()],
        }]))
        .run()
}
