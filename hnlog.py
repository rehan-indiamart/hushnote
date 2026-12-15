#!/usr/bin/env python3

"""
HushNote daily log (standard library only).

One plain-text file per day in $HUSHNOTE_LOG_DIR (default ~/.local/state/hushnote/logs):

    2026-12-15 16:48:03 [r62067] ERROR summarize Claude call failed: ... Run `claude auth login`
    2026-12-15 16:48:51 [r62067] PERF  transcribe secs=83 audio_s=1800 model=small
    2026-12-15 16:49:20 [r62067] RUN   main cmd=full exit=0 secs=412

Levels: DEBUG/INFO (flow), PERF (timings, tokens, cost), RUN (one line per command),
WARN, ERROR. Transcript, summary and notes text are never written here.

Files stay small by design:
  * lines are cut at 500 characters
  * past LOG_MAX_KB (default 256) a day's file keeps only WARN/ERROR/PERF/RUN lines
  * at twice that size nothing more is written for the day
  * files older than LOG_KEEP_DAYS (default 14) are deleted

Used as a library by the Python scripts, and as a command by `hushnote log`:

    hnlog.py show [--day YYYY-MM-DD] [--tail N]
    hnlog.py errors [--days N]
    hnlog.py summary [--days N]
    hnlog.py path
    hnlog.py prune
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional

ALWAYS_KEEP = {"WARN", "ERROR", "PERF", "RUN"}
LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) \[r(\w+)\] (\w+)\s+(\S+) ?(.*)$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
FIELD_RE = re.compile(r"(\w+)=(\S+)")


def state_home() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")


def log_dir() -> Path:
    return Path(os.environ.get("HUSHNOTE_LOG_DIR") or state_home() / "hushnote" / "logs")


def max_bytes() -> int:
    return int(os.environ.get("LOG_MAX_KB") or 256) * 1024


def keep_days() -> int:
    return int(os.environ.get("LOG_KEEP_DAYS") or 14)


def day_file(day: Optional[date] = None) -> Path:
    return log_dir() / f"hushnote-{(day or date.today()).isoformat()}.log"


def clean(text: str, limit: int = 500) -> str:
    text = ANSI_RE.sub("", str(text))
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def event(level: str, comp: str, msg: str, **fields) -> None:
    """Append one line to today's log. Best effort: never raises."""
    try:
        level = level.upper()
        path = day_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        size = path.stat().st_size if path.exists() else 0
        cap = max_bytes()
        if size >= 2 * cap or (size >= cap and level not in ALWAYS_KEEP):
            return
        extra = " ".join(f"{k}={clean(v, 80).replace(' ', '_')}" for k, v in fields.items())
        run = os.environ.get("HN_RUN") or str(os.getpid())
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [r{run}] {level:<5} {comp} {clean(msg)}"
        if extra:
            line = clean(f"{line} {extra}", 600)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except OSError:
        pass


def notify(title: str, body: str = "", urgent: bool = False) -> None:
    """Desktop notification, best effort. HUSHNOTE_NOTIFY=0 turns it off."""
    if (os.environ.get("HUSHNOTE_NOTIFY") or "1").lower() in ("0", "false", "no", "off"):
        return
    if not shutil.which("notify-send") or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return
    cmd = ["notify-send", "--app-name=HushNote"]
    if urgent:
        cmd.append("--urgency=critical")
    try:
        subprocess.Popen(cmd + [clean(title, 120), clean(body, 300)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def prune(extra_dirs: Iterable[Path] = (), force: bool = False) -> int:
    """Delete logs older than LOG_KEEP_DAYS. Runs at most once a day unless forced."""
    removed = 0
    try:
        directory = log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        marker = directory / f".pruned-{date.today().isoformat()}"
        if marker.exists() and not force:
            return 0
        cutoff = date.today() - timedelta(days=keep_days())
        for f in directory.glob("hushnote-*.log"):
            m = re.match(r"hushnote-(\d{4})-(\d{2})-(\d{2})\.log$", f.name)
            if m and date(int(m.group(1)), int(m.group(2)), int(m.group(3))) < cutoff:
                f.unlink(missing_ok=True)
                removed += 1
        age = time.time() - keep_days() * 86400
        for d in extra_dirs:
            for f in Path(d).glob("*.log"):
                if f.stat().st_mtime < age:
                    f.unlink(missing_ok=True)
                    removed += 1
        for old in directory.glob(".pruned-*"):
            old.unlink(missing_ok=True)
        marker.touch()
    except OSError:
        pass
    return removed


def shrink_file(path: Path, head: int = 32 * 1024, tail: int = 192 * 1024) -> None:
    """Cut a big per-recording log down to its start and end (keeps errors near the end)."""
    try:
        size = path.stat().st_size
        if size <= head + tail:
            return
        with open(path, "rb") as f:
            first = f.read(head)
            f.seek(size - tail)
            last = f.read()
        path.write_bytes(first + b"\n... [cut by HushNote to keep logs small] ...\n" + last)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def parse(line: str):
    m = LINE_RE.match(line)
    if not m:
        return None
    day, clock, run, level, comp, rest = m.groups()
    return {"day": day, "time": clock, "run": run, "level": level, "comp": comp,
            "msg": rest, "fields": dict(FIELD_RE.findall(rest))}


def read_day(day: date) -> List[dict]:
    path = day_file(day)
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    return [p for p in (parse(l) for l in lines) if p]


def last_error(run: str, day: Optional[date] = None) -> str:
    """The most recent ERROR line of a run, as 'component message' (used for notifications)."""
    for rec in reversed(read_day(day or date.today())):
        if rec["run"] == str(run) and rec["level"] == "ERROR":
            return f"{rec['comp']}: {rec['msg']}"
    return ""


def num(fields: Dict[str, str], key: str) -> float:
    try:
        return float(fields.get(key, 0))
    except ValueError:
        return 0.0


def summarize_day(records: List[dict]) -> dict:
    s = {"runs": 0, "failed": 0, "errors": 0, "warns": 0, "tx_secs": 0.0, "tx_audio": 0.0,
         "claude_calls": 0, "tok_in": 0.0, "tok_cached": 0.0, "tok_out": 0.0, "cost": 0.0}
    for r in records:
        f = r["fields"]
        if r["level"] == "RUN":
            s["runs"] += 1
            s["failed"] += 0 if f.get("exit") == "0" else 1
        elif r["level"] == "ERROR":
            s["errors"] += 1
        elif r["level"] == "WARN":
            s["warns"] += 1
        elif r["level"] == "PERF" and r["comp"] == "transcribe":
            s["tx_secs"] += num(f, "secs")
            s["tx_audio"] += num(f, "audio_s")
        elif r["level"] == "PERF" and r["comp"] == "claude":
            s["claude_calls"] += 1
            s["tok_in"] += num(f, "in")
            s["tok_cached"] += num(f, "cached")
            s["tok_out"] += num(f, "out")
            s["cost"] += num(f, "cost")
    return s


def fmt_summary(days: int) -> str:
    rows = ["day         runs ok/fail  err warn  transcribe (time / audio = speed)   claude calls  tokens in+cached/out    cost"]
    for i in range(days - 1, -1, -1):
        d = date.today() - timedelta(days=i)
        recs = read_day(d)
        if not recs:
            continue
        s = summarize_day(recs)
        speed = f"{s['tx_secs'] / s['tx_audio']:.2f}x" if s["tx_audio"] else "-"
        tx = f"{s['tx_secs'] / 60:.1f}m / {s['tx_audio'] / 60:.1f}m = {speed}" if s["tx_audio"] else "-"
        rows.append(
            f"{d.isoformat()}  {s['runs'] - s['failed']:>3} / {s['failed']:<3}     {s['errors']:>3} {s['warns']:>4}  "
            f"{tx:<35} {s['claude_calls']:>7}      {int(s['tok_in'] + s['tok_cached']):>8}/{int(s['tok_out']):<8} "
            f"${s['cost']:.4f}")
    return "\n".join(rows) if len(rows) > 1 else "No log entries in that period."


def cmd_errors(days: int) -> str:
    out = []
    for i in range(days - 1, -1, -1):
        for r in read_day(date.today() - timedelta(days=i)):
            if r["level"] in ("WARN", "ERROR"):
                out.append(f"{r['day']} {r['time']} {r['level']:<5} {r['comp']} {r['msg']}")
    return "\n".join(out) if out else "No warnings or errors."


def main() -> int:
    parser = argparse.ArgumentParser(description="HushNote daily log")
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("show")
    p.add_argument("--day", help="YYYY-MM-DD (default today)")
    p.add_argument("--tail", type=int, default=60)
    p = sub.add_parser("errors")
    p.add_argument("--days", type=int, default=3)
    p = sub.add_parser("summary")
    p.add_argument("--days", type=int, default=7)
    sub.add_parser("path")
    p = sub.add_parser("prune")
    p.add_argument("--if-due", action="store_true", help="skip if already pruned today")
    p = sub.add_parser("event", help="append a line (used by the bash script)")
    p.add_argument("level")
    p.add_argument("comp")
    p.add_argument("msg")
    p = sub.add_parser("last-error")
    p.add_argument("run")
    args = parser.parse_args()

    if args.cmd in (None, "show"):
        day = date.fromisoformat(args.day) if getattr(args, "day", None) else date.today()
        path = day_file(day)
        if not path.exists():
            print(f"No log for {day}: {path}")
            return 1
        tail = getattr(args, "tail", 60)
        print("\n".join(path.read_text(errors="replace").splitlines()[-tail:]))
    elif args.cmd == "errors":
        print(cmd_errors(args.days))
    elif args.cmd == "summary":
        print(fmt_summary(args.days))
    elif args.cmd == "path":
        print(day_file())
    elif args.cmd == "prune":
        n = prune(extra_dirs=[state_home() / "hushnote" / "watch"], force=not args.if_due)
        print(f"removed {n} old files")
    elif args.cmd == "event":
        event(args.level, args.comp, args.msg)
    elif args.cmd == "last-error":
        print(last_error(args.run))
    return 0


if __name__ == "__main__":
    sys.exit(main())
