# changelog

dates are release-tag dates.

## [0.6.5] - 2027-01-02

### fixes
- a finished song opens in about half the time, and leaving one no longer holds up the window
- separating without an NVIDIA GPU is faster; a chunk of the 6 stem model took 24 seconds instead of 36 on four threads
- HT Demucs and DrumSep separate a song one chunk at a time too, so no task needs more memory for a longer song
- stretches of complete silence are separated once per song instead of every time, except with HT Demucs
- stems you did not tick are no longer written to disk on the way
- memory is given back after each 4 stem song instead of growing from one to the next, for about 0.1 seconds more per song
- the engine starts in less time and with less memory
- certifi, Pillow, filelock and setuptools are updated for their advisories
- the engine changed, so this update downloads it once more. It is about 120 MB smaller, at just under 2 GB

## [0.6.4] - 2026-12-27

### fixes
- setup installs over split while it is still open: when Windows holds on to a file for a few seconds after it closes, setup tries again for up to 10 seconds instead of failing
- setup no longer downloads WebView2, which split does not use
- the engine is the one from 0.6.3, so coming from that version downloads nothing more

## [0.6.3] - 2026-12-27

### fixes
- most models now separate a song one chunk at a time, so memory no longer grows with the length of the song, and long songs that were refused for lack of memory run. Demucs and DrumSep still hold the whole song
- loading a model holds one network in memory instead of up to three, which matters for recipes with several models
- separating without an NVIDIA GPU takes less processor time
- split starts without unpacking a 1024 pixel icon first
- the engine changed, so this update downloads its 2 GB once more

## [0.6.2] - 2026-12-23

### fixes
- separating is gentler on a busy PC: the engine and its encoders run below normal priority, so other programs get the processor first
- when a game or another busy program leaves little GPU memory, split keeps to what is left, or 2 GB if that is more, instead of taking up to 2.7 GB and pushing the rest into system memory
- a song that needs more memory than is free stops with a message saying how much it needs, before any model loads
- an update that leaves the engine unchanged no longer downloads its 2.1 GB again; this one does change it, so it downloads once more
- the preview's level meters and downloads use less of the processor

## [0.6.1] - 2026-12-22

### fixes
- a finished song opens faster: stems decode more than twice as fast, and each waveform draws in 9 ms instead of 120
- songs longer than about 11 minutes, or 6 at 96 kHz, open again; they separated fine, but the preview said "The audio did not load"

## [0.6.0] - 2026-12-22

### features
- nine new tasks pull one instrument out of a song: strings, brass, woodwind, saxophone, flute, organ, synth, acoustic guitar or electric guitar in one stem, everything else in the other. Each uses its own 78 MB model from ZFTurbo's Mega 53 set, downloaded the first time you pick it
- the installer now holds only the app; the separation engine, about 2 GB, downloads on first start with progress, and picks up where it left off if it is interrupted
- Vocals Ultra and Karaoke Ultra finish sooner: the anvuew ft1 and frazer/becruily models now overlap two windows instead of four, which nearly halves their share of the time. On 49 MUSDB18-HQ songs ft1 lost 0.05 dB on its own and 0.01 dB inside the Ultra mix
- the instrumental from Vocals Ultra is about 0.15 dB cleaner on the same songs, because Deux now contributes the song minus its vocals instead of its own instrumental

### removed
- `split-cli.exe`, `split separate` and the rest of the command line, and the browser mode `split serve`

### build
- the window, queue, library, downloads and updates are a Rust app on ceri; there is no local web server any more, and Python only runs while songs are staged, queued or separating
- running from source needs Rust, and `SPLIT_ENGINE` pointing at the Python that runs the models
- a release carries the engine as `split-engine-<version>-windows-x86_64.tar.gz` in parts, and the app only installs the parts whose hashes it was built with

## [0.5.0] - 2026-12-17

### features
- the installed app now carries `split-cli.exe` beside `split.exe`, the same commands as `split` from source; `separate` will not start while the app has songs queued or running
- Mixdown, beside Zip in a session, saves one file of the stems at their current fader, mute and solo settings, in the job's format; MP3 jobs mix from their lossless copies
- separating a stem from an MP3 job again now starts from a 24-bit FLAC copy kept beside the MP3, so the second job does not inherit MP3 artifacts
- Export all finished, beside Clear finished in the queue, saves every finished job's stems to one folder; a name that is already taken gets a number, such as `Song (2) - vocals.wav`

### fixes
- an idle window no longer wakes the local server ten times a second; it now sleeps until the page asks for something
- split no longer loads the separation engine (about 490 MiB) at every launch: after the first run it remembers the device for the badge and starts the engine when you add a file, so it is ready while you pick a task. A new graphics driver, card or app version makes it check again at launch
- after two minutes with an empty queue, split releases the separation worker and its model memory. Playback stays available; the next job starts the worker again, so it may take a few extra seconds
- overlapping exports no longer overwrite each other, and a failed export cleans up that song's partial stems instead of stopping a command-line batch
- MP3 and FLAC jobs finish sooner: stems are now encoded side by side, which takes about 8 seconds off a three-minute six-stem MP3 job
- a session whose stems cannot be read says so instead of waiting on "Loading audio" forever, Cancel and Retry on the progress view report their errors, and a submit that fails partway no longer resends the songs that were already queued
- Enter on a focused button or queue row does only that, and a held or doubled Enter no longer queues the same songs twice
- turning the loop off or redrawing it during playback no longer jumps the playhead past where you were listening
- queue buttons answer the first click while a job runs; the list now updates its rows in place, and progress travels as small updates instead of the whole job list ten times a second
- the model list refreshes once when a job finishes, rather than on every update for three seconds after
- `split separate --tier` also takes the labels the app shows, in any case, such as `--tier Aggressive` for denoise, and `split models` lists them
- a stopped model download can be removed under Models, freeing the partial file it kept for resuming
- two quick Zip clicks no longer collide while the archive is built, and a model that fails to load from the command line fails that song instead of ending the run
- jobs that run on the shorter chunks a GPU memory retry left behind now say so, not only the job that ran out of memory, and the progress line switches phase as soon as the job does
- adding a large folder, uploading or exporting no longer freezes the window while the files are scanned or copied
- the original track no longer clips on loud masters when only some stems are kept; its level now counts toward the shared trim
- exporting into a folder that already holds that song's stems writes "song (2) - vocals.wav" and so on instead of overwriting them, in the app and the command line
- a batch of more than 40 songs keeps every finished job; the count limit only trims jobs left from earlier sessions when Split starts
- retrying an uploaded song gives the retry its own copy, so clearing the failed job no longer deletes the retry's input
- an unexpected error fails that one job instead of stopping the queue for the rest of the session
- closing Split mid-job marks the job as interrupted rather than crashed, and failed jobs no longer leave their intermediate files behind
- Zip and the per-stem Save button work in the desktop window, asking where to save the file
- songs whose names use letters outside the Windows code page, such as Cyrillic, separate instead of failing to read

### build
- the local API runs on Starlette directly instead of FastAPI, which drops FastAPI, pydantic and pydantic-core from the app: the HTTP process starts in well under half the time and idles about 17 MB smaller
- running from source needs Python 3.13, the version the Windows build ships
- audio-separator 0.48.0, which loads model weights without running pickled code; split still loads only the files it verified against its own catalog and never downloads mid-job

## [0.4.0] - 2026-10-23

### models
- Instrumental now defaults to Leap Xe, which scores higher than Leap instrumental on MVSEP (18.07 against 17.76 dB) and leaves less voice behind; Leap instrumental stays as the Full tier for a fuller backing track
- Karaoke Ultra, and Lead/Back on Ultra, add Gabox's Karaoke IS to the average, lifting the lead score from 10.23 to 10.43 dB on MVSEP

### features
- Vocals can split the voice into lead and back vocals, so a song comes out as lead, back and instrumental; the karaoke model runs on the isolated vocal
- denoise strength is Mild, Normal or Aggressive; Mild leaves half the noise in
- tiers that average several models can run as Balanced, Clear Cut (min spectrum, less bleed) or Deep Extraction (max spectrum, more detail); `--lead-back` and `--mode` do the same from the command line

### fixes
- mono files are read as mono on Linux, where older ffmpeg builds describe them as "1 channels"

## [0.3.0] - 2026-10-15

A rewrite. The old build could not run its band tasks once frozen, and its models were a year behind.

### models
- vocals now default to unwa's Leap Xe, with Ultra averaging Leap Xe, anvuew's ft1 and becruily's Deux
- new Instrumental task tuned for the backing track: Leap instrumental, or Leap, becruily and Fv7z averaged
- karaoke uses the anvuew BS-RoFormer model, or anvuew plus frazer/becruily averaged
- 4 and 6 stems use BS-RoFormer SW; HT Demucs stays as the fast 4-stem option
- the drum kit first pulls drums out with SW, then splits them with the 5-stem DrumSep, instead of feeding the full mix to DrumSep
- cleanup is three tasks (de-reverb, denoise, crowd) with an option to isolate the vocal first
- every weight file is pinned by URL, size and SHA-256 and downloads with resume and progress

### app
- native window with its own title bar: drag to move, snap or shake, double-click to maximize, resize from any edge
- arrangement view: one lane per stem with solo, mute, gain, a level meter and save, a time ruler, and played audio lit while the rest stays dim, all on one sample clock
- each job keeps the original mix; Original (O) switches to it for an A/B against the stems
- drag across the time ruler to loop a stretch; L turns the loop on and off
- Process on a lane sends that stem to another task, so a vocal can go straight into de-reverb
- add a whole folder at once, up to 500 files; a second launch hands its files to the running window
- queue with live progress, time left, cancel, retry, run again and clear finished
- models sheet with license, source, size and download state for every checkpoint, and a button to remove leftover files from older versions
- a failed job can copy its error, setup and log for a bug report
- light and dark themes
- checks for updates through the rot installer and installs them when you ask

### engine
- separation runs in its own process: one job at a time, cancel frees the GPU, a crash fails the job instead of the app
- stems sum back to the mix, keep the source's sample rate and channel count, and come out at 24-bit for WAV and FLAC
- when any stem would clip, every stem gets the same small trim, so none clips and they still sum to the mix
- RoFormer inference is 2.5x to 3.5x faster than float32 on an RTX 4070 Ti
- a model that runs out of GPU memory retries on shorter chunks before giving up
- jobs and downloads check free disk space first; downloads retry dropped connections and resume
- while one job runs, the next job's models download in the background
- GPUs too old for the bundled CUDA build fall back to the CPU with a note instead of failing

### command line
- `split separate` takes files or folders, `--json` prints progress for scripts

### packaging
- installs through the rot installer as signed, resumable parts, with a Start menu entry and an uninstaller
- bundles a pinned FFmpeg 9.0.2
- data lives in `%LOCALAPPDATA%\Split`; weights from older builds move there on first launch
