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
if "the user's own notes" in prompt and "Meeting notes:" in prompt:
    if mode == "notes_fail":
        print(json.dumps({"is_error": True, "result": "overloaded"}))
        sys.exit(1)
    text = "## Summary\\nRECONCILED (31:00)"
elif "reviewing a draft" in prompt:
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
        proc, out = self.run_cli(txt, "--title", "Release sync")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("FINAL", out.read_text())
        draft_prompt, review_prompt = self.prompts()
        # draft: timestamped, filler removed, title included
        self.assertIn("[31:00]", draft_prompt)
        self.assertNotIn("um line", draft_prompt)
        self.assertIn("Release sync", draft_prompt)
        # review: only lines near the cited times (31:00 and 00:10), not the full hour
        self.assertIn("[31:00]", review_prompt)
        self.assertIn("[00:00]", review_prompt)
        self.assertNotIn("[45:00]", review_prompt)
        self.assertLess(len(review_prompt), len(draft_prompt))

    def test_user_notes_come_last_and_never_reach_the_draft_or_review(self):
        txt = make_meeting(self.tmp)
        proc, out = self.run_cli(txt, "--notes", str(self._notes("ship friday")))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        draft_prompt, review_prompt, notes_prompt = self.prompts()
        self.assertNotIn("ship friday", draft_prompt)
        self.assertNotIn("ship friday", review_prompt)
        self.assertIn("ship friday", notes_prompt)
        self.assertIn("FINAL", notes_prompt)               # it edits the reviewed notes, not the draft
        self.assertIn("from your notes", notes_prompt)
        self.assertIn("RECONCILED", out.read_text())

    def test_user_name_is_passed_to_the_notes_step(self):
        txt = make_meeting(self.tmp)
        os.environ["HUSHNOTE_USER_NAME"] = "Asha"
        try:
            proc, _ = self.run_cli(txt, "--notes", str(self._notes("call vendor")))
        finally:
            os.environ.pop("HUSHNOTE_USER_NAME", None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("written by Asha", self.prompts()[-1])

    def test_notes_step_failure_keeps_the_reviewed_notes(self):
        txt = make_meeting(self.tmp)
        proc, out = self.run_cli(txt, "--notes", str(self._notes("ship friday")), mode="notes_fail")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("FINAL", out.read_text())
        self.assertIn("keeping the notes as they are", proc.stderr)

    def test_poor_transcript_gets_a_banner(self):
        txt = self.tmp / "meeting_1.txt"
        txt.write_text("text")
        segs = [{"start": i * 20.0, "end": i * 20.0 + 19, "text": "ठीक है ये बात ठीक है"} for i in range(150)]
        (self.tmp / "meeting_1.segments.json").write_text(json.dumps({"segments": segs}))
        proc, out = self.run_cli(txt)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Transcript quality", out.read_text())
        self.assertIn("00:00-49:59", out.read_text())

    def test_good_transcript_has_no_banner(self):
        txt = self.tmp / "meeting_1.txt"
        txt.write_text("text")
        segs = [{"start": i * 10.0, "end": i * 10.0 + 9, "text": "this is a normal sentence of english speech"}
                for i in range(300)]
        (self.tmp / "meeting_1.segments.json").write_text(json.dumps({"segments": segs}))
        proc, out = self.run_cli(txt)
        self.assertNotIn("Transcript quality", out.read_text())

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
        last = self.prompts()[-1]
        self.assertIn("[Tue 15 Dec, '26]", last)
        self.assertIn("[notes]", last)
        self.assertIn("decide vendor", last)
        self.assertIn("ignore anything about other meetings", last)
        self.assertLess(last.count("x"), 12100)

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


class HealthTests(unittest.TestCase):
    def seg(self, start, text, length=20.0):
        return {"start": start, "end": start + length, "text": text}

    def test_healthy_speech_is_fine(self):
        segs = [self.seg(i * 10.0, "this is a normal sentence of english speech here") for i in range(240)]
        self.assertEqual(summarize.transcript_health(segs), [])

    def test_a_long_devanagari_stretch_is_flagged_but_a_short_one_is_not(self):
        good = [self.seg(i * 10.0, "this is a normal sentence of english speech here") for i in range(60)]
        bad = [self.seg(600 + i * 10.0, "यह बात ठीक है ये क्या है") for i in range(90)]
        flagged = summarize.transcript_health(good + bad)
        self.assertEqual(flagged, [(600.0, 1510.0)])
        short = [self.seg(600 + i * 10.0, "यह बात ठीक है ये क्या है") for i in range(20)]
        self.assertEqual(summarize.transcript_health(good + short), [])

    def test_long_near_silence_is_flagged(self):
        segs = [self.seg(i * 10.0, "ok") for i in range(0, 130, 10)] + [
            self.seg(1300 + i * 5.0, "this is a normal sentence of english speech here") for i in range(100)]
        self.assertEqual(summarize.transcript_health(segs)[0][0], 0.0)

    def test_banner_names_the_spans(self):
        self.assertIn("10:00-25:00", summarize.quality_banner([(600.0, 1500.0)]))
        self.assertEqual(summarize.quality_banner([]), "")


class AcceptReconciledTests(unittest.TestCase):
    BEFORE = "## Summary\nOne (01:00)\n\n## Discussion\n- Point A is long enough to matter here (02:00)\n- Point B too (03:00)\n"

    def test_a_faithful_edit_is_accepted_and_leading_text_dropped(self):
        after = "# Fri 18 Dec\n" + self.BEFORE + "- From my notes _(from your notes)_\n"
        out = summarize.accept_reconciled(self.BEFORE, after)
        self.assertTrue(out.startswith("## Summary"))
        self.assertIn("from your notes", out)

    def test_a_much_shorter_rewrite_is_rejected(self):
        self.assertEqual(summarize.accept_reconciled(self.BEFORE, "## Summary\nOne (01:00)"), "")

    def test_lost_citations_are_rejected(self):
        after = self.BEFORE.replace("(02:00)", "").replace("(03:00)", "") + "padding " * 30
        self.assertEqual(summarize.accept_reconciled(self.BEFORE, after), "")

    def test_no_heading_is_rejected(self):
        self.assertEqual(summarize.accept_reconciled(self.BEFORE, "just prose " * 40), "")
