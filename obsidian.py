#!/usr/bin/env python3

"""
Obsidian integration for HushNote (standard library only).

  daily   print the path of the daily note for a date (read from the vault's own
          daily-notes settings, so folder and date format match what Obsidian uses)
  open    open that daily note in Obsidian (obsidian:// link), or --print its text
  export  write a finished summary into the vault as a note with frontmatter and a
          link back to the daily note

The vault is given with --vault or $OBSIDIAN_VAULT. Nothing is ever written outside
the meetings folder (default "Meetings"), and a note is only overwritten if HushNote
wrote it.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
from datetime import datetime, date
from pathlib import Path
from typing import Optional

MARKER = "source: hushnote"
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
TOKEN_RE = re.compile(r"\[[^\]]*\]|YYYY|YY|MMMM|MMM|MM|M|DD|D|dddd|ddd|dd|d")


def render_moment_format(fmt: str, d: date) -> str:
    """Render a moment.js date format (what Obsidian's daily notes use) for a date."""
    def sub(m: re.Match) -> str:
        t = m.group(0)
        if t.startswith("["):
            return t[1:-1]
        return {
            "YYYY": f"{d.year:04d}", "YY": f"{d.year % 100:02d}",
            "MMMM": MONTHS[d.month - 1], "MMM": MONTHS[d.month - 1][:3],
            "MM": f"{d.month:02d}", "M": str(d.month),
            "DD": f"{d.day:02d}", "D": str(d.day),
            "dddd": DAYS[d.weekday()], "ddd": DAYS[d.weekday()][:3],
            "dd": DAYS[d.weekday()][:2], "d": str((d.weekday() + 1) % 7),
        }[t]
    return TOKEN_RE.sub(sub, fmt)


def vault_path(arg: Optional[str] = None) -> Path:
    raw = arg or os.environ.get("OBSIDIAN_VAULT") or ""
    if not raw:
        raise SystemExit("No vault set: pass --vault or set OBSIDIAN_VAULT")
    path = Path(raw).expanduser()
    if not (path / ".obsidian").is_dir():
        raise SystemExit(f"Not an Obsidian vault (no .obsidian folder): {path}")
    return path


def daily_settings(vault: Path) -> dict:
    try:
        return json.loads((vault / ".obsidian" / "daily-notes.json").read_text())
    except (OSError, ValueError):
        return {}


def daily_note(vault: Path, d: date) -> Path:
    """Where Obsidian keeps the daily note for d (the file may not exist yet)."""
    cfg = daily_settings(vault)
    name = render_moment_format(cfg.get("format") or "YYYY-MM-DD", d)
    folder = (cfg.get("folder") or "").strip("/")
    return vault / folder / f"{name}.md" if folder else vault / f"{name}.md"


def parse_date(text: Optional[str]) -> date:
    if not text:
        return date.today()
    m = re.search(r"(\d{4})-?(\d{2})-?(\d{2})", text)
    if not m:
        raise SystemExit(f"Cannot read a date from: {text}")
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def parse_stamp(text: str, fallback: Optional[Path] = None) -> datetime:
    """Meeting start from a name like meeting_20261215_164800, else the file's mtime, else now."""
    m = re.search(r"(\d{8})_(\d{6})", text)
    if m:
        try:
            return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            pass
    if fallback and fallback.exists():
        return datetime.fromtimestamp(fallback.stat().st_mtime)
    return datetime.now()


def safe_filename(title: str, limit: int = 80) -> str:
    title = re.sub(r'[\\/:*?"<>|#^\[\]]', " ", title)
    title = re.sub(r"[\x00-\x1f\x7f]", " ", title)
    return re.sub(r"\s+", " ", title).strip(" .")[:limit] or "Meeting"


def yaml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)  # JSON strings are valid YAML


def build_note(summary: str, title: str, when: datetime, daily_link: str, transcript: str) -> str:
    lines = [
        "---",
        f"title: {yaml_str(title)}",
        f"date: {when:%Y-%m-%d}",
        f"time: {yaml_str(when.strftime('%H:%M'))}",
        "type: meeting",
        MARKER,
        "tags:",
        "  - meeting",
        "---",
        f"# {title}",
        "",
        summary.strip(),
        "",
        "---",
        f"Daily note: [[{daily_link}]]",
    ]
    if transcript:
        lines.append(f"Transcript: `{transcript}`")
    return "\n".join(lines) + "\n"


def export_note(vault: Path, summary_file: Path, title: str, stamp: str,
                meetings_dir: str = "Meetings", transcript: str = "") -> Path:
    when = parse_stamp(stamp, summary_file)
    title = title.strip() or "Meeting"
    folder = vault / meetings_dir
    folder.mkdir(parents=True, exist_ok=True)
    base = f"{when:%Y-%m-%d %H%M} {safe_filename(title)}"
    target = folder / f"{base}.md"
    n = 2
    # never overwrite something we did not write (or something the user edited into a different note)
    while target.exists() and MARKER not in target.read_text(errors="replace")[:600]:
        target = folder / f"{base} ({n}).md"
        n += 1
    daily_link = daily_note(vault, when.date()).stem
    target.write_text(build_note(summary_file.read_text(), title, when, daily_link, transcript))
    return target


def obsidian_uri(vault: Path, note: Path) -> str:
    rel = note.relative_to(vault).with_suffix("")
    return "obsidian://open?" + urllib.parse.urlencode(
        {"vault": vault.name, "file": str(rel)}, quote_via=urllib.parse.quote)


def main() -> int:
    parser = argparse.ArgumentParser(description="HushNote <-> Obsidian")
    parser.add_argument("--vault", help="Vault folder (default: $OBSIDIAN_VAULT)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("daily", help="print the daily note path if it exists")
    p.add_argument("--date", help="YYYYMMDD or YYYY-MM-DD (default: today)")

    p = sub.add_parser("open", help="open the daily note in Obsidian")
    p.add_argument("--date")
    p.add_argument("--print", action="store_true", dest="print_text", help="print the note instead of opening it")
    p.add_argument("--dry-run", action="store_true", help="print the obsidian:// link instead of opening it")

    p = sub.add_parser("export", help="write a summary into the vault")
    p.add_argument("summary", help="summary markdown file")
    p.add_argument("--title", default="")
    p.add_argument("--stamp", default="", help="name containing YYYYMMDD_HHMMSS (the meeting folder or file)")
    p.add_argument("--transcript", default="", help="transcript path to mention in the note")
    p.add_argument("--meetings-dir", default=os.environ.get("OBSIDIAN_MEETINGS_DIR") or "Meetings")

    args = parser.parse_args()
    vault = vault_path(args.vault)

    if args.cmd == "daily":
        note = daily_note(vault, parse_date(args.date))
        if not note.is_file():
            return 1
        print(note)
        return 0

    if args.cmd == "open":
        note = daily_note(vault, parse_date(args.date))
        if args.print_text:
            if not note.is_file():
                print(f"No daily note yet: {note}", file=sys.stderr)
                return 1
            print(note.read_text(), end="")
            return 0
        uri = obsidian_uri(vault, note)
        if args.dry_run:
            print(uri)
            return 0
        subprocess.run(["xdg-open", uri], check=False)
        print(f"Opening {note.name} in Obsidian", file=sys.stderr)
        return 0

    target = export_note(vault, Path(args.summary), args.title, args.stamp or args.summary,
                         args.meetings_dir, args.transcript)
    print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
