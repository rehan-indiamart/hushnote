#!/usr/bin/env python3

"""
Call watcher for HushNote.

Polls PulseAudio/PipeWire for apps that are capturing the microphone. When a known
call app (Zoom, Teams, Slack huddle) or a browser whose window title looks like a
call (Google Meet, Zoom web, Teams web, ...) has held the mic for a few seconds, it
shows a desktop notification with Record / Ignore. Nothing is recorded without a click.

Recording runs `hushnote full` (record -> transcribe -> summarize). When the call ends
you get a second notification offering to stop; stopping hands over to the normal
pipeline, which transcribes and summarizes in the background.

Standard library only. Needs: pactl, notify-send, and wmctrl (browser title matching, X11).

Usage:
    hushnote watch            run the listener (what the systemd service does)
    hushnote watch --once     print what is detected right now, then exit (for tuning)
    hushnote watch --notify-test   send a test notification with buttons
    hushnote watch --stop     stop the recording the watcher started (same as Ctrl+C)
"""

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

try:
    import hnlog
except ImportError:  # logging is optional
    hnlog = None

DEFAULT_NATIVE_APPS = "zoom,teams,slack,webex,skype"
DEFAULT_BROWSERS = "chrome,chromium,firefox,brave,vivaldi,msedge,opera"
DEFAULT_TITLE_REGEX = (
    r"^Meet\b|Google Meet|\bZoom\b|Microsoft Teams|\bHuddle\b|\bWebex\b|Whereby|Jitsi"
)
# Our own recorders also appear as mic streams; never mistake them for a call.
IGNORED_BINARIES = {"ffmpeg", "pw-record", "pw-cat", "parec", "parecord", "arecord", "hushnote"}
BROWSER_SUFFIX_RE = re.compile(
    r"\s+[-–—]\s+(Google Chrome|Chromium|Mozilla Firefox|Brave|Microsoft Edge|Vivaldi|Opera)$"
)


def log(msg: str, level: str = "INFO") -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)
    if hnlog:
        hnlog.event(level, "watch", msg)


@dataclass
class Config:
    interval: float = 5.0
    start_after: float = 10.0       # seconds a call must persist before we ask
    end_after: float = 30.0         # seconds without a call before it counts as ended
    auto_stop: bool = False
    prompt_timeout: int = 60        # seconds the Record/Ignore prompt stays up
    stop_grace: int = 10            # seconds to answer "Keep recording?" before the recording stops by itself
    keep_minutes: float = 15.0      # after "Keep recording", how long before asking again
    native_apps: List[str] = field(default_factory=lambda: DEFAULT_NATIVE_APPS.split(","))
    browsers: List[str] = field(default_factory=lambda: DEFAULT_BROWSERS.split(","))
    title_regex: str = DEFAULT_TITLE_REGEX
    record_args: List[str] = field(default_factory=list)
    audio_source_type: str = "both"
    hushnote_bin: str = ""
    state_dir: Path = Path.home() / ".local" / "state" / "hushnote" / "watch"

    @classmethod
    def from_env(cls, env=os.environ) -> "Config":
        def csv(name: str, default: str) -> List[str]:
            return [p.strip().lower() for p in (env.get(name) or default).split(",") if p.strip()]

        state_home = Path(env.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        return cls(
            interval=float(env.get("WATCH_INTERVAL") or 5),
            start_after=float(env.get("WATCH_START_AFTER") or 10),
            end_after=float(env.get("WATCH_END_AFTER") or 30),
            auto_stop=(env.get("WATCH_AUTO_STOP") or "0").lower() in ("1", "true", "yes", "on"),
            prompt_timeout=int(env.get("WATCH_PROMPT_TIMEOUT") or 60),
            stop_grace=int(env.get("WATCH_STOP_GRACE") or 10),
            keep_minutes=float(env.get("WATCH_KEEP_MINUTES") or 15),
            native_apps=csv("WATCH_NATIVE_APPS", DEFAULT_NATIVE_APPS),
            browsers=csv("WATCH_BROWSERS", DEFAULT_BROWSERS),
            title_regex=env.get("WATCH_TITLE_REGEX") or DEFAULT_TITLE_REGEX,
            record_args=shlex.split(env.get("WATCH_RECORD_ARGS") or ""),
            audio_source_type=env.get("WATCH_AUDIO_SOURCE_TYPE") or "both",
            hushnote_bin=env.get("HUSHNOTE_BIN") or str(Path(__file__).resolve().parent / "hushnote"),
            state_dir=state_home / "hushnote" / "watch",
        )


# ---------------------------------------------------------------------------
# Detection (pure functions, unit tested)
# ---------------------------------------------------------------------------

@dataclass
class Call:
    app: str
    title: str


def parse_streams(pactl_json: str) -> List[dict]:
    """Mic capture streams from `pactl --format=json list source-outputs`."""
    try:
        data = json.loads(pactl_json)
    except ValueError:
        return []
    streams = []
    for s in data if isinstance(data, list) else []:
        props = s.get("properties") or {}
        streams.append({
            "binary": str(props.get("application.process.binary") or "").lower(),
            "app": str(props.get("application.name") or ""),
            "corked": bool(s.get("corked")),
        })
    return streams


def parse_windows(wmctrl_text: str) -> List[str]:
    """Window titles from `wmctrl -l` (format: id desktop host title)."""
    titles = []
    for line in wmctrl_text.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4:
            titles.append(parts[3].strip())
    return titles


MEET_PREFIX_RE = re.compile(r"^Meet\s*[-\u2013\u2014]\s*")


def clean_title(title: str, limit: int = 80) -> str:
    title = MEET_PREFIX_RE.sub("", BROWSER_SUFFIX_RE.sub("", title))
    title = re.sub(r"[\x00-\x1f\x7f]", " ", title).strip()
    return title[:limit]


def detect_call(streams: List[dict], titles: List[str], cfg: Config) -> Optional[Call]:
    """Return the call in progress, or None. Browsers must also have a call-like window title."""
    try:
        title_re = re.compile(cfg.title_regex, re.IGNORECASE)
    except re.error:
        title_re = re.compile(DEFAULT_TITLE_REGEX, re.IGNORECASE)

    for s in streams:
        if s["corked"] or s["binary"] in IGNORED_BINARIES:
            continue
        name = s["binary"] or s["app"].lower()
        if any(tok in name for tok in cfg.native_apps):
            token = next(tok for tok in cfg.native_apps if tok in name)
            window = next((t for t in titles if token in t.lower()), "")
            return Call(app=token, title=clean_title(window) or f"{token.capitalize()} call")
        if any(b == s["binary"] or b in s["binary"] for b in cfg.browsers):
            for t in titles:
                if title_re.search(t):
                    return Call(app=s["binary"], title=clean_title(t) or "Browser call")
    return None


def current_call(cfg: Config) -> Optional[Call]:
    """Probe the system. Only reads window titles when a browser holds the mic."""
    pactl = shutil.which("pactl")
    if not pactl:
        return None
    try:
        out = subprocess.run([pactl, "--format=json", "list", "source-outputs"],
                             capture_output=True, text=True, timeout=5).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    streams = parse_streams(out)
    if not streams:
        return None
    titles: List[str] = []
    if shutil.which("wmctrl"):
        try:
            titles = parse_windows(subprocess.run(["wmctrl", "-l"], capture_output=True,
                                                  text=True, timeout=5).stdout)
        except (subprocess.SubprocessError, OSError):
            titles = []
    return detect_call(streams, titles, cfg)


# ---------------------------------------------------------------------------
# Notifications and recording (thin wrappers, swapped out in tests)
# ---------------------------------------------------------------------------

class Prompt:
    """A notification with buttons. poll() -> None while open, else the chosen action ('' = dismissed)."""

    def __init__(self, proc: Optional[subprocess.Popen]):
        self.proc = proc

    def poll(self) -> Optional[str]:
        if self.proc is None:
            return ""
        if self.proc.poll() is None:
            return None
        out = self.proc.stdout.read().strip() if self.proc.stdout else ""
        return out.splitlines()[-1].strip() if out else ""

    def cancel(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


class Notifier:
    def ask(self, title: str, body: str, actions: Dict[str, str], timeout_s: int) -> Prompt:
        if not shutil.which("notify-send"):
            log("notify-send not found; cannot ask. Install libnotify-bin.")
            return Prompt(None)
        cmd = ["notify-send", "--app-name=HushNote", f"--expire-time={timeout_s * 1000}", "--wait"]
        for action_id, label in actions.items():
            cmd.append(f"--action={action_id}={label}")
        cmd += [title, body]
        try:
            return Prompt(subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True))
        except OSError as e:
            log(f"notification failed: {e}")
            return Prompt(None)

    def info(self, title: str, body: str, urgent: bool = False) -> None:
        if shutil.which("notify-send"):
            cmd = ["notify-send", "--app-name=HushNote"] + (["--urgency=critical"] if urgent else [])
            subprocess.Popen(cmd + [title, body], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Recording:
    """A running `hushnote full` in its own process group, so Ctrl+C-style stop works."""

    def __init__(self, cfg: Config, title: str):
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = cfg.state_dir / f"{time.strftime('%Y%m%d_%H%M%S')}.log"
        env = os.environ.copy()
        env["AUDIO_SOURCE_TYPE"] = cfg.audio_source_type
        cmd = [cfg.hushnote_bin, "full", "-t", title] + cfg.record_args
        self._log = open(self.log_path, "w")
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=self._log,
                                     stderr=subprocess.STDOUT, start_new_session=True, env=env)
        self.stopping = False
        self.pid_file = cfg.state_dir / "recording.pid"
        self.pid_file.write_text(str(self.proc.pid))

    def poll(self) -> Optional[int]:
        code = self.proc.poll()
        if code is not None and not self._log.closed:
            self._log.close()
            self.pid_file.unlink(missing_ok=True)
        return code

    def handled_failure(self) -> bool:
        """True if hushnote already logged this run's exit (and so already notified)."""
        if not hnlog:
            return False
        run = str(self.proc.pid)
        return any(r["run"] == run and r["level"] == "RUN" for r in hnlog.read_day(hnlog.date.today()))

    def shrink_log(self) -> None:
        if hnlog:
            hnlog.shrink_file(self.log_path)

    def stop(self) -> None:
        """SIGINT the whole group: the recorder finalizes the WAV, then transcribe + summarize continue."""
        if self.proc.poll() is None and not self.stopping:
            self.stopping = True
            try:
                os.killpg(self.proc.pid, signal.SIGINT)
            except ProcessLookupError:
                pass

    def summary_path(self) -> str:
        try:
            for line in reversed(self.log_path.read_text(errors="replace").splitlines()):
                m = re.match(r"\s*Summary:\s+(\S.*)$", line)
                if m:
                    return m.group(1).strip()
        except OSError:
            pass
        return ""


def external_recording() -> bool:
    """True if some other hushnote recorder is already running (a manual `hushnote full`)."""
    try:
        return subprocess.run(["pgrep", "-f", "record_audio.sh"], capture_output=True).returncode == 0
    except OSError:
        return False


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------

IDLE, PROMPTING, IGNORED, RECORDING = "idle", "prompting", "ignored", "recording"


class Watcher:
    def __init__(self, cfg: Config, probe: Callable[[], Optional[Call]] = None,
                 notifier=None, recorder_factory=None, external=None, clock=time.monotonic):
        self.cfg = cfg
        self.probe = probe or (lambda: current_call(cfg))
        self.notifier = notifier or Notifier()
        self.recorder_factory = recorder_factory or (lambda title: Recording(cfg, title))
        self.external = external or external_recording
        self.clock = clock
        self.state = IDLE
        self.seen_since: Optional[float] = None
        self.last_seen: float = 0.0
        self.call: Optional[Call] = None
        self.prompt: Optional[Prompt] = None
        self.end_prompt: Optional[Prompt] = None
        self.end_asked_at = 0.0
        self.keep_until = 0.0   # after "Keep recording": no new question before this time
        self.start_failures = 0  # recordings in a row that died on their own during this call
        self.recording = None
        self.processing: list = []  # stopped recordings still being transcribed and summarised

    # A call counts as ended only after end_after seconds without it (mic flickers during mutes).
    def _call_over(self, now: float) -> bool:
        return now - self.last_seen >= self.cfg.end_after

    def tick(self) -> None:
        now = self.clock()
        call = self.probe()
        if call:
            self.call, self.last_seen = call, now
        elif self._call_over(now):
            self.start_failures = 0  # a new call starts with a clean slate
        self._poll_processing()

        if self.state == IDLE:
            self._idle(now, call)
        elif self.state == PROMPTING:
            self._prompting(now)
        elif self.state == IGNORED:
            if self._call_over(now):
                log("call ended; listening again")
                self.state, self.seen_since = IDLE, None
        elif self.state == RECORDING:
            self._recording(now)

    def _idle(self, now: float, call: Optional[Call]) -> None:
        if not call:
            self.seen_since = None
            return
        if self.seen_since is None:
            self.seen_since = now
            return
        if now - self.seen_since < self.cfg.start_after:
            return
        if self.external():
            return  # something is already recording; do not interrupt
        log(f"call detected: {call.app} / {call.title!r}; asking")
        self.prompt = self.notifier.ask(
            "Call detected: record it?", call.title, {"record": "Record", "ignore": "Ignore"},
            self.cfg.prompt_timeout)
        self.state = PROMPTING

    def _prompting(self, now: float) -> None:
        answer = self.prompt.poll() if self.prompt else ""
        if answer is None:
            if self._call_over(now):
                self.prompt.cancel()
                self.state, self.seen_since = IDLE, None
            return
        if answer == "record":
            self.recording = self.recorder_factory(self.call.title if self.call else "Meeting")
            self.end_prompt, self.keep_until = None, 0.0
            self.state = RECORDING
            log("recording started")
            self.notifier.info("Recording", "Stop any time with: hushnote watch --stop")
        else:
            log("not recording this call" + ("" if answer else " (dismissed)"))
            self.state = IGNORED

    def _recording(self, now: float) -> None:
        code = self.recording.poll()
        if code is not None:  # the pipeline ended while we were still "recording" (crash, or stopped elsewhere)
            crashed = code not in (0, 130, 143)  # 130/143: stopped by hand or by shutdown
            self.processing.append(self.recording)
            self._release(now)
            if crashed and self.start_failures < 1 and self.state == IGNORED:
                # The call is still on and nothing is being recorded: ask again once (the cause may be
                # fixed, e.g. a drive that has just been mounted) instead of staying silent for the call.
                self.start_failures += 1
                log("recording died on its own while the call is still on; asking again")
                self.state = IDLE
            self._poll_processing()
            return
        flag = self.cfg.state_dir / "stop.request"  # written by `hushnote watch --stop`
        if flag.exists():
            flag.unlink(missing_ok=True)
            self.recording.stopping = True
        if self.recording.stopping:
            self._stop_and_release(now)
            return
        if not self._call_over(now):
            if self.end_prompt is not None:  # the call came back (unmuted after a pause)
                self.end_prompt.cancel()
                self.end_prompt = None
            self.keep_until = 0.0  # when this call ends, that is a new question
            return
        if self.cfg.auto_stop:
            log("call ended; stopping (auto-stop)")
            self._stop_and_release(now)
            return
        # Stopping is the default: the recording ends unless you say "Keep recording" within stop_grace seconds
        if self.end_prompt is None:
            if now < self.keep_until:
                return
            grace = self.cfg.stop_grace
            log(f"call ended; stopping in {grace}s unless kept")
            self.end_prompt = self.notifier.ask(
                "Call ended", f"Writing the notes in {grace} s. Keep recording?",
                {"keep": "Keep recording", "stop": "Stop now"}, grace)
            self.end_asked_at = now
            return
        answer = self.end_prompt.poll()
        if answer is None:
            if now - self.end_asked_at < self.cfg.stop_grace:
                return
            self.end_prompt.cancel()
            answer = ""  # no answer
        self.end_prompt = None
        if answer == "keep":
            self.keep_until = now + self.cfg.keep_minutes * 60
            log(f"keeping the recording; will ask again in {self.cfg.keep_minutes:g} min if the call stays over")
        else:
            log("stopping" + (" on request" if answer == "stop" else " (no answer)"))
            self._stop_and_release(now)

    def _stop_and_release(self, now: float) -> None:
        """Stop recording, then hand the pipeline to the background so the next call is noticed at once."""
        self.recording.stop()
        self.processing.append(self.recording)
        self._release(now)
        log("recording stopped; transcribing and summarising in the background")

    def _release(self, now: float) -> None:
        self.recording, self.end_prompt = None, None
        self.seen_since = None
        # If the same call is still going (stopped mid-call), do not ask about it again.
        self.state = IDLE if self._call_over(now) else IGNORED

    def _poll_processing(self) -> None:
        for rec in list(self.processing):
            code = rec.poll()
            if code is not None:
                self.processing.remove(rec)
                self._finished(rec, code)

    def _finished(self, rec, code: int) -> None:
        summary = rec.summary_path()
        if code == 0 and summary:
            self.notifier.info("Meeting notes ready", summary)
            log(f"done: {summary}")
        else:
            log(f"recording pipeline exited with {code}; log: {rec.log_path}", "ERROR")
            # `hushnote full` notifies about its own failures; cover the cases it could not
            # (it was killed, or died before its exit handler was installed).
            if not rec.handled_failure():
                self.notifier.info("HushNote: recording pipeline failed",
                                   f"exit {code}; see {rec.log_path}", urgent=True)
        rec.shrink_log()

    def shutdown(self) -> None:
        """Service stopping: finalize the audio; processing carries on in its own process group."""
        if self.prompt:
            self.prompt.cancel()
        if self.recording and self.recording.poll() is None:
            log("stopping the active recording so its audio is saved")
            self.recording.stop()


def claude_logged_in() -> Optional[bool]:
    """True/False from `claude auth status`, None if it cannot be determined."""
    claude = os.environ.get("CLAUDE_BIN") or "claude"
    try:
        out = subprocess.run([claude, "auth", "status"], capture_output=True, text=True, timeout=30).stdout
        return bool(json.loads(out).get("loggedIn"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def daily_housekeeping(cfg: Config) -> None:
    if hnlog:
        hnlog.prune(extra_dirs=[cfg.state_dir])
    if (os.environ.get("SUMMARIZER") or "ollama") == "claude" and claude_logged_in() is False:
        log("Claude CLI is logged out: summaries will fail until `claude auth login` is run", "ERROR")
        Notifier().info("HushNote: Claude is logged out",
                        "Summaries will fail. Run: claude auth login", urgent=True)


def stop_recording(cfg: Config) -> int:
    """Stop the recording the watcher started (SIGINT, same as Ctrl+C); processing then continues."""
    pid_file = cfg.state_dir / "recording.pid"
    try:
        pid = int(pid_file.read_text().strip())
        os.killpg(pid, signal.SIGINT)
    except (OSError, ValueError):
        print("No active recording started by the watcher.")
        return 1
    (cfg.state_dir / "stop.request").touch()  # lets the running watcher move on to the next call at once
    print("Stopping; transcription and notes will follow in the background.")
    return 0


def run_once(cfg: Config) -> int:
    pactl = shutil.which("pactl")
    if not pactl:
        print("pactl not found")
        return 1
    streams = parse_streams(subprocess.run([pactl, "--format=json", "list", "source-outputs"],
                                           capture_output=True, text=True).stdout)
    print(f"mic capture streams: {len(streams)}")
    for s in streams:
        print(f"  binary={s['binary'] or '?'} app={s['app']!r} corked={s['corked']}")
    titles = []
    if shutil.which("wmctrl"):
        titles = parse_windows(subprocess.run(["wmctrl", "-l"], capture_output=True, text=True).stdout)
    matching = [t for t in titles if re.search(cfg.title_regex, t, re.IGNORECASE)]
    print(f"window titles matching call pattern: {len(matching)}")
    for t in matching:
        print(f"  {clean_title(t)!r}")
    call = detect_call(streams, titles, cfg)
    print(f"call detected: {call}" if call else "no call detected")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Listen for video calls and offer to record them")
    parser.add_argument("--once", action="store_true", help="print current detection and exit")
    parser.add_argument("--stop", action="store_true", help="stop the recording the watcher started")
    parser.add_argument("--notify-test", action="store_true", help="show a test prompt with buttons and exit")
    args = parser.parse_args()
    cfg = Config.from_env()

    if args.once:
        return run_once(cfg)
    if args.stop:
        return stop_recording(cfg)
    if args.notify_test:
        prompt = Notifier().ask("HushNote test", "Click a button", {"record": "Record", "ignore": "Ignore"}, 20)
        while (answer := prompt.poll()) is None:
            time.sleep(0.5)
        print(f"answer: {answer or '(dismissed or expired)'}")
        return 0

    watcher = Watcher(cfg)
    stop = {"flag": False}

    def handle(signum, _frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)

    log(f"listening for calls every {cfg.interval:g}s (auto-stop {'on' if cfg.auto_stop else 'off'})")
    failures, reported, checked_day = 0, False, None
    while not stop["flag"]:
        today = time.strftime("%Y-%m-%d")
        if today != checked_day:  # once a day: tidy old logs, make sure summaries can actually run
            checked_day = today
            daily_housekeeping(cfg)
        try:
            watcher.tick()
            failures, reported = 0, False
        except Exception as e:  # keep the service alive through transient errors
            failures += 1
            log(f"error: {e!r}", "ERROR")
            if failures >= 5 and not reported:
                reported = True
                Notifier().info("HushNote watcher is failing", f"{e!r}; see: hushnote log --errors", urgent=True)
        time.sleep(cfg.interval)
    watcher.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
