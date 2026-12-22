# Changelog

## v0.69.2

- Crash right after start ("backend offline — reconnecting…"): the window asked for the audio device list twice at the
  same time, and PortAudio crashes the process when one thread shuts it down while another starts it. All PortAudio
  calls now take turns.

## v0.69.1

- Started from source (`run.bat`), closing the black console window killed the app and any running recording
  ("backend offline — reconnecting…"). The app now runs without a console; the window closes by itself.
- Start, normal exit and errors are written to `data/logs/classscribe.log`, native crashes to `data/logs/crash.log`.

## v0.69

**Fixes**
- Uploaded m4a/mp3/mp4 files failed to transcribe on PCs without ffmpeg once PyAV 19 was installed
  (faster-whisper 1.2's decoder passes an option PyAV 19 removed). Files are now decoded with PyAV directly.
- Numbers are no longer cut down by the clean-up rules: `10000人` stayed `100人`, `1,000,000円` became `1,000円`,
  `0.0001` became `001`, `二三年前` became `23年前`. Real decoder loops and stutters are still removed.
- English doubles that are correct (`that that`, `had had`) are kept; `50 円` / `第 3 章` lose the stray space.
- Audio ring buffer stored audio in the wrong place after a very long block (e.g. silence inserted after sleep).
- Crash recovery restores the polished (Whisper) version of a sentence instead of the first draft.
- Editing a custom glossary term without changing the number of terms now takes effect immediately.
- A second double-click on ClassScribe.exe focused the Explorer window of the `ClassScribe-win64` folder instead of
  the app; it now asks the running instance to show its window (also when it runs on another port).

**Security**
- Other web pages can no longer read the live transcript over the WebSocket or stop/control the recorder (Origin
  and Host checks, DNS-rebinding protection).
- LAN mode (`run.bat web`, Docker) requires an access code for other devices; `launcher.py --mode web` now binds
  to `127.0.0.1` unless `--host 0.0.0.0` is given. `/api/health` no longer exposes session information.
- Model downloads are verified against the SHA-256 that Hugging Face publishes (X-Linked-Etag).

**Reliability**
- Recording reconnects automatically when the device disappears or stops delivering audio, and follows the Windows
  default device (headphones plugged in during a Zoom lecture) when no specific device was chosen. The timeline keeps
  running through an outage.
- Live recording is refused while a file is being transcribed (it used to stall Whisper polishing until the file
  was done).
- Whisper polishing on strong CPUs is now judged by its real speed on real sentences instead of a start-up benchmark
  on random noise.

**Storage and performance**
- Finished recordings are compressed to Opus 32 kbit/s (≈ 1/8 of WAV); continuing a note unpacks it first. Settings →
  Audio shows the space used and can compress earlier recordings. FLAC is used if Opus is unavailable.
- The recorder no longer reads every sentence of the lecture from the database several times a second.
- File transcription keeps one copy of the audio in memory instead of two; uploads are saved without blocking the server.
- Deleting a note removes all of its audio files (compressed, uploaded source, leftovers).

**New**
- Sidebar search looks through the transcripts of all notes, shows the matching sentence and opens the note filtered to it.
- `tests/` (pytest, incl. end-to-end tests with the real SenseVoice model), GitHub Actions for tests and Windows releases,
  `tools/eval_cer.py` to measure the character error rate on your own corrected lecture.
- `LICENSE` (MIT) and `THIRD_PARTY_NOTICES.md` (SenseVoice FunASR model license text bundled in the release).
