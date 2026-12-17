import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import watch  # noqa: E402

os.environ["HUSHNOTE_NOTIFY"] = "0"  # tests must never pop real desktop notifications


def stream(binary, app="", corked=False):
    return {
        "corked": corked,
        "properties": {"application.process.binary": binary, "application.name": app},
    }


CFG = watch.Config(start_after=10, end_after=30, interval=5)


class DetectTests(unittest.TestCase):
    def detect(self, streams, titles):
        return watch.detect_call(watch.parse_streams(json.dumps(streams)), titles, CFG)

    def test_meet_in_browser_needs_call_title(self):
        s = [stream("chrome", "Google Chrome input")]
        call = self.detect(s, ["Meet - abc-defg-hij - Google Chrome", "Notes"])
        self.assertIsNotNone(call)
        self.assertEqual(call.title, "abc-defg-hij")
        self.assertIsNone(self.detect(s, ["Saudul, Tharun - Chat - Google Chrome"]))

    def test_browser_without_mic_stream_is_not_a_call(self):
        self.assertIsNone(self.detect([], ["Meet - abc-defg-hij - Google Chrome"]))

    def test_native_zoom(self):
        call = self.detect([stream("zoom")], ["Zoom Meeting", "Notes"])
        self.assertEqual(call.app, "zoom")
        self.assertEqual(call.title, "Zoom Meeting")

    def test_native_app_without_window_title_falls_back(self):
        self.assertEqual(self.detect([stream("slack")], []).title, "Slack call")

    def test_own_recorder_and_corked_streams_ignored(self):
        titles = ["Meet - abc-defg-hij - Google Chrome"]
        self.assertIsNone(self.detect([stream("ffmpeg"), stream("pw-record")], titles))
        self.assertIsNone(self.detect([stream("zoom", corked=True)], titles))

    def test_title_is_sanitised_and_truncated(self):
        s = [stream("firefox")]
        call = self.detect(s, ["Meet - " + "x" * 200 + "\x07 - Mozilla Firefox"])
        self.assertLessEqual(len(call.title), 80)
        self.assertNotIn("\x07", call.title)

    def test_parse_windows(self):
        text = "0x01  0 host Meet - a-b-c - Google Chrome\n0x02 -1 host Desktop\nbroken"
        self.assertEqual(watch.parse_windows(text), ["Meet - a-b-c - Google Chrome", "Desktop"])

    def test_bad_json(self):
        self.assertEqual(watch.parse_streams("not json"), [])


class FakePrompt:
    def __init__(self, answers):
        self.answers = list(answers)
        self.cancelled = False

    def poll(self):
        return self.answers.pop(0) if self.answers else None

    def cancel(self):
        self.cancelled = True


class FakeNotifier:
    def __init__(self, answers_by_title):
        self.answers = answers_by_title
        self.asked, self.infos, self.urgent = [], [], []

    def ask(self, title, body, actions, timeout_s):
        self.asked.append((title, body, actions))
        return FakePrompt(self.answers.get(title, []))

    def info(self, title, body, urgent=False):
        self.infos.append((title, body))
        if urgent:
            self.urgent.append((title, body))


class FakeRecording:
    def __init__(self, title):
        self.title, self.code, self.stopping = title, None, False
        self.log_path = Path("/tmp/fake.log")

    def poll(self):
        return self.code

    def stop(self):
        self.stopping = True
        self.code = 0  # pipeline finishes immediately in the fake

    def summary_path(self):
        return "/notes/meeting_summary.md"

    handled = False
    shrunk = False

    def handled_failure(self):
        return self.handled

    def shrink_log(self):
        self.shrunk = True


class Harness:
    def __init__(self, answers, cfg=None):
        self.now = 0.0
        self.call = None
        self.notifier = FakeNotifier(answers)
        self.recordings = []
        self.external = False

        def factory(title):
            r = FakeRecording(title)
            self.recordings.append(r)
            return r

        self.w = watch.Watcher(cfg or CFG, probe=lambda: self.call, notifier=self.notifier,
                               recorder_factory=factory, external=lambda: self.external,
                               clock=lambda: self.now)

    def step(self, seconds, call="keep"):
        if call != "keep":
            self.call = call
        self.now += seconds
        self.w.tick()


MEET = watch.Call("chrome", "Standup")


class StateMachineTests(unittest.TestCase):
    def test_prompts_only_after_call_persists(self):
        h = Harness({"Call detected: record it?": ["record"]})
        h.step(0, MEET)
        h.step(5)
        self.assertEqual(h.notifier.asked, [])
        h.step(6)  # 11s since first seen
        self.assertEqual(len(h.notifier.asked), 1)
        self.assertEqual(h.notifier.asked[0][1], "Standup")
        h.step(1)  # answer arrives
        self.assertEqual(h.w.state, watch.RECORDING)
        self.assertEqual(h.recordings[0].title, "Standup")

    def test_brief_mic_use_never_prompts(self):
        h = Harness({})
        h.step(0, MEET)
        h.step(5, None)
        h.step(20)
        self.assertEqual(h.notifier.asked, [])

    def test_ignore_means_no_repeat_until_call_ends(self):
        h = Harness({"Call detected: record it?": ["ignore"]})
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        self.assertEqual(h.w.state, watch.IGNORED)
        for _ in range(10):
            h.step(5)
        self.assertEqual(len(h.notifier.asked), 1)
        h.step(5, None)
        h.step(31)
        self.assertEqual(h.w.state, watch.IDLE)

    def test_dismissed_prompt_counts_as_ignore(self):
        h = Harness({"Call detected: record it?": [""]})
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        self.assertEqual(h.w.state, watch.IGNORED)
        self.assertEqual(h.recordings, [])

    def test_does_not_prompt_when_another_recording_runs(self):
        h = Harness({})
        h.external = True
        h.step(0, MEET)
        h.step(60)
        self.assertEqual(h.notifier.asked, [])

    def test_end_of_call_asks_then_stops_and_reports(self):
        h = Harness({"Call detected: record it?": ["record"], "Call ended": ["stop"]})
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        self.assertEqual(h.w.state, watch.RECORDING)
        h.step(5, None)
        h.step(10)  # call gone for 15s: not over yet
        self.assertEqual([t for t, *_ in h.notifier.asked], ["Call detected: record it?"])
        h.step(20)  # 35s: over -> asks
        self.assertEqual(h.notifier.asked[-1][0], "Call ended")
        h.step(1)   # answer: stop
        self.assertTrue(h.recordings[0].stopping)
        h.step(1)   # fake pipeline already finished
        self.assertEqual(h.w.state, watch.IDLE)  # free to notice the next call
        self.assertIn(("Meeting notes ready", "/notes/meeting_summary.md"), h.notifier.infos)

    def call_ended(self, answers):
        h = Harness({"Call detected: record it?": ["record"], "Call ended": answers})
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        h.step(5, None)
        h.step(40)  # call over -> asks
        self.assertEqual(h.notifier.asked[-1][0], "Call ended")
        return h

    def test_no_answer_stops_after_the_grace_period(self):
        h = self.call_ended([])
        h.step(5)
        self.assertFalse(h.recordings[0].stopping)   # still waiting for an answer
        h.step(6)
        self.assertTrue(h.recordings[0].stopping)    # 11 s with no answer: ended by default
        self.assertTrue(h.notifier.asked and h.w.state == watch.IDLE)

    def test_dismissing_the_prompt_also_stops(self):
        h = self.call_ended([""])
        h.step(1)
        self.assertTrue(h.recordings[0].stopping)

    def test_keep_recording_continues_and_asks_again_later(self):
        h = self.call_ended(["keep"])
        h.step(1)
        self.assertFalse(h.recordings[0].stopping)
        for _ in range(8):   # 14 minutes: quiet
            h.step(105)
        self.assertEqual([t for t, *_ in h.notifier.asked].count("Call ended"), 1)
        self.assertFalse(h.recordings[0].stopping)
        h.notifier.answers["Call ended"] = []   # this time nobody answers
        h.step(120)          # past 15 minutes: asks again
        self.assertEqual([t for t, *_ in h.notifier.asked].count("Call ended"), 2)
        h.step(11)           # and unanswered, it stops
        self.assertTrue(h.recordings[0].stopping)

    def test_a_call_that_returns_after_keep_gets_a_fresh_question(self):
        h = self.call_ended(["keep"])
        h.step(1)
        h.step(5, MEET)       # people are back on the call
        h.step(5, None)
        h.step(40)            # and it ends again, long before the 15 minutes
        self.assertEqual([t for t, *_ in h.notifier.asked].count("Call ended"), 2)

    def test_auto_stop(self):
        cfg = watch.Config(start_after=10, end_after=30, auto_stop=True)
        h = Harness({"Call detected: record it?": ["record"]})
        h.w.cfg = cfg
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        h.step(5, None)
        h.step(40)
        self.assertTrue(h.recordings[0].stopping)
        self.assertNotIn("Call ended", [t for t, *_ in h.notifier.asked])

    def test_call_resuming_cancels_end_prompt(self):
        h = Harness({"Call detected: record it?": ["record"], "Call ended": []})
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        h.step(5, None)
        h.step(40)
        prompt = h.w.end_prompt
        self.assertIsNotNone(prompt)
        h.step(5, MEET)
        self.assertTrue(prompt.cancelled)
        self.assertIsNone(h.w.end_prompt)

    def finish_with(self, code, summary, handled):
        h = Harness({"Call detected: record it?": ["record"]})
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        rec = h.recordings[0]
        rec.code, rec.handled = code, handled
        rec.summary_path = lambda: summary
        h.step(1)
        return h, rec

    def test_failure_the_pipeline_did_not_report_is_notified_urgently(self):
        h, rec = self.finish_with(1, "", handled=False)
        self.assertEqual(len(h.notifier.urgent), 1)
        self.assertIn("failed", h.notifier.urgent[0][0])
        self.assertTrue(rec.shrunk)

    def test_failure_the_pipeline_already_reported_is_not_notified_twice(self):
        h, _ = self.finish_with(1, "", handled=True)
        self.assertEqual(h.notifier.urgent, [])

    def test_success_notifies_once_without_alarm(self):
        h, _ = self.finish_with(0, "/notes/x_summary.md", handled=True)
        self.assertEqual(h.notifier.urgent, [])
        self.assertIn(("Meeting notes ready", "/notes/x_summary.md"), h.notifier.infos)

    def start_and_die(self, code):
        h = Harness({"Call detected: record it?": ["record"]})
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        rec = h.recordings[0]
        rec.code, rec.handled = code, True
        rec.summary_path = lambda: ""
        h.step(1)
        return h

    def asks(self, h):
        return [t for t, *_ in h.notifier.asked].count("Call detected: record it?")

    def test_a_recording_that_dies_on_its_own_is_offered_again_once(self):
        h = self.start_and_die(1)           # e.g. the recordings drive was not mounted
        self.assertEqual(h.w.state, watch.IDLE)
        h.step(0)
        h.step(11)                          # the call is still on: asked again
        self.assertEqual(self.asks(h), 2)
        h.step(1)                           # answered: recording again
        h.recordings[1].code = 1            # and it dies again
        h.step(1)
        h.step(11)
        h.step(11)
        self.assertEqual(self.asks(h), 2)   # no third question during this call
        self.assertEqual(h.w.state, watch.IGNORED)

    def test_a_new_call_after_failures_is_offered_normally(self):
        h = self.start_and_die(1)
        h.step(0)
        h.step(11)
        h.step(1)
        h.recordings[1].code = 1
        h.step(1)
        h.step(5, None)
        h.step(40)                          # call over
        h.step(5, watch.Call("chrome", "Next call"))
        h.step(11)
        self.assertEqual(self.asks(h), 3)

    def test_a_recording_stopped_by_hand_is_not_offered_again(self):
        h = self.start_and_die(130)         # Ctrl+C
        self.assertEqual(h.w.state, watch.IGNORED)
        for _ in range(5):
            h.step(11)
        self.assertEqual(self.asks(h), 1)

    def test_next_call_is_noticed_while_the_previous_one_is_still_processing(self):
        h = Harness({"Call detected: record it?": ["record"], "Call ended": ["stop"]})
        h.step(0, MEET)
        h.step(11)
        h.step(1)                      # recording call A
        h.recordings[0].stop = lambda: setattr(h.recordings[0], "stopping", True)  # pipeline keeps running
        h.step(5, None)
        h.step(40)                     # call A over -> asks to stop
        h.step(1)                      # stop -> processing in the background
        self.assertEqual(h.w.state, watch.IDLE)
        self.assertEqual(len(h.w.processing), 1)
        h.step(5, watch.Call("chrome", "Call B"))
        h.step(11)
        self.assertEqual([t for t, *_ in h.notifier.asked].count("Call detected: record it?"), 2)
        self.assertEqual(h.notifier.asked[-1][1], "Call B")
        self.assertEqual(h.recordings[0].code, None)  # A is still processing

    def test_stopping_mid_call_does_not_reprompt_for_the_same_call(self):
        h = Harness({"Call detected: record it?": ["record"]})
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        h.recordings[0].stop = lambda: setattr(h.recordings[0], "stopping", True)
        h.recordings[0].stopping = True   # user ran `hushnote watch --stop` while the call continues
        h.step(5)                          # call still detected
        self.assertEqual(h.w.state, watch.IGNORED)
        for _ in range(10):
            h.step(5)
        self.assertEqual([t for t, *_ in h.notifier.asked].count("Call detected: record it?"), 1)

    def test_stop_request_file_releases_the_watcher(self):
        import tempfile
        cfg = watch.Config(start_after=10, end_after=30, state_dir=Path(tempfile.mkdtemp()))
        h = Harness({"Call detected: record it?": ["record"]}, cfg=cfg)
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        (cfg.state_dir / "stop.request").touch()
        h.step(1, None)
        self.assertNotEqual(h.w.state, watch.RECORDING)
        self.assertFalse((cfg.state_dir / "stop.request").exists())

    def test_shutdown_stops_active_recording(self):
        h = Harness({"Call detected: record it?": ["record"]})
        h.step(0, MEET)
        h.step(11)
        h.step(1)
        h.w.shutdown()
        self.assertTrue(h.recordings[0].stopping)


if __name__ == "__main__":
    unittest.main()
