#!/usr/bin/env python3

"""
Live (chunked) transcription.

Runs next to the recorder. While ffmpeg is still writing <meeting>.wav, this reads the growing
file, cuts a chunk about every CHUNK_MINUTES at the quietest moment (so words are not split),
transcribes each finished chunk at low priority, and, for long meetings, asks Claude for
condensed notes per chunk. When the recording ends (the <dir>/live.done file appears) only the
unprocessed tail is left, and everything is merged into <meeting>.txt + <meeting>.segments.json,
the same files the one-shot transcription writes.

    live.py follow <meeting.wav> [--chunk-minutes 10] [-m small] [-l en] [--parent-pid N]
    live.py pause | resume | status      (hushnote live ...) freeze the live transcription during a laggy call

Exit codes: 0 merged transcript written, 1 bad input, 3 a chunk failed (the caller falls back
to transcribing the whole recording, which is still on disk).
"""

import argparse
import array
import atexit
import json
import os
import signal
import struct
import sys
import time
import wave
from pathlib import Path
from typing import Callable, List, Optional, Tuple

try:
    import hnlog
except ImportError:  # logging is optional
    hnlog = None

LOOKAHEAD_S = 30.0       # audio needed beyond a chunk's target end, to look for a quiet spot
POLL_S = 5.0
MIN_TAIL_S = 1.0         # a shorter leftover at the end is not worth transcribing
RETRIES = 2
RETRY_PAUSE_S = 1.0


def log(level: str, msg: str, **fields) -> None:
    print(f"[live] {msg}", file=sys.stderr, flush=True)
    if hnlog:
        hnlog.event(level, "live", msg, **fields)


# ---------------------------------------------------------------------------
# Reading a WAV that is still being written
# ---------------------------------------------------------------------------

def parse_wav_header(path: Path) -> Optional[Tuple[int, int]]:
    """(offset of the PCM data, sample rate) once the header is complete; None while unreadable.

    ffmpeg leaves the size fields unfinished until it exits, so the file length is used instead.
    Only mono 16-bit PCM is supported (what record_audio.sh writes).
    """
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return None
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    pos, rate, channels, bits = 12, 16000, 1, 16
    while pos + 8 <= len(head):
        cid, size = head[pos:pos + 4], struct.unpack("<I", head[pos + 4:pos + 8])[0]
        if cid == b"fmt " and pos + 24 <= len(head):
            _, channels, rate, _, _, bits = struct.unpack("<HHIIHH", head[pos + 8:pos + 24])
        elif cid == b"data":
            if channels != 1 or bits != 16:
                raise ValueError(f"unsupported WAV format: {channels} channel(s), {bits}-bit")
            return pos + 8, rate
        pos += 8 + size + (size & 1)
    return None


def total_samples(path: Path, data_offset: int) -> int:
    try:
        return max(0, (path.stat().st_size - data_offset) // 2)
    except OSError:
        return 0


def read_samples(path: Path, data_offset: int, start: int, end: int) -> array.array:
    with open(path, "rb") as f:
        f.seek(data_offset + start * 2)
        raw = f.read((end - start) * 2)
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def write_wav(path: Path, samples: array.array, rate: int) -> None:
    data = array.array("h", samples)
    if sys.byteorder == "big":
        data.byteswap()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data.tobytes())


def quietest_point(samples: array.array, rate: int, lo: int, hi: int, frame_s: float = 0.25) -> int:
    """Sample index in [lo, hi] at the middle of the quietest ~0.5 s stretch; ties go nearest the middle.

    `samples` holds the audio starting at sample `lo`.
    """
    frame = max(1, int(rate * frame_s))
    energies = []
    for i in range(0, hi - lo - frame + 1, frame):
        window = samples[i:i + frame]
        energies.append(sum(map(abs, window)) / max(1, len(window)))
    if len(energies) < 2:
        return (lo + hi) // 2
    mid = (hi - lo) / 2
    best, best_key = 0, None
    for i in range(len(energies) - 1):
        key = (energies[i] + energies[i + 1], abs((i + 1) * frame - mid))
        if best_key is None or key < best_key:
            best, best_key = i + 1, key
    return lo + best * frame


def choose_cut(path: Path, data_offset: int, rate: int, start: int, chunk: int, avail: int) -> int:
    """Where the chunk starting at `start` should end: the quietest spot near start + chunk."""
    radius = min(int(LOOKAHEAD_S * rate), chunk // 4)  # never wander far from the target length
    lo = max(start + rate, start + chunk - radius)
    hi = min(avail, start + chunk + radius)
    if hi - lo < rate:
        return min(avail, start + chunk)
    return quietest_point(read_samples(path, data_offset, lo, hi), rate, lo, hi)


# ---------------------------------------------------------------------------
# Chunk bookkeeping
# ---------------------------------------------------------------------------

def chunk_json(chunks_dir: Path, index: int) -> Path:
    return chunks_dir / f"chunk_{index:03d}.json"


def done_chunks(chunks_dir: Path) -> List[dict]:
    chunks = []
    for p in sorted(chunks_dir.glob("chunk_*.json")):
        try:
            chunks.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            continue
    return chunks


def merge(chunks_dir: Path, txt_path: Path) -> int:
    """Write <meeting>.txt and <meeting>.segments.json from the chunk files; returns the segment count."""
    segments = []
    for chunk in done_chunks(chunks_dir):
        segments.extend(chunk.get("segments", []))
    txt_path.write_text(" ".join(s["text"] for s in segments))
    txt_path.with_suffix(".segments.json").write_text(json.dumps({"segments": segments}))
    return len(segments)


def transcribe_chunk(wav: Path, model: str, language: Optional[str], threads: int) -> List[dict]:
    import transcribe  # heavy import, kept lazy so the pure helpers stay testable without Whisper
    result = transcribe.transcribe_audio(str(wav), model_size=model, language=language or None, cpu_threads=threads)
    return result["segments"]


# ---------------------------------------------------------------------------
# The follower
# ---------------------------------------------------------------------------

class Config:
    def __init__(self, wav: Path, chunk_minutes: float = 10, model: str = "small", language: str = "",
                 live_threads: int = 3, final_threads: int = 0, parent_pid: int = 0,
                 notes_after_min: float = 25, title: str = "", poll: float = POLL_S):
        self.wav = Path(wav)
        self.chunks_dir = self.wav.parent / "chunks"
        self.done_file = self.wav.parent / "live.done"
        self.txt = self.wav.with_suffix(".txt")
        self.chunk_minutes, self.model, self.language = chunk_minutes, model, language
        self.live_threads, self.final_threads = live_threads, final_threads
        self.parent_pid, self.notes_after_min, self.title, self.poll = parent_pid, notes_after_min, title, poll


def condensed_notes_fn(cfg: Config) -> Optional[Callable[[List[dict], float, float], str]]:
    """Per-chunk Claude notes, only with the claude summarizer; None otherwise."""
    if (os.environ.get("SUMMARIZER") or "").lower() != "claude" or cfg.notes_after_min <= 0:
        return None
    if (os.environ.get("SUMMARY_PARTIALS") or "1").lower() in ("0", "false", "no", "off"):
        return None

    def make(segments: List[dict], start: float, end: float) -> str:
        import summarize
        lines = summarize.compact_lines(segments)
        span = f"{summarize.fmt_ts(start)}-{summarize.fmt_ts(end)}"
        return summarize.chunk_notes(lines, span, os.environ.get("CLAUDE_MODEL") or summarize.DEFAULT_CLAUDE_MODEL,
                                     os.environ.get("CLAUDE_BIN") or "claude", cfg.title)
    return make


def follow(cfg: Config, transcribe_fn=transcribe_chunk, notes_fn=None, sleep=time.sleep) -> int:
    cfg.chunks_dir.mkdir(parents=True, exist_ok=True)
    notes_fn = notes_fn if notes_fn is not None else condensed_notes_fn(cfg)
    notes_failed = set()
    header = None
    index = 0
    start = 0.0  # seconds of audio already covered by finished chunks
    for chunk in done_chunks(cfg.chunks_dir):  # resume after a restart
        index, start = chunk["index"] + 1, max(start, chunk["end"])

    def finished() -> bool:
        return cfg.done_file.exists() or (cfg.parent_pid and os.getppid() != cfg.parent_pid)

    while True:
        done = finished()  # read before measuring, so the file is final when this is true
        if header is None:
            try:
                header = parse_wav_header(cfg.wav)
            except ValueError as e:
                log("ERROR", str(e))
                return 1
            if header is None:
                if done:
                    log("ERROR", f"no readable recording at {cfg.wav}")
                    return 1
                sleep(cfg.poll)
                continue
        data_offset, rate = header
        avail = total_samples(cfg.wav, data_offset)
        first = int(round(start * rate))
        chunk_n = int(cfg.chunk_minutes * 60 * rate)

        if not done:
            if avail - first < chunk_n + int(LOOKAHEAD_S * rate):
                sleep(cfg.poll)
                continue
            cut = choose_cut(cfg.wav, data_offset, rate, first, chunk_n, avail)
        else:
            if avail - first < MIN_TAIL_S * rate:
                break
            cut = choose_cut(cfg.wav, data_offset, rate, first, chunk_n, avail) if avail - first > chunk_n * 3 // 2 else avail

        threads = cfg.final_threads if done else cfg.live_threads
        if not _do_chunk(cfg, transcribe_fn, header, index, first, cut, threads):
            return 3
        start, index = cut / rate, index + 1
        if notes_fn and not done and start >= cfg.notes_after_min * 60:
            _make_notes(cfg, notes_fn, notes_failed, stop=finished)

    for leftover in cfg.chunks_dir.glob("chunk_*.wav"):
        leftover.unlink(missing_ok=True)
    count = merge(cfg.chunks_dir, cfg.txt)
    log("INFO", "live transcript merged", chunks=index, segments=count)
    return 0


def _do_chunk(cfg: Config, transcribe_fn, header, index: int, first: int, cut: int, threads: int) -> bool:
    data_offset, rate = header
    wav = cfg.chunks_dir / f"chunk_{index:03d}.wav"
    write_wav(wav, read_samples(cfg.wav, data_offset, first, cut), rate)
    started = time.monotonic()
    segments = None
    for attempt in range(1, RETRIES + 2):
        try:
            segments = transcribe_fn(wav, cfg.model, cfg.language, threads)
            break
        except Exception as e:  # a failed chunk must not lose the meeting: the caller falls back to the full file
            log("WARN" if attempt <= RETRIES else "ERROR",
                f"chunk {index} transcription failed (try {attempt}): {type(e).__name__}: {e}")
            time.sleep(RETRY_PAUSE_S)
    wav.unlink(missing_ok=True)
    if segments is None:
        return False
    begin = first / rate
    shifted = [{"start": begin + s["start"], "end": begin + s["end"], "text": s["text"]} for s in segments]
    payload = {"index": index, "start": begin, "end": cut / rate, "segments": shifted}
    target = chunk_json(cfg.chunks_dir, index)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload))
    tmp.replace(target)
    log("PERF", "chunk", idx=index, audio_s=int((cut - first) / rate), secs=int(time.monotonic() - started),
        threads=threads)
    return True


NOTHING = "- (nothing substantive in this part)"
MIN_NOTES_CHUNK_S = 120  # shorter chunks (a cut next to the end of the meeting) are used as raw transcript


def _make_notes(cfg: Config, notes_fn, failed: set, stop=lambda: False) -> None:
    """Condensed notes for every finished chunk that has none yet. A failure just leaves that chunk raw.

    Stops as soon as the recording ends: from then on, finishing the transcript comes first.
    """
    for chunk in done_chunks(cfg.chunks_dir):
        if stop():
            return
        idx = chunk["index"]
        notes_file = chunk_json(cfg.chunks_dir, idx).with_suffix(".notes.md")
        if (notes_file.exists() or idx in failed or not chunk.get("segments")
                or chunk["end"] - chunk["start"] < MIN_NOTES_CHUNK_S):
            continue
        try:
            text = notes_fn(chunk["segments"], chunk["start"], chunk["end"])
        except Exception as e:
            failed.add(idx)
            log("WARN", f"condensed notes for chunk {idx} failed, its transcript is used instead: {e}")
            continue
        text = text.strip()
        if text.upper().rstrip(".") == "NONE":
            text = NOTHING
        if text:
            notes_file.write_text(text + "\n")


# ---------------------------------------------------------------------------
# Pause / resume: freeze the follower (SIGSTOP) so a laggy call gets the whole CPU back at once
# ---------------------------------------------------------------------------

def pid_file() -> Path:
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state_home / "hushnote" / "watch" / "live.pid"


def running_pid(pidfile: Path) -> Optional[int]:
    """PID of the live follower recorded in pidfile, if that process is still it."""
    try:
        pid = int(pidfile.read_text().strip())
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError):
        return None
    return pid if b"live.py" in cmdline else None


def process_state(pid: int) -> str:
    """'R'/'S' running or sleeping, 'T' stopped, ... (from /proc)."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return "?"


def control(action: str, pidfile: Optional[Path] = None) -> int:
    pidfile = pidfile or pid_file()
    pid = running_pid(pidfile)
    if pid is None:
        print("No live transcription is running (nothing to do; it only runs while a recording is in progress).")
        return 1
    stopped = process_state(pid) == "T"
    if action == "status":
        print("Live transcription is PAUSED." if stopped else "Live transcription is running.")
        return 0
    if action == "pause":
        if not stopped:
            os.kill(pid, signal.SIGSTOP)
            log("INFO", "live transcription paused by the user")
        print("Live transcription paused: the call has the whole CPU back.\n"
              "It carries on by itself when the recording stops (then the rest is transcribed at full speed),\n"
              "or earlier with: hushnote live resume")
    else:
        os.kill(pid, signal.SIGCONT)
        if stopped:
            log("INFO", "live transcription resumed by the user")
        print("Live transcription resumed.")
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in ("pause", "resume", "status"):
        return control(sys.argv[1])
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # `hushnote watch --stop` interrupts the recorder's whole process group
    parser = argparse.ArgumentParser(description="Transcribe a recording in chunks while it is still being made")
    sub = parser.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("follow", help="follow a growing WAV until <dir>/live.done appears, then merge")
    f.add_argument("wav")
    f.add_argument("--chunk-minutes", type=float, default=float(os.environ.get("CHUNK_MINUTES") or 10))
    f.add_argument("-m", "--model", default=os.environ.get("WHISPER_MODEL") or "small")
    f.add_argument("-l", "--language", default=os.environ.get("WHISPER_LANGUAGE") or "")
    f.add_argument("--live-threads", type=int, default=int(os.environ.get("LIVE_THREADS") or 3))
    f.add_argument("--parent-pid", type=int, default=0, help="treat the recording as over if this process exits")
    f.add_argument("--title", default="")
    f.add_argument("--notes-after", type=float, default=float(os.environ.get("PARTIAL_NOTES_AFTER") or 25),
                   help="minutes of meeting after which per-chunk Claude notes start (0 = never)")
    args = parser.parse_args()

    if os.nice(0) < 10:
        os.nice(10 - os.nice(0))  # never compete with the call for CPU
    pidfile = pid_file()
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    pidfile.write_text(str(os.getpid()))
    atexit.register(lambda: pidfile.read_text().strip() == str(os.getpid()) and pidfile.unlink())
    cfg = Config(Path(args.wav), args.chunk_minutes, args.model, args.language, args.live_threads,
                 parent_pid=args.parent_pid, notes_after_min=args.notes_after, title=args.title)
    return follow(cfg)


if __name__ == "__main__":
    sys.exit(main())
