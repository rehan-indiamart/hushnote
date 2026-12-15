import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asr_prompt  # noqa: E402


class PromptTests(unittest.TestCase):
    def test_nothing_set_means_no_prompt(self):
        self.assertIsNone(asr_prompt.build({}))
        self.assertIsNone(asr_prompt.build({"WHISPER_PROMPT": "  "}))

    def test_hinglish_preset_is_latin_script(self):
        text = asr_prompt.build({"WHISPER_PROMPT": "Hinglish"})
        self.assertIn("meeting", text)
        self.assertTrue(text.isascii())

    def test_custom_text_and_terms(self):
        text = asr_prompt.build({"WHISPER_PROMPT": "A meeting.", "WHISPER_PROMPT_EXTRA": "LMS, PNS,"})
        self.assertEqual(text, "A meeting. Names and terms: LMS, PNS.")

    def test_terms_alone_work_and_length_is_capped(self):
        self.assertEqual(asr_prompt.build({"WHISPER_PROMPT_EXTRA": "LMS"}), "Names and terms: LMS.")
        long = asr_prompt.build({"WHISPER_PROMPT": "x" * 5000, "WHISPER_PROMPT_EXTRA": "END"})
        self.assertLessEqual(len(long), asr_prompt.MAX_CHARS)
        self.assertTrue(long.endswith("END."))  # the end survives: it is what Whisper reads
