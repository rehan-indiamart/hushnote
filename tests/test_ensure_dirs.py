import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def extract(name):
    """The shell function `name` from the hushnote script, plus the small helpers it calls."""
    text = (ROOT / "hushnote").read_text().splitlines()
    out, keep = [], False
    for line in text:
        if line.startswith(f"{name}() {{"):
            keep = True
        if keep:
            out.append(line)
            if line == "}":
                break
    return "\n".join(out)


class EnsureDirsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.calls = self.tmp / "calls.txt"
        self.home = self.tmp / "home"
        self.home.mkdir()

    def fake_udisksctl(self, mounts_dir=None):
        """A udisksctl that 'mounts' by creating the missing directory's parent as a writable folder."""
        script = self.bin / "udisksctl"
        body = f'#!/bin/bash\necho "$@" >> {self.calls}\n'
        if mounts_dir:
            body += f'mkdir -p "{mounts_dir}"\n'
        script.write_text(body)
        script.chmod(script.stat().st_mode | stat.S_IEXEC)

    def run_ensure(self, **env):
        code = f'''
hn_log() {{ echo "LOG $1 $3" >> {self.tmp}/log.txt; }}
hn_notify() {{ echo "NOTIFY $1" >> {self.tmp}/log.txt; }}
{extract("ensure_dirs")}
ensure_dirs
echo "RECORDINGS_DIR=${{RECORDINGS_DIR:-}}"
echo "HF_HOME=${{HF_HOME-unset}}"
'''
        full_env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home), **env}
        proc = subprocess.run(["bash", "-c", code], capture_output=True, text=True, env=full_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        values = dict(l.split("=", 1) for l in proc.stdout.splitlines() if "=" in l)
        log = (self.tmp / "log.txt").read_text() if (self.tmp / "log.txt").exists() else ""
        return values, log

    def blocked(self):
        # a path whose parent is a regular file can never be created, like a drive that is not mounted
        (self.tmp / "file").write_text("x")
        return str(self.tmp / "file" / "recordings")

    def test_a_writable_folder_is_left_alone(self):
        target = str(self.tmp / "ok" / "rec")
        values, log = self.run_ensure(RECORDINGS_DIR=target)
        self.assertEqual(values["RECORDINGS_DIR"], target)
        self.assertTrue(Path(target).is_dir())
        self.assertEqual(log, "")

    def test_unwritable_folder_falls_back_and_warns(self):
        values, log = self.run_ensure(RECORDINGS_DIR=self.blocked())
        fallback = str(self.home / ".local/share/hushnote/recordings")
        self.assertEqual(values["RECORDINGS_DIR"], fallback)
        self.assertTrue(Path(fallback).is_dir())
        self.assertIn("LOG WARN", log)
        self.assertIn("NOTIFY HushNote: recordings drive unavailable", log)

    def test_mount_is_tried_first_and_the_folder_is_kept_when_it_works(self):
        target = self.tmp / "later" / "rec"
        (self.tmp / "later").write_text("x")  # blocked until 'mounted'
        script = self.bin / "udisksctl"
        script.write_text(f'#!/bin/bash\necho "$@" >> {self.calls}\nrm -f "{self.tmp}/later"\n')
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        values, log = self.run_ensure(RECORDINGS_DIR=str(target), RECORDINGS_MOUNT="/dev/disk/by-label/data")
        self.assertEqual(values["RECORDINGS_DIR"], str(target))
        self.assertIn("mount -b /dev/disk/by-label/data", self.calls.read_text())
        self.assertNotIn("WARN", log)

    def test_failed_mount_still_falls_back(self):
        self.fake_udisksctl()  # records the call but mounts nothing
        values, log = self.run_ensure(RECORDINGS_DIR=self.blocked(), RECORDINGS_MOUNT="/dev/disk/by-label/data")
        self.assertIn("mount -b", self.calls.read_text())
        self.assertTrue(values["RECORDINGS_DIR"].endswith("hushnote/recordings"))

    def test_unwritable_model_cache_is_dropped(self):
        values, log = self.run_ensure(RECORDINGS_DIR=str(self.tmp / "rec"), HF_HOME=self.blocked())
        self.assertEqual(values["HF_HOME"], "unset")
        self.assertIn("model cache", log)
