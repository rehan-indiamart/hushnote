import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import obsidian  # noqa: E402


def make_vault(tmp: Path, settings=None) -> Path:
    vault = tmp / "Vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / ".obsidian" / "daily-notes.json").write_text(
        json.dumps(settings if settings is not None else {"format": "ddd DD MMM, 'YY", "folder": "Daily Logs"}))
    return vault


class FormatTests(unittest.TestCase):
    def test_users_daily_format(self):
        self.assertEqual(obsidian.render_moment_format("ddd DD MMM, 'YY", date(2026, 12, 15)), "Tue 15 Dec, '26")
        self.assertEqual(obsidian.render_moment_format("ddd DD MMM, 'YY", date(2026, 12, 2)), "Wed 02 Dec, '26")

    def test_other_common_formats(self):
        d = date(2026, 3, 7)
        self.assertEqual(obsidian.render_moment_format("YYYY-MM-DD", d), "2026-03-07")
        self.assertEqual(obsidian.render_moment_format("dddd, MMMM D, YYYY", d), "Saturday, March 7, 2026")
        self.assertEqual(obsidian.render_moment_format("YYYY [week] M", d), "2026 week 3")


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.vault = make_vault(self.tmp)

    def test_daily_note_path_uses_vault_settings(self):
        self.assertEqual(obsidian.daily_note(self.vault, date(2026, 12, 15)),
                         self.vault / "Daily Logs" / "Tue 15 Dec, '26.md")

    def test_default_format_when_no_settings(self):
        vault = make_vault(self.tmp / "x", settings={})
        self.assertEqual(obsidian.daily_note(vault, date(2026, 12, 15)), vault / "2026-12-15.md")

    def test_not_a_vault(self):
        with self.assertRaises(SystemExit):
            obsidian.vault_path(str(self.tmp))

    def test_export_writes_frontmatter_and_backlink(self):
        summary = self.tmp / "s.md"
        summary.write_text("## Summary\nDecided.\n")
        out = obsidian.export_note(self.vault, summary, 'Q3: vendor/sync', "meeting_20261215_164800",
                                   transcript="/data/m.txt")
        self.assertEqual(out.parent, self.vault / "Meetings")
        self.assertEqual(out.name, "2026-12-15 1648 Q3 vendor sync.md")
        text = out.read_text()
        self.assertTrue(text.startswith("---\ntitle: \"Q3: vendor/sync\"\n"))
        self.assertIn("date: 2026-12-15", text)
        self.assertIn('time: "16:48"', text)
        self.assertIn("source: hushnote", text)
        self.assertIn("## Summary\nDecided.", text)
        self.assertIn("Daily note: [[Tue 15 Dec, '26]]", text)
        self.assertIn("Transcript: `/data/m.txt`", text)

    def test_rerun_overwrites_own_note_but_never_a_users_note(self):
        summary = self.tmp / "s.md"
        summary.write_text("v1")
        first = obsidian.export_note(self.vault, summary, "Sync", "meeting_20261215_164800")
        summary.write_text("v2")
        again = obsidian.export_note(self.vault, summary, "Sync", "meeting_20261215_164800")
        self.assertEqual(first, again)
        self.assertIn("v2", again.read_text())
        first.write_text("my own handwritten note")  # user replaced it
        third = obsidian.export_note(self.vault, summary, "Sync", "meeting_20261215_164800")
        self.assertNotEqual(third, first)
        self.assertEqual(first.read_text(), "my own handwritten note")
        self.assertTrue(third.name.endswith("(2).md"))

    def test_hostile_title_cannot_escape_the_folder(self):
        summary = self.tmp / "s.md"
        summary.write_text("x")
        out = obsidian.export_note(self.vault, summary, "../../etc/evil\n---\nfoo", "meeting_20261215_164800")
        self.assertEqual(out.parent, self.vault / "Meetings")
        self.assertNotIn("/", out.name)

    def test_obsidian_uri(self):
        note = self.vault / "Daily Logs" / "Tue 15 Dec, '26.md"
        self.assertEqual(obsidian.obsidian_uri(self.vault, note),
                         "obsidian://open?vault=Vault&file=Daily%20Logs%2FTue%2015%20Dec%2C%20%2726")

    def test_stamp_parsing(self):
        self.assertEqual(obsidian.parse_stamp("a/meeting_20261215_164800.txt"), datetime(2026, 12, 15, 16, 48))


class CliTests(unittest.TestCase):
    def run_cli(self, vault, *args):
        return subprocess.run([sys.executable, str(ROOT / "obsidian.py"), "--vault", str(vault), *args],
                              capture_output=True, text=True)

    def test_daily_missing_then_present(self):
        tmp = Path(tempfile.mkdtemp())
        vault = make_vault(tmp)
        self.assertEqual(self.run_cli(vault, "daily", "--date", "20261215").returncode, 1)
        note = vault / "Daily Logs" / "Tue 15 Dec, '26.md"
        note.parent.mkdir()
        note.write_text("- bot feedback\n")
        res = self.run_cli(vault, "daily", "--date", "20261215")
        self.assertEqual(res.stdout.strip(), str(note))
        shown = self.run_cli(vault, "open", "--print", "--date", "2026-12-15")
        self.assertEqual(shown.stdout, "- bot feedback\n")

    def test_dry_run_prints_link(self):
        vault = make_vault(Path(tempfile.mkdtemp()))
        res = self.run_cli(vault, "open", "--dry-run", "--date", "20261215")
        self.assertTrue(res.stdout.startswith("obsidian://open?vault=Vault&file=Daily%20Logs%2F"))


if __name__ == "__main__":
    unittest.main()
