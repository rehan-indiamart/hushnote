import array
import json
import os
import random
import struct
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import live  # noqa: E402

os.environ["HUSHNOTE_NOTIFY"] = "0"
RATE = 1000


def header(rate=RATE, extra_chunk=True):
    """A WAV header the way ffmpeg leaves it while recording: unfinished sizes, a LIST chunk before data."""
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    lst = b"LIST" + struct.pack("<I", 6) + b"INFOab" if extra_chunk else b""
    return b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVE" + fmt + lst + b"data" + struct.pack("<I", 0xFFFFFFFF)


def tone(seconds, loud=True, seed=0):
    rnd = random.Random(seed)
    amp = 6000 if loud else 20
    return array.array("h", (rnd.randint(-amp, amp) for _ in range(int(seconds * RATE))))


def speech_with_gaps(gaps, total, seed=1):
    """Loud audio with silence at the given (start, length) seconds."""
    out = array.array("h")
    pos = 0.0
    for g_start, g_len in gaps:
        out += tone(g_start - pos, True, seed)
        out += tone(g_len, False, seed)
        pos = g_start + g_len
    out += tone(total - pos, True, seed)
    return out


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.wav = self.tmp / "meeting_1.wav"
        live.LOOKAHEAD_S = 5.0
        live.RETRY_PAUSE_S = 0
        live.MIN_NOTES_CHUNK_S = 0

    def write_growing(self, samples):
        if not self.wav.exists():
            self.wav.write_bytes(header())
        with open(self.wav, "ab") as f:
            f.write(samples.tobytes())

    def cfg(self, **kw):
        kw.setdefault("chunk_minutes", 0.5)
        kw.setdefault("poll", 0)
        return live.Config(self.wav, model="small", **kw)

    @staticmethod
    def fake_transcribe(calls):
        def fn(wav, model, language, threads):
            with __import__("wave").open(str(wav)) as w:
                secs = w.getnframes() / w.getframerate()
            calls.append((threads, round(secs)))
            return [{"start": 0.0, "end": 1.0, "text": f"first words of a {round(secs)}s chunk"},
                    {"start": secs - 2, "end": secs - 1, "text": "last words"}]
        return fn


class WavReaderTests(Fixture):
    def test_header_found_before_the_recorder_finishes(self):
        self.write_growing(tone(2))
        offset, rate = live.parse_wav_header(self.wav)
        self.assertEqual(rate, RATE)
        self.assertEqual(live.total_samples(self.wav, offset), 2 * RATE)

    def test_partial_header_is_not_ready(self):
        self.wav.write_bytes(header()[:20])
        self.assertIsNone(live.parse_wav_header(self.wav))
        self.assertIsNone(live.parse_wav_header(self.tmp / "missing.wav"))

    def test_stereo_is_refused(self):
        bad = bytearray(header())
        bad[22:24] = struct.pack("<H", 2)  # channel count
        self.wav.write_bytes(bytes(bad))
        with self.assertRaises(ValueError):
            live.parse_wav_header(self.wav)

    def test_quietest_point_lands_in_the_gap(self):
        samples = speech_with_gaps([(7.0, 1.0)], 15)
        cut = live.quietest_point(samples, RATE, 0, len(samples))
        self.assertTrue(7 * RATE <= cut <= 8 * RATE, cut)

    def test_all_loud_still_returns_a_point_inside_the_window(self):
        samples = tone(10)
        cut = live.quietest_point(samples, RATE, 1000, 1000 + len(samples))
        self.assertTrue(1000 < cut < 1000 + len(samples))


class FollowTests(Fixture):
    def test_after_recording_ends_chunks_are_cut_in_silences_and_merged_with_absolute_times(self):
        self.write_growing(speech_with_gaps([(31, 1.5), (62, 1.5)], 100))
        (self.tmp / "live.done").touch()
        calls = []
        self.assertEqual(live.follow(self.cfg(), self.fake_transcribe(calls), notes_fn=False), 0)
        self.assertEqual(len(calls), 3)
        chunks = live.done_chunks(self.tmp / "chunks")
        self.assertTrue(31 <= chunks[0]["end"] <= 32.5, chunks[0]["end"])
        self.assertTrue(62 <= chunks[1]["end"] <= 63.5, chunks[1]["end"])
        self.assertAlmostEqual(chunks[2]["end"], 100, delta=0.1)
        sidecar = json.loads((self.tmp / "meeting_1.segments.json").read_text())["segments"]
        starts = [s["start"] for s in sidecar]
        self.assertEqual(starts, sorted(starts))
        self.assertAlmostEqual(sidecar[2]["start"], chunks[1]["start"], delta=0.01)  # 2nd chunk's first words
        text = (self.tmp / "meeting_1.txt").read_text()
        self.assertEqual(text.count("last words"), 3)
        self.assertEqual(list((self.tmp / "chunks").glob("*.wav")), [])  # temporary audio removed

    def test_chunks_are_transcribed_while_the_recording_continues(self):
        calls, fed = [], {"n": 0}
        audio = speech_with_gaps([(31, 1.5), (62, 1.5)], 100)
        step = 10 * RATE

        def feed(_):  # each poll, another 10 s of the "meeting" has been recorded
            if fed["n"] * step < len(audio):
                self.write_growing(audio[fed["n"] * step:(fed["n"] + 1) * step])
                fed["n"] += 1
            else:
                (self.tmp / "live.done").touch()

        self.assertEqual(live.follow(self.cfg(live_threads=2, final_threads=4),
                                     self.fake_transcribe(calls), notes_fn=False, sleep=feed), 0)
        threads = [t for t, _ in calls]
        self.assertEqual(threads[0], 2)           # during the meeting: few threads
        self.assertEqual(threads[-1], 4)          # after it ended: everything
        self.assertGreaterEqual(threads.count(2), 2)
        self.assertAlmostEqual(sum(s for _, s in calls), 100, delta=2)

    def test_restart_resumes_after_finished_chunks(self):
        self.write_growing(speech_with_gaps([(31, 1.5)], 70))
        (self.tmp / "live.done").touch()
        chunks = self.tmp / "chunks"
        chunks.mkdir()
        (chunks / "chunk_000.json").write_text(json.dumps(
            {"index": 0, "start": 0.0, "end": 31.7, "segments": [{"start": 1.0, "end": 2.0, "text": "kept"}]}))
        calls = []
        self.assertEqual(live.follow(self.cfg(), self.fake_transcribe(calls), notes_fn=False), 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("kept", (self.tmp / "meeting_1.txt").read_text())

    def test_failed_chunk_gives_exit_3_and_leaves_the_recording(self):
        self.write_growing(tone(40))
        (self.tmp / "live.done").touch()

        def boom(*a):
            raise RuntimeError("model exploded")
        self.assertEqual(live.follow(self.cfg(), boom, notes_fn=False), 3)
        self.assertTrue(self.wav.exists())
        self.assertFalse((self.tmp / "meeting_1.txt").exists())

    def test_nothing_recorded_is_an_error_but_silence_is_not(self):
        (self.tmp / "live.done").touch()
        self.assertEqual(live.follow(self.cfg(), lambda *a: [], notes_fn=False), 1)  # no wav at all
        self.write_growing(tone(10, loud=False))
        self.assertEqual(live.follow(self.cfg(), lambda *a: [], notes_fn=False), 0)
        self.assertEqual((self.tmp / "meeting_1.txt").read_text(), "")

    def test_parent_dying_counts_as_the_end_of_the_recording(self):
        self.write_growing(tone(20))
        cfg = self.cfg(parent_pid=os.getppid() + 12345)  # not our parent -> the recorder's owner is gone
        calls = []
        self.assertEqual(live.follow(cfg, self.fake_transcribe(calls), notes_fn=False), 0)
        self.assertEqual(len(calls), 1)

    def test_cut_stays_near_the_target_even_with_a_huge_search_window(self):
        live.LOOKAHEAD_S = 30.0          # as large as the chunk itself
        self.write_growing(speech_with_gaps([(3, 1.0)], 80))   # a tempting silence right at the start
        offset, rate = live.parse_wav_header(self.wav)
        cut = live.choose_cut(self.wav, offset, rate, 0, 30 * RATE, 80 * RATE)
        self.assertGreaterEqual(cut, 22 * RATE)

    def test_notes_skip_short_chunks_stop_when_recording_ends_and_accept_none(self):
        live.MIN_NOTES_CHUNK_S = 120
        cfg = self.cfg()
        cfg.chunks_dir.mkdir()

        def chunk(i, start, end, segs=1):
            live.chunk_json(cfg.chunks_dir, i).write_text(json.dumps(
                {"index": i, "start": start, "end": end, "segments": [{"start": start, "end": end, "text": "x"}] * segs}))
        chunk(0, 0, 300)    # long enough
        chunk(1, 300, 330)  # too short
        chunk(2, 330, 700)  # would be asked, but the recording ends first
        asked = []
        state = {"stop": False}

        def notes(segs, a, b):
            asked.append(round(a))
            state["stop"] = True
            return "NONE"
        live._make_notes(cfg, notes, set(), stop=lambda: state["stop"])
        self.assertEqual(asked, [0])
        self.assertEqual(live.chunk_json(cfg.chunks_dir, 0).with_suffix(".notes.md").read_text().strip(), live.NOTHING)
        self.assertFalse(live.chunk_json(cfg.chunks_dir, 1).with_suffix(".notes.md").exists())

    def test_condensed_notes_start_after_the_threshold_and_survive_failures(self):
        audio = speech_with_gaps([(31, 1.5), (62, 1.5)], 100)
        seen, fed = [], {"n": 0}

        def notes(segments, start, end):
            seen.append(round(start))
            if len(seen) == 1:
                raise RuntimeError("claude offline")
            return f"- point from {round(start)}"

        def feed(_):
            if fed["n"] * 10 * RATE < len(audio):
                self.write_growing(audio[fed["n"] * 10 * RATE:(fed["n"] + 1) * 10 * RATE])
                fed["n"] += 1
            else:
                (self.tmp / "live.done").touch()

        cfg = self.cfg(notes_after_min=0.9)  # 54 s
        self.assertEqual(live.follow(cfg, self.fake_transcribe([]), notes_fn=notes, sleep=feed), 0)
        files = sorted(p.name for p in (self.tmp / "chunks").glob("*.notes.md"))
        self.assertEqual(files, ["chunk_001.notes.md", "chunk_002.notes.md"])  # chunk 0 failed once, never retried
        self.assertEqual(seen.count(seen[0]), 1)
        self.assertTrue((self.tmp / "meeting_1.txt").exists())


class PauseResumeTests(unittest.TestCase):
    def setUp(self):
        import subprocess
        self.tmp = Path(tempfile.mkdtemp())
        self.pidfile = self.tmp / "live.pid"
        # a stand-in follower: its command line contains "live.py", like the real one
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "live.py", "follow"])
        self.pidfile.write_text(str(self.proc.pid))
        self.addCleanup(lambda: (self.proc.kill(), self.proc.wait()))

    def wait_state(self, want):
        import time
        for _ in range(100):
            if live.process_state(self.proc.pid) in want:
                return True
            time.sleep(0.02)
        return False

    def test_pause_freezes_and_resume_continues(self):
        self.assertEqual(live.control("pause", self.pidfile), 0)
        self.assertTrue(self.wait_state("T"))
        self.assertEqual(live.control("pause", self.pidfile), 0)   # pausing twice is harmless
        self.assertEqual(live.control("resume", self.pidfile), 0)
        self.assertTrue(self.wait_state("SR"))

    def test_nothing_running_is_reported_not_signalled(self):
        self.pidfile.write_text("99999999")
        self.assertEqual(live.control("pause", self.pidfile), 1)
        self.pidfile.unlink()
        self.assertEqual(live.control("status", self.pidfile), 1)

    def test_a_reused_pid_is_not_touched(self):
        import subprocess
        other = subprocess.Popen(["sleep", "30"])   # alive, but not the live follower
        self.addCleanup(lambda: (other.kill(), other.wait()))
        self.pidfile.write_text(str(other.pid))
        self.assertEqual(live.control("pause", self.pidfile), 1)
        self.assertNotEqual(live.process_state(other.pid), "T")
