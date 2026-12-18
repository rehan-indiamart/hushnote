#!/usr/bin/env python3

"""
Meeting summarization script.

Backends:
  ollama  Local model through Ollama (default, fully offline).
  claude  Headless Claude Code CLI (`claude -p`). Two passes: a draft that cites
          transcript timestamps, then a review that drops banter and anything
          the cited excerpts do not support. Only text is sent, never audio.

Takes transcription text and generates meeting notes, summaries, and action items.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

try:
    import hnlog
except ImportError:  # logging is optional
    hnlog = None


def log_event(level: str, msg: str, **fields) -> None:
    if hnlog:
        hnlog.event(level, "summarize", msg, **fields)


DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_CLAUDE_MODEL = "haiku"

SUMMARY_PROMPT = """You are an assistant that writes concise meeting notes from transcripts.

Produce the following sections using markdown headings:

## Summary
2-3 sentences covering what the meeting was about and what was concluded.

## Discussion
Bullet points of the main topics covered. Be specific, not generic.

## Decisions
Key decisions or conclusions reached. Omit this section if none were made.

## Action Items
A markdown checklist of concrete next steps that were explicitly agreed on, with owner and deadline if mentioned. Only include items that were clearly committed to — not vague intentions or possibilities. Omit this section entirely if there are no real action items.

## Participants
Names or roles of identifiable speakers, if mentioned.

Transcription:
{transcription}

Use markdown headings and bullet points. Do not wrap your response in a code block."""


# ---------------------------------------------------------------------------
# Claude backend: draft + review
# ---------------------------------------------------------------------------

CLAUDE_SYSTEM = (
    "You turn meeting transcripts into concise, accurate notes. "
    "Reply with markdown only, no preamble and no code fences."
)

DRAFT_PROMPT = """Write meeting notes from the transcript below.
{meta}
Rules:
- Ignore small talk, greetings, jokes, audio or connection trouble, scheduling chatter and anything unrelated to the meeting's purpose.
- Be specific. Prefer names, numbers and concrete outcomes over generic phrasing.
- Never write a section only to say it is empty: omit it instead.
- Only list an action item if someone clearly committed to it. Include owner and deadline when stated.
- Speakers are not labelled: attribute something to a person only when the text makes clear who said it.
- The transcript can mishear names and product words; if unsure of a spelling, keep it as written.
{cite_rule}{extra_rules}
Use exactly these sections (omit Decisions or Action Items if there are none):
## Summary
2-3 sentences: what the meeting was about and what was concluded.
## Discussion
Bullets of the substantive topics.
## Decisions
Bullets.
## Action Items
- [ ] Task (owner, deadline)
## Participants
Names of people who clearly took part, only if stated. Omit this section if unsure.

Transcript:
{transcript}
"""

REVIEW_PROMPT = """You are reviewing a draft of meeting notes. Edit it and return the final notes.
{meta}
Edit rules:
- Remove banter, greetings, tooling or connection chatter, repeated points and anything off-topic.
- Remove or correct any claim that the source excerpts do not support. Do not add new topics.
- Keep an action item only if someone clearly committed to it; make sure it has an owner when one is stated.
- If a discussion point or action item is plausible but unclear, keep it and append (unclear) rather than guessing.
- In Participants keep only people who clearly took part; drop the section if unsure.
- Keep the same sections and the (mm:ss) citations on bullets that have them.
- Return only the final notes.

Draft:
{draft}

Source {source_label}:
{source}
"""

RECONCILE_PROMPT = """Below are meeting notes written from a transcript, and the user's own notes. \
Return the final notes. The transcript can be incomplete or mishear names, so the user's notes fill gaps.
{meta}{user_line}
Rules:
- Keep the same sections, bullets and (mm:ss) citations. Do not drop or rewrite points that come from the transcript.
- Add a point from the user's own notes only when it relates to this meeting and the notes do not already cover it. \
End such a point with _(from your notes)_. Put it in the section where it fits (Discussion, Decisions or Action Items).
- If the user's notes contradict a point, keep the point and append (conflicts with your notes).
- The transcript can mishear names. Where the user's notes name a person, company or product that the meeting notes
  spell or hear differently (including a company name heard as a different word), use the user's name everywhere.
- Use the user's notes to give full names, but list someone under Participants only if the notes below say they took part.
- A daily note covers the whole day: ignore anything about other meetings. Do not invent anything.
- Return only the final notes, starting with the "## Summary" heading: no title, date or other text from the user's notes.

Meeting notes:
{draft}

<notes>
{user_notes}
</notes>
"""

QUALITY_BANNER = (
    "> [!warning] Transcript quality\n"
    "> The recording was transcribed poorly for {spans}. Notes for those parts are missing or unreliable.\n\n")

DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")


def transcript_health(segments, window: float = 300.0, min_run: float = 600.0):
    """Stretches of the recording that transcribed badly, as [(start_s, end_s)].

    A window is weak when it holds almost no words or most of its segments come out as Devanagari
    (what Whisper does to Hinglish when it drifts). Only runs of at least `min_run` seconds count, so a
    short pause or break is not flagged.
    """
    if not segments:
        return []
    end = max(float(s.get("end", s["start"])) for s in segments)
    weak = []
    w = 0.0
    while w < end:
        part = [s for s in segments if w <= float(s["start"]) < w + window]
        words = sum(len(str(s["text"]).split()) for s in part)
        dev = sum(1 for s in part if DEVANAGARI_RE.search(str(s["text"])))
        span = min(window, end - w)
        # Only a window that is almost silent for its whole length is skipped: a real quiet stretch has
        # the same signature as a failed one, so require a long run before flagging it.
        bad = (part and dev / len(part) > 0.3) or words / (span / 60.0) < 15
        weak.append(bool(bad))
        w += window
    runs, i = [], 0
    while i < len(weak):
        if weak[i]:
            j = i
            while j < len(weak) and weak[j]:
                j += 1
            start, stop = i * window, min(j * window, end)
            if stop - start >= min_run:
                runs.append((start, stop))
            i = j
        else:
            i += 1
    return runs


def accept_reconciled(before: str, after: str) -> str:
    """The notes-step output if it kept what it was given, else '' (a small model sometimes rewrites too much).

    Anything before the first "## " heading is dropped. The result must keep at least 80% of the length and
    nine in ten of the (mm:ss) citations of the notes it started from.
    """
    m = re.search(r"^## ", after, re.MULTILINE)
    if not m:
        return ""
    after = after[m.start():].strip()
    if len(after) < 0.8 * len(before.strip()):
        return ""
    cites = set(CITE_RE.findall(before))
    if cites and len(cites & set(CITE_RE.findall(after))) < 0.9 * len(cites):
        return ""
    return after


def quality_banner(runs) -> str:
    if not runs:
        return ""
    spans = ", ".join(f"{fmt_ts(a)}-{fmt_ts(b)}" for a, b in runs)
    return QUALITY_BANNER.format(spans=spans)


PARTIAL_RULE = (
    "- The text below mixes condensed notes of earlier parts of the meeting with the raw transcript of "
    "the rest. Merge points that repeat across parts, and keep the (mm:ss) timestamps already on them.\n"
)

CHUNK_PROMPT = """These are notes for one part ({span}) of a longer meeting; other parts are handled separately.
{meta}
Rules:
- Ignore small talk, greetings, jokes, audio or connection trouble and anything unrelated to the meeting's purpose.
- Be specific: names, numbers, concrete outcomes. Do not pad.
- Only list an action item if someone clearly committed to it; include owner and deadline when stated.
- End every bullet with the (mm:ss) timestamp of the transcript line it comes from, e.g. (12:30).
- If nothing in this part is substantive (only chatter, audio trouble or unintelligible text), reply with exactly: NONE
- Otherwise reply with bullets under these headings and omit a heading with nothing under it:
### Topics
### Decisions
### Action items

Transcript part:
{transcript}
"""

CITE_RULE = (
    "- End each Discussion, Decision and Action Item bullet with the (mm:ss) timestamp "
    "of the transcript line it comes from, e.g. (12:30). Use only timestamps that appear in the transcript.\n"
)

FILLER_RE = re.compile(r"\b(?:um+|uh+|uhm+|erm+|hmm+)\b[,.]?\s*", re.IGNORECASE)
CITE_RE = re.compile(r"\((\d{1,3}):(\d{2})\)")


def clean_text(text: str) -> str:
    """Drop filler words and collapse whitespace."""
    return re.sub(r"[ \t]+", " ", FILLER_RE.sub("", text)).strip()


def fmt_ts(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def load_segments(txt_path: Path):
    """Return Whisper segments from the <stem>.segments.json sidecar, or None."""
    sidecar = txt_path.with_suffix(".segments.json")
    if not sidecar.exists():
        return None
    try:
        data = json.loads(sidecar.read_text())
    except (OSError, ValueError):
        return None
    segments = data.get("segments") if isinstance(data, dict) else data
    if not segments:
        return None
    return [s for s in segments if isinstance(s, dict) and "start" in s and "text" in s]


def compact_lines(segments, window: float = 30.0):
    """Group segments into ~window-second lines: [(start_seconds, text)]."""
    lines, start, buf = [], None, []
    for seg in segments:
        text = clean_text(str(seg["text"]))
        if not text:
            continue
        if start is not None and float(seg["start"]) - start >= window:
            lines.append((start, " ".join(buf)))  # this segment opens the next line
            start, buf = None, []
        if start is None:
            start = float(seg["start"])
        buf.append(text)
    if buf:
        lines.append((start if start is not None else 0.0, " ".join(buf)))
    return lines


def render_lines(lines) -> str:
    return "\n".join(f"[{fmt_ts(t)}] {text}" for t, text in lines)


def excerpts_for(draft: str, lines, context: int = 1) -> str:
    """Transcript lines near each (mm:ss) citation in the draft, in order, without repeats."""
    if not lines:
        return ""
    wanted = set()
    for m in CITE_RE.finditer(draft):
        t = int(m.group(1)) * 60 + int(m.group(2))
        # last line starting at or before t
        idx = 0
        for i, (start, _) in enumerate(lines):
            if start <= t:
                idx = i
            else:
                break
        for j in range(max(0, idx - context), min(len(lines), idx + context + 1)):
            wanted.add(j)
    return render_lines([lines[j] for j in sorted(wanted)])


EMPTY_BODY_RE = re.compile(
    r"\b(omit|omitted|none|n/a|not (clearly )?(identified|stated|mentioned|specified|named)|"
    r"no (decisions?|action items?|participants?|names?|one))\b", re.IGNORECASE)


def drop_empty_sections(text: str) -> str:
    """Remove Decisions / Action Items / Participants sections that only say they are empty."""
    out, section, body = [], None, []

    def flush():
        keep = True
        if section and section.strip().lower() in ("decisions", "action items", "participants"):
            content = [l for l in body if l.strip()]
            keep = not (1 <= len(content) <= 2 and all(EMPTY_BODY_RE.search(l) for l in content))
        if keep:
            out.extend(([f"## {section}"] if section else []) + body)

    for line in text.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            flush()
            section, body = m.group(1), []
        else:
            body.append(line)
    flush()
    return "\n".join(out).strip()


def chunk_notes(lines, span: str, model: str, claude_bin: str, title: str = "") -> str:
    """Condensed, cited notes for one part of a long meeting (one Claude call)."""
    return _strip_code_fence(run_claude(
        CHUNK_PROMPT.format(span=span, meta=meta_block(title), transcript=render_lines(lines)),
        model, claude_bin))


def load_chunk_parts(chunks_dir):
    """[(start_s, end_s, notes or None)] for the chunks that finished transcribing, in order."""
    parts = []
    for p in sorted(Path(chunks_dir).glob("chunk_*.json")):
        try:
            info = json.loads(p.read_text())
            notes_file = p.with_suffix(".notes.md")
            notes = notes_file.read_text().strip() if notes_file.is_file() else ""
            parts.append((float(info["start"]), float(info["end"]), notes or None))
        except (OSError, ValueError, KeyError):
            continue
    return parts


def source_with_partials(lines, parts) -> str:
    """Condensed notes where a chunk has them, raw transcript lines for everything else."""
    out, covered = [], set()
    for start, end, notes in parts:
        span = f"{fmt_ts(start)}-{fmt_ts(end)}"
        if notes:
            out.append(f"### {span} (condensed notes)\n{notes}")
            covered.update(i for i, (t, _) in enumerate(lines) if start <= t < end)
        else:
            idx = [i for i, (t, _) in enumerate(lines) if start <= t < end]
            covered.update(idx)
            if idx:
                out.append(f"### {span} (transcript)\n{render_lines([lines[i] for i in idx])}")
    rest = [lines[i] for i in range(len(lines)) if i not in covered]
    if rest:
        out.append(f"### other (transcript)\n{render_lines(rest)}")
    return "\n\n".join(out)


def meta_block(title: str) -> str:
    return f"Meeting title: {title}\n" if title else ""


def read_notes(paths, limit: int = 12000) -> str:
    """Join note files (labelled by file name), each capped so a huge note cannot blow up the prompt."""
    parts = []
    for path in paths or []:
        p = Path(path)
        if p.is_file():
            text = p.read_text(errors="replace").strip()
            if text:
                parts.append(f"[{p.stem}]\n{text[:limit]}")
    return "\n\n".join(parts)


def run_claude(prompt: str, model: str, claude_bin: str, timeout: int = 600) -> str:
    """Run one headless, tool-less Claude call and return the text result."""
    state_dir = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "hushnote" / "claude-cwd"
    state_dir.mkdir(parents=True, exist_ok=True)  # empty cwd: no CLAUDE.md or project context gets loaded
    cmd = [
        claude_bin, "-p",
        "--model", model,
        "--tools", "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--setting-sources", "",
        "--system-prompt", CLAUDE_SYSTEM,
        "--output-format", "json",
    ]
    # Extended thinking inflated output tokens ~3-4x for this task (measured), so default to low effort.
    # HUSHNOTE_CLAUDE_EFFORT=low|medium|high|xhigh|max, or "default" to leave the CLI's own setting.
    effort = (os.environ.get("HUSHNOTE_CLAUDE_EFFORT") or "low").lower()
    if effort != "default":
        cmd += ["--effort", effort]
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, input=prompt, text=True, capture_output=True,
                              timeout=timeout, cwd=state_dir)
    except FileNotFoundError:
        raise RuntimeError(f"Claude CLI not found: {claude_bin} (set CLAUDE_BIN)")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Claude call timed out after {timeout}s")

    try:
        data = json.loads(proc.stdout)
    except ValueError:
        # stdout may hold model text derived from the transcript, so only stderr is ever reported
        raise RuntimeError(f"Unexpected Claude output (exit {proc.returncode}): {proc.stderr[:200] or 'no error text'}")

    if proc.returncode != 0 or data.get("is_error"):
        msg = str(data.get("result") or proc.stderr or "unknown error")[:300]
        hint = " Run `claude auth login` once in a terminal." if "authenticate" in msg.lower() or "oauth" in msg.lower() else ""
        raise RuntimeError(f"Claude call failed: {msg}.{hint}")

    usage = data.get("usage") or {}
    cached = (usage.get("cache_read_input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0)
    cost = data.get("total_cost_usd", 0) or 0
    print(
        f"  tokens in={usage.get('input_tokens', 0)} cached={cached} out={usage.get('output_tokens', 0)}"
        f" cost=${cost:.4f}",
        file=sys.stderr,
    )
    if hnlog:
        hnlog.event("PERF", "claude", "call", **{
            "in": usage.get("input_tokens", 0), "cached": cached, "out": usage.get("output_tokens", 0),
            "cost": f"{cost:.5f}", "secs": f"{time.monotonic() - started:.1f}", "model": model})
    return str(data.get("result", ""))


def summarize_claude(
    transcription_file: Path,
    transcription: str,
    model: str,
    claude_bin: str,
    notes: str = "",
    title: str = "",
    review: bool = True,
    chunks_dir=None,
) -> dict:
    segments = load_segments(transcription_file)
    lines = compact_lines(segments) if segments else []
    cited = bool(lines)
    transcript = render_lines(lines) if cited else clean_text(transcription)
    extra_rules = ""
    parts = load_chunk_parts(chunks_dir) if chunks_dir and cited else []
    if any(notes for _, _, notes in parts):
        # Long meeting that was condensed while it was still running: the draft starts from those notes
        transcript = source_with_partials(lines, parts)
        extra_rules = PARTIAL_RULE
        print(f"Using condensed notes for {sum(1 for p in parts if p[2])} of {len(parts)} parts.", file=sys.stderr)

    print(f"Drafting notes with Claude ({model})...", file=sys.stderr)
    draft = _strip_code_fence(run_claude(
        DRAFT_PROMPT.format(
            meta=meta_block(title),
            cite_rule=CITE_RULE if cited else "",
            extra_rules=extra_rules,
            transcript=transcript,
        ),
        model, claude_bin,
    ))
    result = {"summary": draft, "draft": draft}
    final = ""
    if review:
        final = _review(draft, lines, cited, transcript, title, model, claude_bin)
        if final:
            result["summary"] = drop_empty_sections(final)

    # Last step: the user's own notes fill gaps and fix names, after the transcript has had its say
    if notes.strip():
        print("Checking against your notes...", file=sys.stderr)
        try:
            user = os.environ.get("HUSHNOTE_USER_NAME", "").strip()
            user_line = (f"The notes are written by {user}, who is in the meeting: first-person items in "
                         f"the user's notes are {user}'s.\n") if user else ""
            merged = _strip_code_fence(run_claude(
                RECONCILE_PROMPT.format(meta=meta_block(title), user_line=user_line,
                                        draft=result["summary"], user_notes=notes.strip()),
                model, claude_bin))
            kept = accept_reconciled(result["summary"], merged)
            if kept:
                result["summary"] = drop_empty_sections(kept)
            else:
                print("Warning: the notes step dropped content, keeping the notes without it.", file=sys.stderr)
                log_event("WARN", "notes step output rejected (dropped content), reviewed notes kept")
        except RuntimeError as e:
            print(f"Warning: could not check against your notes, keeping the notes as they are. {e}", file=sys.stderr)
            log_event("WARN", f"notes pass failed, notes kept: {e}")

    runs = transcript_health(segments) if segments else []
    if runs:
        spans = ", ".join(f"{fmt_ts(a)}-{fmt_ts(b)}" for a, b in runs)
        log_event("WARN", f"transcript quality is low for {spans}")
        if hnlog:
            hnlog.notify("HushNote: poor transcript", f"Parts of the recording ({spans}) transcribed badly.")
        result["summary"] = quality_banner(runs) + result["summary"]
    return result


def _review(draft, lines, cited, transcript, title, model, claude_bin) -> str:
    """The banter / unsupported-claims pass. Returns the edited notes, or '' to keep the draft."""

    # Review sees only the cited excerpts when timestamps exist, else the whole transcript.
    source = excerpts_for(draft, lines) if cited else transcript
    label = "excerpts" if cited and source else "transcript"
    if not source:
        source, label = transcript, "transcript"

    print("Reviewing draft (removing banter and unsupported points)...", file=sys.stderr)
    try:
        final = _strip_code_fence(run_claude(
            REVIEW_PROMPT.format(
                meta=meta_block(title),
                draft=draft,
                source_label=label,
                source=source,
            ),
            model, claude_bin,
        ))
    except RuntimeError as e:
        print(f"Warning: review pass failed, keeping the draft. {e}", file=sys.stderr)
        log_event("WARN", f"review pass failed, draft kept: {e}")
        if hnlog:
            hnlog.notify("HushNote: review pass failed", "The draft summary was kept without review.")
        return ""
    return final


# ---------------------------------------------------------------------------
# Ollama backend
# ---------------------------------------------------------------------------

def query_ollama(prompt: str, model: str = "llama3.1:8b", ollama_url: str = DEFAULT_OLLAMA_URL) -> str:
    """
    Query Ollama API for text generation

    Args:
        prompt: The prompt to send
        model: Model name to use
        ollama_url: Ollama API URL

    Returns:
        Generated text response
    """
    try:
        import requests
    except ImportError:
        print("Error: requests library not installed", file=sys.stderr)
        print("Install with: pip install requests", file=sys.stderr)
        sys.exit(1)

    try:
        response = requests.post(
            f"{ollama_url}/api/generate",
            json={
                "model": model,
                "prompt": prompt,
                "stream": False
            },
            timeout=300  # 5 minute timeout
        )
        response.raise_for_status()
        return response.json()["response"]
    except requests.exceptions.RequestException as e:
        print(f"Error querying Ollama: {e}", file=sys.stderr)
        log_event("ERROR", f"Ollama request failed: {e}")
        sys.exit(1)


def load_transcription(file_path: str) -> str:
    """Load transcription from file (supports .txt, .json)"""
    path = Path(file_path)

    if not path.exists():
        print(f"Error: Transcription file not found: {file_path}", file=sys.stderr)
        sys.exit(1)

    if path.suffix == ".json":
        data = json.loads(path.read_text())
        return data.get("text", "")
    else:
        return path.read_text()


def summarize_meeting(
    transcription: str,
    model: str,
    ollama_url: str,
) -> dict:
    """Generate meeting notes from a transcription in a single Ollama call."""
    print(f"Generating meeting summary using {model}...", file=sys.stderr)

    text = query_ollama(
        SUMMARY_PROMPT.format(transcription=transcription),
        model=model,
        ollama_url=ollama_url,
    )

    return {"summary": _strip_code_fence(text)}


def _strip_code_fence(text: str) -> str:
    """Strip wrapping code fences that models sometimes add around markdown output."""
    # Match optional language tag: ```markdown or ```md or just ```
    text = text.strip()
    text = re.sub(r"^```[a-z]*\n", "", text)
    text = re.sub(r"\n```$", "", text)
    return text.strip()


def save_summary(result: dict, output_file: str, format: str):
    """Save summary in specified format."""
    output_path = Path(output_file)

    if format in ("txt", "md"):
        output_path.write_text(result["summary"] + "\n")
    elif format == "json":
        output_path.write_text(json.dumps(result, indent=2))

    print(f"Summary saved to: {output_path}", file=sys.stderr)


def env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


def main():
    parser = argparse.ArgumentParser(description="Summarize meeting transcription (Ollama or Claude)")
    parser.add_argument("transcription_file", help="Path to transcription file (.txt or .json)")
    parser.add_argument("-m", "--model", default="llama3.1:8b",
                       help="Ollama model to use (default: llama3.1:8b)")
    parser.add_argument("-u", "--ollama-url", default=DEFAULT_OLLAMA_URL,
                       help=f"Ollama API URL (default: {DEFAULT_OLLAMA_URL})")
    parser.add_argument("-f", "--format", default="md",
                       choices=["txt", "md", "json"],
                       help="Output format (default: md)")
    parser.add_argument("-o", "--output",
                       help="Output file (default: transcription_file_summary.md)")
    parser.add_argument("-b", "--backend", choices=["ollama", "claude"],
                       default=os.environ.get("SUMMARIZER", "ollama") or "ollama",
                       help="Summarizer backend (default: $SUMMARIZER or ollama)")
    parser.add_argument("--claude-model",
                       default=os.environ.get("CLAUDE_MODEL") or DEFAULT_CLAUDE_MODEL,
                       help=f"Claude model alias for the claude backend (default: {DEFAULT_CLAUDE_MODEL})")
    parser.add_argument("--claude-bin", default=os.environ.get("CLAUDE_BIN") or "claude",
                       help="Claude CLI executable (default: claude)")
    parser.add_argument("--notes", action="append", default=[],
                       help="File with your own notes (claude backend); repeat for several, e.g. a daily note")
    parser.add_argument("--title", default="", help="Meeting title (claude backend)")
    parser.add_argument("--chunks-dir", default=None,
                       help="Folder of live-transcription chunks; their condensed notes seed the draft (claude backend)")
    parser.add_argument("--no-review", action="store_true",
                       default=not env_flag("SUMMARY_REVIEW", True),
                       help="Skip the review pass (claude backend)")

    args = parser.parse_args()

    # Load transcription
    transcription = load_transcription(args.transcription_file)

    if not transcription.strip():
        print("Error: Transcription is empty", file=sys.stderr)
        log_event("ERROR", "transcription is empty (no speech detected?)")
        sys.exit(1)

    # Determine output file
    if args.output:
        output_file = args.output
    else:
        trans_path = Path(args.transcription_file)
        suffix = ".md" if args.format == "md" else f".{args.format}"
        output_file = trans_path.with_name(f"{trans_path.stem}_summary{suffix}")

    # Generate summary
    try:
        if args.backend == "claude":
            notes = read_notes(args.notes)
            result = summarize_claude(
                Path(args.transcription_file),
                transcription,
                model=args.claude_model,
                claude_bin=args.claude_bin,
                notes=notes,
                title=args.title,
                review=not args.no_review,
                chunks_dir=args.chunks_dir,
            )
        else:
            result = summarize_meeting(
                transcription,
                model=args.model,
                ollama_url=args.ollama_url,
            )

        # Save results
        save_summary(result, output_file, args.format)

        print("\nSummarization complete!", file=sys.stderr)

    except Exception as e:
        print(f"Error during summarization: {e}", file=sys.stderr)
        log_event("ERROR", f"{e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
