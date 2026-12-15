import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import summarize  # noqa: E402

# Fake `claude -p`: records every prompt it receives and answers like the real JSON output.
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys
prompt = sys.stdin.read()
d = os.environ["FAKE_DIR"]
n = len(os.listdir(d))
open(os.path.join(d, f"prompt{n}.txt"), "w").write(prompt)
open(os.path.join(d, f"args{n}.txt"), "w").write(" ".join(sys.argv[1:]))
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "auth":
    print(json.dumps({"is_error": True, "result": "Failed to authenticate: OAuth session expired"}))
    sys.exit(1)
if "reviewing a draft" in prompt:
    if mode == "review_fail":
        print(json.dumps({"is_error": True, "result": "overloaded"}))
        sys.exit(1)
    text = "## Summary\\nFINAL (31:00)"
else:
    text = "## Summary\\nDRAFT banter included (31:00) (00:10)"
print(json.dumps({"is_error": False, "result": text, "total_cost_usd": 0.001,
                  "usage": {"input_tokens": 10, "output_tokens": 5}}))
"""


def make_meeting(tmp: Path, with_segments=True):
    txt = tmp / "meeting_1.txt"
    txt.write_text("full plain text")
    if with_segments:
        # one segment every 30s for an hour, so a 31:00 citation has a clear neighbourhood
        segs = [{"start": i * 30.0, "end": i * 30.0 + 29, "text": f"um line number {i}"} for i in range(120)]
        (tmp / "meeting_1.segments.json").write_text(json.dumps({"segments": segs}))
    return txt


class SummarizeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.fake_dir = self.tmp / "calls"
        self.fake_dir.mkdir()
        self.bin = self.tmp / "fake_claude"
        self.bin.write_text(FAKE_CLAUDE)
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IEXEC)
        os.environ["FAKE_DIR"] = str(self.fake_dir)
        os.environ.pop("FAKE_MODE", None)
        os.environ["XDG_STATE_HOME"] = str(self.tmp / "state")
        os.environ["HUSHNOTE_NOTIFY"] = "0"  # the review-failure test must not pop a real desktop notification

    def run_cli(self, txt, *extra, mode=None):
        env = dict(os.environ)
        if mode:
            env["FAKE_MODE"] = mode
        out = self.tmp / "out.md"
        proc = subprocess.run(
            [sys.executable, str(ROOT / "summarize.py"), str(txt), "-b", "claude",
             "--claude-bin", str(self.bin), "-o", str(out), *extra],
            capture_output=True, text=True, env=env)
        return proc, out

    def prompts(self):
        return [p.read_text() for p in sorted(self.fake_dir.glob("prompt*.txt"))]

    def test_two_passes_and_review_gets_excerpts_not_whole_transcript(self):
        txt = make_meeting(self.tmp)
        proc, out = self.run_cli(txt, "--notes", str(self._notes("ship friday")), "--title", "Release sync")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("FINAL", out.read_text())
        draft_prompt, review_prompt = self.prompts()
        # draft: timestamped, filler removed, notes and title included
        self.assertIn("[31:00]", draft_prompt)
        self.assertNotIn("um line", draft_prompt)
        self.assertIn("ship friday", draft_prompt)
        self.assertIn("Release sync", draft_prompt)
        # review: only lines near the cited times (31:00 and 00:10), not the full hour
        self.assertIn("[31:00]", review_prompt)
        self.assertIn("[00:00]", review_prompt)
        self.assertNotIn("[45:00]", review_prompt)
        self.assertLess(len(review_prompt), len(draft_prompt))

    def make_chunks(self, with_notes=(0, 1)):
        """Three 20-minute chunks over make_meeting's hour of 30 s lines; notes only for `with_notes`."""
        d = self.tmp / "chunks"
        d.mkdir()
        for i in range(3):
            (d / f"chunk_{i:03d}.json").write_text(json.dumps(
                {"index": i, "start": i * 1200.0, "end": (i + 1) * 1200.0, "segments": []}))
            if i in with_notes:
                (d / f"chunk_{i:03d}.notes.md").write_text(f"- NOTE-FOR-CHUNK-{i} (0{i}:10)\n")
        return d

    def test_condensed_notes_replace_the_raw_transcript_of_their_chunks(self):
        txt = make_meeting(self.tmp)
        d = self.make_chunks()
        proc, out = self.run_cli(txt, "--chunks-dir", str(d))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        draft_prompt, review_prompt = self.prompts()
        self.assertIn("NOTE-FOR-CHUNK-0", draft_prompt)
        self.assertIn("NOTE-FOR-CHUNK-1", draft_prompt)
        self.assertNotIn("[10:00]", draft_prompt)          # inside chunk 0: only its notes are sent
        self.assertIn("[41:00]", draft_prompt)             # chunk 2 had no notes: raw transcript
        self.assertIn("Merge points that repeat", draft_prompt)
        self.assertIn("[31:00]", review_prompt)            # the review still checks the real transcript

    def test_chunks_without_any_notes_behave_like_a_normal_run(self):
        txt = make_meeting(self.tmp)
        d = self.make_chunks(with_notes=())
        proc, _ = self.run_cli(txt, "--chunks-dir", str(d))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        draft_prompt = self.prompts()[0]
        self.assertIn("[10:00]", draft_prompt)
        self.assertNotIn("condensed notes", draft_prompt)

    def test_chunk_notes_prompt_names_the_span_and_cites(self):
        lines = [(1300.0, "we agreed to ship on friday")]
        text = summarize.chunk_notes(lines, "21:40-31:50", "haiku", str(self.bin), "Release sync")
        self.assertTrue(text)
        prompt = self.prompts()[0]
        self.assertIn("21:40-31:50", prompt)
        self.assertIn("[21:40] we agreed to ship on friday", prompt)
        self.assertIn("(mm:ss)", prompt)

    def test_flags_keep_the_call_lean(self):
        txt = make_meeting(self.tmp)
        self.run_cli(txt)
        args = (self.fake_dir / "args0.txt").read_text()
        for flag in ("--tools", "--strict-mcp-config", "--disable-slash-commands",
                     "--no-session-persistence", "--model haiku", "--effort low"):
            self.assertIn(flag, args)

    def test_no_review_runs_one_call(self):
        txt = make_meeting(self.tmp)
        proc, out = self.run_cli(txt, "--no-review")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.prompts()), 1)
        self.assertIn("DRAFT", out.read_text())

    def test_without_sidecar_falls_back_to_plain_transcript(self):
        txt = make_meeting(self.tmp, with_segments=False)
        proc, out = self.run_cli(txt)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        draft_prompt, review_prompt = self.prompts()
        self.assertNotIn("(mm:ss)", draft_prompt)
        self.assertIn("full plain text", review_prompt)

    def test_review_failure_keeps_draft(self):
        txt = make_meeting(self.tmp)
        proc, out = self.run_cli(txt, mode="review_fail")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DRAFT", out.read_text())
        self.assertIn("review pass failed", proc.stderr)

    def test_auth_failure_exits_nonzero_with_hint_and_no_file(self):
        txt = make_meeting(self.tmp)
        proc, out = self.run_cli(txt, mode="auth")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("claude auth login", proc.stderr)
        self.assertFalse(out.exists())

    def test_missing_cli(self):
        txt = make_meeting(self.tmp)
        out = self.tmp / "o.md"
        proc = subprocess.run([sys.executable, str(ROOT / "summarize.py"), str(txt), "-b", "claude",
                               "--claude-bin", "/nonexistent/claude", "-o", str(out)],
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CLAUDE_BIN", proc.stderr)

    def test_several_notes_files_are_labelled_and_capped(self):
        txt = make_meeting(self.tmp)
        daily = self.tmp / "Tue 15 Dec, '26.md"
        daily.write_text("- ship friday\n" + "x" * 20000)
        mine = self._notes("decide vendor")
        proc, out = self.run_cli(txt, "--notes", str(daily), "--notes", str(mine))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        draft = self.prompts()[0]
        self.assertIn("[Tue 15 Dec, '26]", draft)
        self.assertIn("[notes]", draft)
        self.assertIn("decide vendor", draft)
        self.assertIn("ignore the rest", draft)
        self.assertLess(draft.count("x"), 12100)

    def _notes(self, text):
        p = self.tmp / "notes.md"
        p.write_text(text)
        return p


class HelperTests(unittest.TestCase):
    def test_empty_sections_are_dropped_but_real_ones_kept(self):
        text = ("## Summary\nWe chose Zenith.\n\n## Decisions\n- Pick Zenith. (01:00)\n\n"
                "## Action Items\nNo action items were stated.\n\n"
                "## Participants\n- Not clearly identified by name in the transcript, so this section is omitted.\n")
        out = summarize.drop_empty_sections(text)
        self.assertIn("## Summary", out)
        self.assertIn("Pick Zenith", out)
        self.assertNotIn("Action Items", out)
        self.assertNotIn("Participants", out)

    def test_participants_with_names_survive(self):
        out = summarize.drop_empty_sections("## Participants\n- Priya\n- Rahul\n")
        self.assertIn("Priya", out)

    def test_compact_lines_group_and_clean(self):
        segs = [{"start": 0, "text": " Um, hello "}, {"start": 10, "text": "world"}, {"start": 40, "text": "next"}]
        lines = summarize.compact_lines(segs, window=30)
        self.assertEqual(lines[0], (0.0, "hello world"))
        self.assertEqual(lines[1][1], "next")

    def test_excerpts_cover_neighbours_without_duplicates(self):
        lines = [(i * 30.0, f"l{i}") for i in range(10)]
        out = summarize.excerpts_for("a (02:00) b (02:10)", lines)
        self.assertEqual(out.count("l4"), 1)
        self.assertIn("l3", out)
        self.assertIn("l5", out)
        self.assertNotIn("l8", out)


if __name__ == "__main__":
    unittest.main()
