import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import hnlog  # noqa: E402


class LogTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = {k: os.environ.get(k) for k in
                      ("HUSHNOTE_LOG_DIR", "LOG_MAX_KB", "LOG_KEEP_DAYS", "HN_RUN", "HUSHNOTE_NOTIFY")}
        os.environ["HUSHNOTE_LOG_DIR"] = str(self.tmp / "logs")
        os.environ["LOG_MAX_KB"] = "1"          # 1 KB so caps are easy to hit
        os.environ["LOG_KEEP_DAYS"] = "3"
        os.environ["HN_RUN"] = "4242"

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def lines(self):
        return hnlog.day_file().read_text().splitlines()


class WriteTests(LogTestCase):
    def test_line_format_and_fields(self):
        hnlog.event("perf", "claude", "call", **{"in": 12, "model": "claude haiku"})
        line = self.lines()[0]
        rec = hnlog.parse(line)
        self.assertEqual((rec["level"], rec["comp"], rec["run"]), ("PERF", "claude", "4242"))
        self.assertEqual(rec["fields"]["in"], "12")
        self.assertEqual(rec["fields"]["model"], "claude_haiku")  # spaces cannot break key=value parsing

    def test_long_multiline_and_ansi_text_is_flattened_and_cut(self):
        hnlog.event("INFO", "x", "a\nb \x1b[31mred\x1b[0m " + "z" * 2000)
        (line,) = self.lines()
        self.assertNotIn("\x1b", line)
        self.assertLessEqual(len(line), 700)

    def test_cap_drops_info_first_then_everything(self):
        for i in range(60):
            hnlog.event("INFO", "x", f"info line {i} " + "p" * 40)
        size_after_info = hnlog.day_file().stat().st_size
        self.assertLessEqual(size_after_info, 1024 + 200)          # INFO stopped at the cap
        hnlog.event("ERROR", "x", "important failure")
        self.assertIn("important failure", hnlog.day_file().read_text())  # errors still get in
        for i in range(200):
            hnlog.event("ERROR", "x", f"error spam {i} " + "q" * 40)
        self.assertLessEqual(hnlog.day_file().stat().st_size, 2048 + 200)  # hard stop at twice the cap

    def test_file_is_private(self):
        hnlog.event("INFO", "x", "hello")
        self.assertEqual(stat.S_IMODE(hnlog.day_file().stat().st_mode), 0o600)

    def test_unwritable_log_dir_never_raises(self):
        os.environ["HUSHNOTE_LOG_DIR"] = "/proc/nope/logs"
        hnlog.event("ERROR", "x", "cannot write")  # must simply return


class RetentionTests(LogTestCase):
    def test_prune_removes_only_old_files_and_runs_once_a_day(self):
        d = hnlog.log_dir()
        d.mkdir(parents=True)
        old = d / f"hushnote-{(date.today() - timedelta(days=10)).isoformat()}.log"
        recent = d / f"hushnote-{(date.today() - timedelta(days=1)).isoformat()}.log"
        old.write_text("x")
        recent.write_text("x")
        self.assertEqual(hnlog.prune(), 1)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        old.write_text("x")
        self.assertEqual(hnlog.prune(), 0)        # already pruned today
        self.assertEqual(hnlog.prune(force=True), 1)

    def test_prune_also_cleans_extra_dirs_by_age(self):
        extra = self.tmp / "watch"
        extra.mkdir()
        stale, fresh = extra / "old.log", extra / "new.log"
        stale.write_text("x")
        fresh.write_text("x")
        long_ago = time.time() - 10 * 86400
        os.utime(stale, (long_ago, long_ago))
        hnlog.prune(extra_dirs=[extra], force=True)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_shrink_keeps_head_and_tail(self):
        big = self.tmp / "big.log"
        big.write_bytes(b"HEAD" + b"." * 500_000 + b"TAIL-ERROR")
        hnlog.shrink_file(big)
        data = big.read_bytes()
        self.assertLess(len(data), 240 * 1024)
        self.assertTrue(data.startswith(b"HEAD"))
        self.assertTrue(data.endswith(b"TAIL-ERROR"))
        small = self.tmp / "small.log"
        small.write_text("tiny")
        hnlog.shrink_file(small)
        self.assertEqual(small.read_text(), "tiny")


class ReadTests(LogTestCase):
    def setUp(self):
        super().setUp()
        os.environ["LOG_MAX_KB"] = "256"

    def test_last_error_is_per_run(self):
        hnlog.event("ERROR", "summarize", "first problem")
        os.environ["HN_RUN"] = "7"
        hnlog.event("ERROR", "transcribe", "other run")
        os.environ["HN_RUN"] = "4242"
        hnlog.event("ERROR", "summarize", "second problem")
        self.assertEqual(hnlog.last_error("4242"), "summarize: second problem")
        self.assertEqual(hnlog.last_error("7"), "transcribe: other run")
        self.assertEqual(hnlog.last_error("999"), "")

    def test_summary_and_errors(self):
        hnlog.event("PERF", "transcribe", "x", secs=60, audio_s=600)
        hnlog.event("PERF", "transcribe", "x", secs=30, audio_s=300)
        hnlog.event("PERF", "claude", "call", **{"in": 10, "cached": 1500, "out": 300, "cost": "0.0005"})
        hnlog.event("PERF", "claude", "call", **{"in": 10, "cached": 1700, "out": 280, "cost": "0.0005"})
        hnlog.event("RUN", "main", "x", cmd="full", exit=0)
        hnlog.event("RUN", "main", "x", cmd="full", exit=1)
        hnlog.event("ERROR", "summarize", "Claude call failed")
        hnlog.event("WARN", "summarize", "review failed")
        s = hnlog.summarize_day(hnlog.read_day(date.today()))
        self.assertEqual((s["runs"], s["failed"], s["errors"], s["warns"]), (2, 1, 1, 1))
        self.assertEqual(s["tx_audio"], 900)
        self.assertEqual(s["claude_calls"], 2)
        self.assertAlmostEqual(s["cost"], 0.001)
        text = hnlog.fmt_summary(1)
        self.assertIn("0.10x", text)          # 90s of work for 900s of audio
        self.assertIn("Claude call failed", hnlog.cmd_errors(1))
        self.assertIn("review failed", hnlog.cmd_errors(1))

    def test_empty_period(self):
        self.assertIn("No log entries", hnlog.fmt_summary(2))


class BashTests(LogTestCase):
    """The real script: a failing command must be logged and produce a notification."""

    def run_script(self, *args, extra_env=None):
        bindir = self.tmp / "bin"
        bindir.mkdir(exist_ok=True)
        calls = self.tmp / "notify_calls.txt"
        fake = bindir / "notify-send"
        fake.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{calls}"\n')
        fake.chmod(0o755)
        env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", DISPLAY=":99",
                   XDG_STATE_HOME=str(self.tmp / "state"), LOG_MAX_KB="256")
        env.pop("HN_RUN", None)
        env["HUSHNOTE_NOTIFY"] = "1"  # goes to the fake notify-send above, never the real one
        env.update(extra_env or {})
        proc = subprocess.run([str(ROOT / "hushnote"), *args], capture_output=True, text=True, env=env)
        sent = calls.read_text() if calls.exists() else ""
        return proc, sent

    def test_failed_step_is_logged_and_notified(self):
        proc, sent = self.run_script("summarize", str(self.tmp / "missing.txt"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("HushNote: summarize failed", sent)
        self.assertIn("Transcription file not found", sent)
        self.assertIn("--urgency=critical", sent)
        log = hnlog.day_file().read_text()
        self.assertIn("ERROR summarize Transcription file not found", log)
        self.assertIn("RUN   main cmd=summarize exit=1", log)

    def test_notifications_can_be_switched_off(self):
        proc, sent = self.run_script("summarize", str(self.tmp / "missing.txt"),
                                     extra_env={"HUSHNOTE_NOTIFY": "0"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(sent, "")
        self.assertIn("RUN   main cmd=summarize exit=1", hnlog.day_file().read_text())

    def test_bash_logger_obeys_the_same_caps(self):
        script = (
            'eval "$(sed -n \'/^hn_log() {/,/^}/p\' "$HN_SCRIPT")"\n'
            'for i in $(seq 100); do hn_log INFO t "info $i ................................"; done\n'
            'hn_log ERROR t "kept error"\n'
            'for i in $(seq 300); do hn_log ERROR t "spam $i ................................"; done\n'
        )
        env = dict(os.environ, HN_SCRIPT=str(ROOT / "hushnote"), HN_RUN="1", LOG_MAX_KB="1")
        subprocess.run(["bash", "-c", script], env=env, check=True)
        text = hnlog.day_file().read_text()
        self.assertIn("kept error", text)
        self.assertLessEqual(hnlog.day_file().stat().st_size, 2048 + 120)
        self.assertEqual(hnlog.parse(text.splitlines()[0])["comp"], "t")
        self.assertEqual(stat.S_IMODE(hnlog.day_file().stat().st_mode), 0o600)

    def test_log_command_shows_the_log(self):
        self.run_script("summarize", str(self.tmp / "missing.txt"), extra_env={"HUSHNOTE_NOTIFY": "0"})
        proc, _ = self.run_script("log", "errors", "--days", "1")
        self.assertIn("Transcription file not found", proc.stdout)


if __name__ == "__main__":
    unittest.main()
