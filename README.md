# HushNote

**Privacy-first meeting transcription and voice-to-text tool for Linux**

HushNote is a local-only, offline-capable voice transcription and meeting summarization tool. By default all processing happens on your machine using local AI models — no cloud services, no data sharing. Audio never leaves your machine. If you opt in to the Claude summarizer, only the transcript text is sent.

> **This is a fork** of [peteonrails/hushnote](https://github.com/peteonrails/hushnote) (MIT). It adds an optional Claude summarizer with a review pass, a call watcher that offers to record Meet/Zoom/Teams calls, and a login service for it. Everything is opt-in; with no extra configuration it behaves like upstream.

## Features

- **🎙️ Audio Recording**: Capture system audio, microphone, or both simultaneously via PulseAudio/PipeWire
- **📝 Speech-to-Text Transcription**: Convert audio to text using faster-whisper (offline, GPU-accelerated, auto language detection)
- **✂️ Silent Tail Trimming**: Automatically detects and removes silent tails from recordings (e.g. when you forget to stop recording) using binary search — fast regardless of file length
- **👥 Speaker Diarization**: Identify who spoke when with interactive speaker labeling
- **🤖 AI Summarization**: Generate structured meeting notes using Ollama — summary, discussion points, decisions, and action items (only when genuinely present)
- **🧠 Claude Summarizer (optional)**: Draft with timestamp citations, a review pass that drops banter and unsupported points, then a last check against your own notes
- **📞 Call Watcher (optional)**: Notices Zoom, Teams, Slack huddles and Google Meet calls and asks before recording; runs as a login service
- **📋 Status & Catchup**: See which recordings are pending, partially processed, or complete; automatically process any that got missed
- **🔗 Post-Summary Hook**: Run any script after summarization completes — upload to Outline, Notion, a webhook, or anything else
- **🔒 Private by default**: All processing happens locally — no internet required after setup (the Claude summarizer is opt-in and sends text only)
- **⚡ GPU Acceleration**: AMD ROCm and NVIDIA CUDA supported, with automatic CPU fallback

## Installation

### System Requirements

- Linux (tested on CachyOS/Arch)
- Python 3.10+
- ffmpeg
- PulseAudio or PipeWire
- Ollama (for local summarization), or the Claude Code CLI for the Claude summarizer
- Optional: GPU with ROCm or CUDA (CPU-only works, just slower)
- For the call watcher: `pactl`, `notify-send` (libnotify-bin), and `wmctrl` for browser calls on X11

### Quick Install

```bash
git clone https://github.com/rehan-indiamart/hushnote.git   # or the upstream peteonrails/hushnote
cd hushnote

# Create a virtual environment
python -m venv venv

# Install core dependencies
./venv/bin/pip install -e .

# Install with speaker diarization support
./venv/bin/pip install -e '.[diarize]'

# For GPU-accelerated PyTorch (CUDA):
./venv/bin/pip install torch --index-url https://download.pytorch.org/whl/cu121

# Install and start Ollama
curl -fsSL https://ollama.com/install.sh | sh
ollama pull llama3.1:8b

# Test installation
./hushnote --help

# Optional: run `hushnote` from anywhere (the script resolves symlinks)
ln -s "$PWD/hushnote" ~/.local/bin/hushnote
```

Run the tests with `python3 -m unittest discover -s tests`.

**Arch/CachyOS system dependencies:**
```bash
yay -S ffmpeg pipewire-pulse python   # PipeWire
# or
yay -S ffmpeg pulseaudio-utils python  # PulseAudio
```

## Configuration

Copy `.hushnoterc.example` to `.hushnoterc` and edit to your needs:

```bash
cp .hushnoterc.example .hushnoterc
```

`.hushnoterc` is sourced at startup and ignored by git. The example file documents every available option with defaults and comments, including audio backend, Whisper model, Ollama model, silent tail trimming thresholds, and the post-summary hook.

### Whisper Models

| Model | Size | Speed | Use Case |
|-------|------|-------|----------|
| `tiny` | 75 MB | ~10-20x realtime | Testing |
| `base` | 150 MB | ~5-10x realtime | Balanced (default) |
| `small` | 500 MB | ~2-5x realtime | Better accuracy |
| `medium` | 1.5 GB | ~1-2x realtime | Professional |
| `large-v3` | 3 GB | ~0.5-1x realtime | Maximum accuracy |

Models download automatically on first use (to `HF_HOME` if set, otherwise `~/.cache/huggingface`). Language is auto-detected by default.

**CPU-only machines:** the default beam size of 5 is slow without a GPU. Set `WHISPER_BEAM_SIZE=1` or `2` for a large speed-up at a small cost in accuracy, and `WHISPER_VAD=1` to skip silence. For example, a 4-core laptop works well with the `small` model, `WHISPER_BEAM_SIZE=2` and `WHISPER_VAD=1`.

## Usage

```
Commands:
    record              Start recording (stop with Ctrl+C)
    transcribe FILE     Transcribe an audio file
    summarize FILE      Summarize a transcription
    trim FILE           Detect and remove silent tail from an audio file
    diarize FILE        Identify speakers in an audio file
    label FILE          Label speakers interactively
    apply-labels FILE   Apply labels to create final transcript
    compress FILE       Compress WAV to MP3
    full                Complete workflow: record, compress, trim, transcribe, summarize
    process FILE        Process an existing recording (compress, trim, transcribe, summarize)
    process-last        Process the most recent recording
    list                List all recordings
    status              Show status of all recordings
    catchup             Process any unfinished recordings and run post-summary hook

Options:
    -d, --duration SEC      Recording duration (default: manual stop with Ctrl+C)
    -m, --model MODEL       Whisper model (tiny|base|small|medium|large-v3)
    -l, --language LANG     Language code, e.g. nl, en (default: auto-detect)
    -o, --ollama MODEL      Ollama model for summarization
    -f, --format FMT        Output format (txt|json|srt|vtt|md)
    -s, --speakers NUM      Number of speakers (for diarization)
    -t, --title TITLE       Meeting title (prompted if not provided)
    --diarize               Enable speaker diarization in full workflow
    --no-trim               Skip silent tail trimming
    --keep-untrimmed        Keep full MP3 alongside trimmed version (default: delete)
    --keep-trimmed          Keep trimmed MP3 after transcription (default: keep)
    --timeout SECS          Kill processing after SECS seconds (default: 7200)
```

### Common workflows

```bash
# Record a meeting, stop with Ctrl+C — automatically compresses, trims, transcribes, summarizes
./hushnote full

# Check status of all recordings
./hushnote status

# Process any recordings that were interrupted or missed
./hushnote catchup

# Process a recording you already have
./hushnote process recordings/meeting.wav

# Trim a recording manually (remove silent tail)
./hushnote trim recordings/meeting.mp3
```

See [DIARIZATION.md](DIARIZATION.md) for the full speaker diarization guide.

## Pipeline

The full recording workflow:

```
record → WAV
       → compress to MP3, delete WAV
       → trim silent tail → meeting_trimmed.mp3
       → transcribe trimmed MP3 → meeting.txt
       → summarize → meeting_summary.md
       → run POST_SUMMARY_HOOK (if set)
       → delete untrimmed MP3 (keep with --keep-untrimmed)
```

### Recordings on another drive

If `RECORDINGS_DIR` is on a drive that is not mounted when a meeting starts (a reboot does this), set
`RECORDINGS_MOUNT=/dev/disk/by-label/data` (or the device path) and `hushnote` mounts it with `udisksctl`, which
needs no sudo. If it still cannot write there, it saves to `~/.local/share/hushnote/recordings`, logs a warning and
shows a notification, so the meeting is never lost. The same check covers Whisper's model cache (`HF_HOME`).

### Hindi-English (Hinglish) meetings

Settings measured on real recordings of mixed Hindi and English meetings (Whisper `small`, CPU):

```
WHISPER_LANGUAGE=en                  # not hi: see below
WHISPER_PROMPT=hinglish              # Latin-script sample: Hindi comes out in Latin letters, English stays English
WHISPER_PROMPT_EXTRA="IndiaMART, LMS, PNS"   # your own names and terms, spelled the way you want them
```

- **Forcing `hi` is a trap.** With `small` it drifted into Devanagari garble after about ten minutes, and with the prompt
  it sometimes echoed the prompt and dropped the speech altogether (a 39 minute English-heavy call came out as 1,500
  words instead of 6,100). It was also about 7 times slower, because Devanagari costs many more tokens.
- **Auto-detect** guesses per chunk, so one chunk can come out in Devanagari and the next in Latin letters.
- **`en` plus the prompt** kept Hindi in Latin letters with about 75% more content than plain `en`, which skips the Hindi.
- If the prompt ever leaks into the transcript (a repeated sample sentence), shorten it with your own text in `WHISPER_PROMPT`.
- `WHISPER_CONDITION_PREV=0` stops one bad stretch from steering the following text, if you see drift.

Run `scripts/asr-compare.sh meeting.mp3 600 90` to see the variants side by side on the same 90 seconds of a real
recording. A larger model (`WHISPER_MODEL=medium`) is more accurate for Hindi but roughly twice as slow on a CPU.

When a recording transcribes badly anyway (Devanagari or almost no words for ten minutes or more), the note starts with a
warning naming those stretches, and a notification says so.

### Live transcription (chunked)

Transcribing a long meeting after it ends is slow on a CPU (about 0.85x real time with the `small` model: roughly
90 minutes for a 108-minute call). So `hushnote full` transcribes while the meeting is still running:

```
record ──► meeting.wav (growing)
             │  every CHUNK_MINUTES, cut at the quietest moment (no split words)
             ▼
        chunks/chunk_000.json, chunk_001.json ...   transcribed at low priority, LIVE_THREADS threads
             │  past PARTIAL_NOTES_AFTER minutes: one short Claude call per chunk -> chunk_NNN.notes.md
             ▼
   recording stops ──► transcribe only the tail ──► meeting.txt + meeting.segments.json ──► summary
```

- The notes appear minutes after the call ends instead of an hour later; the exact saving depends on how much
  idle CPU the call leaves (a `nice`d process only uses what Chrome and Meet do not).
- The summary of a long meeting starts from the condensed chunk notes (plus the raw transcript of any chunk
  without notes), then the usual review pass checks it against the real transcript. Meetings shorter than
  `PARTIAL_NOTES_AFTER` minutes are summarised in one pass exactly as before.
- If a chunk fails, or the chunking process dies, `hushnote full` falls back to transcribing the whole recording.
  The WAV stays on disk until the notes are written, and each finished chunk is a small JSON file, so a crash
  loses at most the current chunk.
- Turn it off with `CHUNK_MINUTES=0` or `hushnote full --no-chunks`. It is skipped with `--diarize`.
- **Call lagging?** Freeze it for the rest of the call, from any terminal:

  ```bash
  hushnote live pause     # the call gets the whole CPU back at once
  hushnote live resume    # optional; it also resumes by itself when the recording stops
  hushnote live status
  ```

  Pausing loses nothing: chunks already transcribed are kept, and when the recording stops the rest is
  transcribed at full speed (the normal end-of-meeting speed for whatever was not done yet).

| Variable | Default | Meaning |
|---|---|---|
| `CHUNK_MINUTES` | `10` | Chunk length; `0` = off |
| `LIVE_THREADS` | `3` | Whisper threads while the meeting runs (all cores are used once it ends) |
| `PARTIAL_NOTES_AFTER` | `25` | Minutes into a meeting when per-chunk Claude notes start; `0` = never |
| `SUMMARY_PARTIALS` | `1` | `0` = never condense chunks while recording |

## Output

Recordings are organized by date and meeting:

```
~/meeting-notes/
└── 20260310/
    └── meeting_20260310_090012/
        ├── meeting_20260310_090012.mp3           # trimmed audio (kept by default)
        ├── meeting_20260310_090012.txt           # transcription
        ├── meeting_20260310_090012_summary.md    # meeting summary
        ├── meeting_20260310_090012_metadata.json # title, timestamp
        └── meeting_20260310_090012.hook_done     # written after hook runs
```

## Summarize with Claude (optional)

Set `SUMMARIZER=claude` to write the summary with the headless Claude Code CLI instead of a local Ollama model.
Only transcript text is sent, never audio. It needs `claude auth login` run once in a terminal.

```bash
# In .hushnoterc:
SUMMARIZER=claude
CLAUDE_MODEL=haiku       # model alias
SUMMARY_REVIEW=1         # 0 skips the review pass
HUSHNOTE_CLAUDE_EFFORT=low        # low (default) avoids hidden thinking tokens; raise it if summaries feel thin
```

It makes two calls:

1. **Draft.** Filler words are stripped and the transcript is sent as timestamped lines. Small talk and tooling chatter are ignored,
   and every bullet cites the time it came from, e.g. `(12:30)`.
2. **Review.** The draft plus only the cited excerpts go back for editing: banter, repeats and unsupported claims are removed,
   action items need a clear commitment, and shaky points are marked `(unclear)`.

3. **Your notes, last.** If you wrote notes (`notes.md` in the meeting folder, or the day's Obsidian daily note), a final call
   checks the reviewed notes against them: points only you wrote are added and tagged _(from your notes)_, contradictions
   are flagged, and names are spelled the way you spell them. The draft and the review never see your notes, so a poor
   transcript shows up as missing detail instead of being papered over. Set `HUSHNOTE_USER_NAME` so "me" in your notes
   is attributed to you.
The call runs with no tools, no MCP servers and no skills loaded, so the token cost is the transcript plus a short prompt.
Token counts and cost for each call are printed to stderr.

## Obsidian

Set `OBSIDIAN_VAULT` to your vault folder in `.hushnoterc`:

- **Your notes in.** With `SUMMARIZER=claude`, the daily note for the meeting's date is read as your notes. Its folder and date format
  come from the vault's own daily-notes settings, so nothing else needs configuring. The whole note is sent (capped at 12,000
  characters) and Claude is told to use only the parts that relate to the meeting. Notes can be free-form bullets.
- **Notes out.** Each summary is also written to `<vault>/Meetings/YYYY-MM-DD HHMM Title.md` with frontmatter (`title`, `date`, `time`,
  `type`, `tags`) and a `[[link]]` to the daily note, so it shows up in that note's backlinks. Re-running a meeting updates the same note;
  a note HushNote did not write is never overwritten. Your daily note is never modified.
- **`hushnote notes`** opens today's daily note in Obsidian (`--print` shows it, `--date YYYYMMDD` picks another day).

## Call watcher

`hushnote watch` listens for calls and asks before recording anything. It spots Zoom, Teams and Slack huddles by their
microphone use, and Google Meet or other web calls by a browser holding the microphone while a window title looks like a call.
A desktop notification offers **Record** or **Ignore**. When the call ends, a notification says the notes will be
written in 10 seconds and offers **Keep recording** (or **Stop now**). Stopping is the default: if you do nothing, or
dismiss the notification, the recording stops and the notes are made in the background. If you keep recording, you are
asked again after 15 minutes if the call is still over.

```bash
hushnote watch --once        # show what is detected right now (useful when tuning)
hushnote watch --stop        # stop the recording the watcher started
hushnote watch --notify-test # check that notification buttons work on your desktop
scripts/install-service.sh   # systemd user service: starts at login
journalctl --user -u hushnote-watch -f
```

Needs `pactl`, `notify-send` and, for browser calls on X11, `wmctrl`. Settings (all optional, in `.hushnoterc`):

| Variable | Default | Meaning |
|---|---|---|
| `WATCH_INTERVAL` | `5` | Seconds between checks |
| `WATCH_START_AFTER` | `10` | Seconds a call must persist before asking |
| `WATCH_END_AFTER` | `30` | Seconds without a call before it counts as ended |
| `WATCH_AUTO_STOP` | `0` | `1` stops as soon as the call ends, without the notification |
| `WATCH_STOP_GRACE` | `10` | Seconds you have to press Keep recording before it stops by itself |
| `WATCH_KEEP_MINUTES` | `15` | After Keep recording, minutes before the question is asked again |
| `WATCH_TITLE_REGEX` | Meet, Zoom, Teams, Huddle, Webex... | Browser window titles that count as a call |
| `WATCH_NATIVE_APPS` | `zoom,teams,slack,webex,skype` | Apps that count as a call whenever they use the mic |
| `WATCH_RECORD_ARGS` | empty | Extra arguments for `hushnote full` |
| `WATCH_AUDIO_SOURCE_TYPE` | `both` | Mic, system audio, or both for watcher recordings |

A browser only shows its active tab's title, so a Meet tab in the background is missed until you bring it forward.

## Logs and failure notifications

Every run writes to one small file per day, `~/.local/state/hushnote/logs/hushnote-YYYY-MM-DD.log`
(override with `HUSHNOTE_LOG_DIR`). It holds flow messages, timings, token counts and cost, and errors. It never contains
transcript, summary or notes text. A line looks like:

```
2026-12-15 16:48:51 [r62067] PERF  transcribe secs=83 audio_s=1800 model=small
2026-12-15 16:49:20 [r62067] ERROR summarize Claude call failed: ... Run `claude auth login`.
2026-12-15 16:49:20 [r62067] RUN   main cmd=full exit=1 secs=412
```

`[r62067]` ties together every line of one run, including the ones written by the Python helpers.

```bash
hushnote log                    # tail of today's log
hushnote log errors --days 3    # warnings and errors
hushnote log summary --days 7   # per day: runs, failures, transcription speed, Claude tokens and cost
hushnote log show --day 2026-12-14 --tail 200
```

Files stay small: lines are cut at 500 characters; past `LOG_MAX_KB` (default 256) a day's file keeps only warnings, errors,
timings and run lines; at twice that nothing more is written; logs older than `LOG_KEEP_DAYS` (default 14) are deleted, along with the
watcher's per-recording logs, which are also cut down to their start and end. The daily logs add up to about 7 MB at the very most.

A desktop notification (critical, so it stays until dismissed) appears when:

- any pipeline command fails (`full`, `process`, `transcribe`, `summarize`, `catchup`, ...), naming the step and the reason;
- the Claude review pass fails and the unreviewed draft is kept, or saving to Obsidian fails;
- a recording pipeline dies without reporting (killed, or failed before it could);
- the watcher itself keeps failing, or the Claude CLI is found logged out (checked once a day).

Set `HUSHNOTE_NOTIFY=0` to turn these off.

## Post-Summary Hook

Set `POST_SUMMARY_HOOK` in `.hushnoterc` to run a script after every summary is created. The script receives the summary file path as `$1`. On success, hushnote writes a `.hook_done` marker so `catchup` knows not to re-run it.

```bash
# In .hushnoterc:
POST_SUMMARY_HOOK="${HOME}/.local/bin/my-upload-script"
```

Use this to upload to Outline, Notion, a webhook, or any other destination. See `.hushnoterc.example` for details.

## Troubleshooting

**No audio captured:**
```bash
pactl list sources short
pactl set-default-source YOUR_SOURCE_NAME
./record_audio.sh -d 5   # test with a 5-second recording
```

**Wrong language detected:** faster-whisper samples the first 30 seconds for language detection. If your meeting starts with silence or a different language, set `WHISPER_LANGUAGE` in `.hushnoterc`.

**Claude summarizer says "Failed to authenticate":** run `claude auth login` once in a terminal. The summarizer uses the same login as the Claude Code CLI.

**Call watcher never asks:** run `hushnote watch --once` during a call to see what it detects. For browser calls the window title must match `WATCH_TITLE_REGEX`, and only the active tab's title is visible. Check the service with `journalctl --user -u hushnote-watch -f`.

**Ollama not responding:**
```bash
systemctl status ollama
ollama list
```

**GPU out of memory:** HushNote automatically falls back to CPU if CUDA OOM occurs during model load or transcription.

**Recording has a long silent tail:** Run `hushnote trim FILE` to detect and remove it. The binary search scans ~10 windows to find the content boundary regardless of file length.

## License

MIT. See LICENSE file. Original work copyright Peter Jackson; fork additions copyright rehan-indiamart.

## Credits

Forked from [peteonrails/hushnote](https://github.com/peteonrails/hushnote) by Peter Jackson. Built on top of [faster-whisper](https://github.com/guillaumekln/faster-whisper), [Ollama](https://ollama.ai), [pyannote.audio](https://github.com/pyannote/pyannote-audio), and [ffmpeg](https://ffmpeg.org).
