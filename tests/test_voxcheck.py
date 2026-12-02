"""Tests that need neither Whisper nor ffmpeg: they feed a transcript by hand.

    python -m unittest discover -s tests

Each family has a case that must PASS and a case that must FAIL: a check that
has never been seen failing has not yet proved it is a check.
"""
import http.client
import io
import json
import os
import random
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import voxcheck  # noqa: E402

_ENV = mock.patch.dict(os.environ)
_CACHE = []


def setUpModule():
    """No test sees the settings of the machine: no real Gemini key, no debug switch, not the real cache."""
    _ENV.start()
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "VOXCHECK_GEMINI_MODEL", "VOXCHECK_DEBUG"):
        os.environ.pop(name, None)
    _CACHE.append(tempfile.TemporaryDirectory())
    os.environ["VOXCHECK_CACHE"] = _CACHE[-1].name


def tearDownModule():
    _ENV.stop()
    while _CACHE:
        _CACHE.pop().cleanup()


FAKE_KEY = "FAKE-voxcheck-test-key-0000"


class FakeAudio:
    """What load_audio gives, without ffmpeg: silence that only has a length."""

    def __init__(self, seconds):
        self.n = int(round(seconds * voxcheck.RATE))

    def __len__(self):
        return self.n

    def __getitem__(self, part):
        return FakeAudio(len(range(*part.indices(self.n))) / voxcheck.RATE)


class GeminiAnswer:
    """What urlopen gives back: Gemini's answer around the report it wrote."""

    def __init__(self, report):
        self.body = json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(report)}]}}]}).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_ffmpeg(cmd, **kwargs):
    Path(cmd[-1]).write_bytes(b"mp3")


def say(text, start=0.0, step=0.4):
    """Fake word-level transcript: one word every `step` seconds."""
    return [{"word": w, "start": round(start + i * step, 2), "end": round(start + i * step + 0.3, 2)}
            for i, w in enumerate(text.split())]


SCRIPT = [{"id": "001", "text": "Welcome to the channel."},
          {"id": "002", "text": "Today we fix a leaking tap."},
          {"id": "003", "text": "You only need one wrench."}]
SPOKEN = "Welcome to the channel. Today we fix a leaking tap. You only need one wrench."


class Untimed(unittest.TestCase):
    def test_everything_heard(self):
        r = voxcheck.check(SCRIPT, say(SPOKEN))
        self.assertTrue(r["ok"])
        self.assertEqual([l["share"] for l in r["lines"]], [1.0, 1.0, 1.0])
        self.assertEqual(r["extra"], [])

    def test_missing_line_is_flagged(self):
        r = voxcheck.check(SCRIPT, say("Welcome to the channel. You only need one wrench."))
        self.assertEqual(r["relisten"], ["002"])

    def test_cut_line_is_flagged(self):
        r = voxcheck.check(SCRIPT, say("Welcome to the channel. Today we fix. You only need one wrench."))
        self.assertEqual(r["relisten"], ["002"])
        self.assertAlmostEqual(r["lines"][1]["share"], 0.5)

    def test_line_gets_the_time_it_was_heard(self):
        r = voxcheck.check(SCRIPT, say(SPOKEN, start=10.0))
        self.assertAlmostEqual(r["lines"][0]["start"], 10.0)
        self.assertGreater(r["lines"][2]["start"], r["lines"][1]["start"])

    def test_extra_speech_is_reported(self):
        spoken = "Welcome to the channel. Please subscribe and ring the bell now. Today we fix a leaking tap. You only need one wrench."
        r = voxcheck.check(SCRIPT, say(spoken))
        self.assertTrue(r["ok"])                       # every scripted line is there...
        self.assertEqual(len(r["extra"]), 1)           # ...but something else was said
        self.assertIn("subscribe", r["extra"][0]["heard"])

    def test_impossibly_fast_words_are_not_extra_speech(self):
        glitch = say("please subscribe and ring the bell right now my friends", start=30.0, step=0.05)
        r = voxcheck.check(SCRIPT, say(SPOKEN) + glitch)
        self.assertEqual(r["extra"], [])

    def test_misheard_name_gets_partial_credit(self):
        # an invented place name; what is heard has 87 % of its letters alike
        line = [{"id": "1", "text": "The other famous walk, Vellmora di Quessa, near the old mill, a path laid out long ago."}]
        r = voxcheck.check(line, say("The other famous walk, Velmora Dikessa, near the old mill, a path laid out long ago."))
        self.assertTrue(r["ok"])
        self.assertGreater(r["lines"][0]["share"], 0.9)
        self.assertLess(r["lines"][0]["share"], 1.0)        # close, but not word for word

    def test_different_words_get_no_credit(self):
        line = [{"id": "1", "text": "Today we fix a leaking tap in the kitchen."}]
        r = voxcheck.check(line, say("Today we paint the wooden fence of the garden."))
        self.assertFalse(r["ok"])
        self.assertLess(r["lines"][0]["share"], 0.4)

    def test_misheard_words_are_not_extra_speech(self):
        lines = [{"id": "1", "text": "The place is called Vellmora di Quessa near the old mill in the hills."},
                 {"id": "2", "text": "You only need one wrench."}]
        spoken = "The place is called vel mora di kessa near the old mill in the hills. You only need one wrench."
        r = voxcheck.check(lines, say(spoken))
        self.assertEqual(r["extra"], [])

    def test_line_said_twice_is_reported_as_extra(self):
        spoken = "Welcome to the channel. Today we fix a leaking tap. Today we fix a leaking tap. You only need one wrench."
        r = voxcheck.check(SCRIPT, say(spoken))
        self.assertEqual(len(r["extra"]), 1)

    def test_lone_word_inside_extra_speech_is_not_credited(self):
        lines = [{"id": "1", "text": "Welcome to the channel."},
                 {"id": "2", "text": "Today we fix a tap and a sink."},
                 {"id": "3", "text": "You only need one wrench."}]
        spoken = "Welcome to the channel. Today we fix. Do not forget to like and subscribe right now. You only need one wrench."
        r = voxcheck.check(lines, say(spoken))
        self.assertEqual(r["relisten"], ["2"])
        self.assertEqual(r["lines"][1]["heard"], "today we fix")
        self.assertEqual(len(r["extra"]), 1)
        self.assertIn("like and subscribe", r["extra"][0]["heard"])

    def test_foreign_sentence_scores_near_zero(self):
        lines = [dict(l) for l in SCRIPT]
        lines[1]["text"] = voxcheck.MUTATION_LINE
        r = voxcheck.check(lines, say(SPOKEN))
        self.assertEqual(r["relisten"], ["002"])
        self.assertLess(r["lines"][1]["share"], 0.2)


class Timed(unittest.TestCase):
    LINES = [{"id": "a", "text": "Welcome to the channel.", "start": 0.0, "end": 1.5},
             {"id": "b", "text": "You only need one wrench.", "start": 20.0, "end": 22.0}]

    def test_lines_at_their_moment(self):
        words = say("Welcome to the channel.") + say("You only need one wrench.", start=20.0)
        self.assertTrue(voxcheck.check(self.LINES, words)["ok"])

    def test_line_said_at_the_wrong_moment_is_flagged(self):
        words = say("Welcome to the channel.") + say("You only need one wrench.", start=40.0)
        self.assertEqual(voxcheck.check(self.LINES, words)["relisten"], ["b"])

    def test_margin_is_respected(self):
        words = say("Welcome to the channel.") + say("You only need one wrench.", start=21.0)
        self.assertTrue(voxcheck.check(self.LINES, words, margin=1.5)["ok"])
        self.assertFalse(voxcheck.check(self.LINES, words, margin=0.1)["ok"])


class Text(unittest.TestCase):
    def test_accents_case_and_punctuation_do_not_matter(self):
        self.assertEqual(voxcheck.normalize("L'Été, déjà !"), ["l", "ete", "deja"])

    def test_threshold(self):
        words = say("Today we fix a tap.")
        line = [{"id": "1", "text": "Today we fix a leaking tap."}]
        self.assertTrue(voxcheck.check(line, words, threshold=0.7)["ok"])
        self.assertFalse(voxcheck.check(line, words, threshold=0.9)["ok"])

    def test_currency_signs_are_spelled(self):
        self.assertEqual(voxcheck.normalize("about $120."), ["about", "120", "dollars"])
        self.assertEqual(voxcheck.normalize("120 \u20ac par mois"), ["120", "euros", "par", "mois"])
        line = [{"id": "1", "text": "It costs 120 dollars."}]
        self.assertEqual(voxcheck.check(line, say("It costs $120."))["lines"][0]["share"], 1.0)

    def test_one_word_or_two_is_the_same(self):
        line = [{"id": "1", "text": "We can not hallow this battle-field."}]
        r = voxcheck.check(line, say("We cannot hallow this battlefield."))
        self.assertEqual(r["lines"][0]["share"], 1.0)
        line = [{"id": "1", "text": "We cannot hallow this battlefield."}]
        r = voxcheck.check(line, say("We can not hallow this battle field."))
        self.assertEqual(r["lines"][0]["share"], 1.0)

    def test_one_word_or_two_even_when_both_words_exist_elsewhere(self):
        lines = [{"id": "1", "text": "We can not dedicate, we can not consecrate, we can not hallow this ground."},
                 {"id": "2", "text": "It can never forget, and it shall not perish."}]
        spoken = "We cannot dedicate, we cannot consecrate, we cannot hallow this ground. It can never forget, and it shall not perish."
        r = voxcheck.check(lines, say(spoken))
        self.assertEqual([l["share"] for l in r["lines"]], [1.0, 1.0])

    def test_gluing_does_not_hide_a_missing_word(self):
        line = [{"id": "1", "text": "We can not hallow this ground today my friends."}]
        r = voxcheck.check(line, say("We can hallow this ground today my friends."))
        self.assertLess(r["lines"][0]["share"], 1.0)

    def test_thousands_are_glued(self):
        self.assertEqual(voxcheck.normalize("10 000 steps"), ["10000", "steps"])
        heard = voxcheck._heard_tokens(say("walk 10 000 steps"), None)
        self.assertEqual([t for t, _, _ in heard], ["walk", "10000", "steps"])

    def test_numbers_are_spelled_when_num2words_is_there(self):
        try:
            import num2words  # noqa: F401
        except ImportError:
            self.skipTest("num2words not installed")
        self.assertEqual(voxcheck.normalize("120", "fr"), ["cent", "vingt"])
        self.assertEqual(voxcheck.normalize("quatre-vingts", "fr"), voxcheck.normalize("80", "fr"))
        line = [{"id": "1", "text": "It costs one hundred and twenty dollars."}]
        self.assertTrue(voxcheck.check(line, say("It costs 120 dollars."), lang="en")["ok"])


class Files(unittest.TestCase):
    def write(self, name, text):
        path = Path(self.tmp.name) / name
        path.write_text(text, encoding="utf-8")
        return path

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_txt(self):
        lines = voxcheck.read_script(self.write("s.txt", "# a comment\nFirst line.\n\nSecond line.\n"))
        self.assertEqual([l["text"] for l in lines], ["First line.", "Second line."])
        self.assertNotIn("start", lines[0])

    def test_txt_stage_directions_are_not_spoken(self):
        text = "[pause] I know.\n[music]\nFirst <break time=\"1s\"/> sentence.\n"
        lines = voxcheck.read_script(self.write("s.txt", text))
        self.assertEqual([l["text"] for l in lines], ["I know.", "First   sentence."])
        self.assertEqual([l["id"] for l in lines], ["001", "002"])

    def test_srt(self):
        srt = "1\n00:00:01,000 --> 00:00:02,500\n<i>Hello</i>\nthere\n\n2\n00:01:00,000 --> 00:01:02,000\nBye\n"
        lines = voxcheck.read_script(self.write("s.srt", srt))
        self.assertEqual(lines[0], {"id": "1", "text": "Hello there", "start": 1.0, "end": 2.5})
        self.assertEqual(lines[1]["start"], 60.0)

    def test_vtt(self):
        vtt = "WEBVTT\n\n00:01.000 --> 00:02.000\nHello\n"
        self.assertEqual(voxcheck.read_script(self.write("s.vtt", vtt))[0]["end"], 2.0)

    def test_json_timeline(self):
        data = {"lines": [{"id": "x", "text": "Hello", "start": 3, "duration": 2}]}
        self.assertEqual(voxcheck.read_script(self.write("s.json", json.dumps(data)))[0]["end"], 5.0)

    def test_empty_script_is_an_error(self):
        with self.assertRaises(ValueError):
            voxcheck.read_script(self.write("s.txt", "\n\n"))

    def test_cli_exit_codes(self):
        script = self.write("s.txt", "\n".join(l["text"] for l in SCRIPT))
        media = self.write("fake.mp4", "not a real video: --transcript skips decoding")
        good = self.write("good.json", json.dumps({"words": say(SPOKEN), "language": "en"}))
        bad = self.write("bad.json", json.dumps({"words": say("Welcome to the channel."), "language": "en"}))
        missing = Path(self.tmp.name) / "missing.mp4"     # not a name in the folder the tests are run from
        run = lambda *extra: voxcheck.main([str(media), str(script), *extra])  # noqa: E731
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):     # the tool's report is not the tests'
            self.assertEqual(run("--transcript", str(good)), 0)
            self.assertEqual(run("--transcript", str(bad)), 3)
            self.assertEqual(run("--transcript", str(good), "--mutation"), 0)   # mutation caught
            self.assertEqual(voxcheck.main([str(missing), str(script)]), 1)


class Hardening(unittest.TestCase):
    def test_extra_seconds_zero_does_not_divide_by_zero(self):
        lines = [{"id": "1", "text": "hello world"}]
        words = [{"word": w, "start": 1.0, "end": 1.0} for w in ("hello", "world", "one", "two", "three", "four", "five")]
        result = voxcheck.check(lines, words, "en", extra_seconds=0)
        self.assertTrue(result["lines"][0]["ok"])

    def test_gpu_libraries_are_never_searched_in_the_current_directory(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        old_cwd, old_path, old_env = os.getcwd(), list(sys.path), os.environ.get("PATH", "")
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "nvidia", "fake", "bin"))
            try:
                os.chdir(tmp)
                sys.path[:] = ["", "."]
                voxcheck._MODELS.pop("gpu-libraries", None)
                voxcheck._find_gpu_libraries()
                self.assertNotIn(os.path.join("nvidia", "fake", "bin"), os.environ.get("PATH", ""))
            finally:
                os.chdir(old_cwd)
                sys.path[:] = old_path
                os.environ["PATH"] = old_env
                voxcheck._MODELS.pop("gpu-libraries", None)

    def test_superscript_and_huge_digits_do_not_crash(self):
        self.assertEqual(voxcheck.normalize("10\u00b2 et \u2460", "fr"), ["10\u00b2", "et", "\u2460"])
        huge = "9" * 5000
        self.assertEqual(voxcheck.normalize(huge, "en"), [huge])

    def test_lang_case_and_region_for_numbers_and_french_plurals(self):
        self.assertEqual(voxcheck.normalize("quatre-vingts", "FR"), ["quatre", "vingt"])
        self.assertEqual(voxcheck.normalize("quatre-vingts", "fr-FR"), ["quatre", "vingt"])
        try:
            import num2words  # noqa: F401
        except ImportError:
            self.skipTest("num2words not installed")
        self.assertEqual(voxcheck.normalize("80", "FR"), ["quatre", "vingt"])
        self.assertEqual(voxcheck.normalize("80", "fr-FR"), ["quatre", "vingt"])
        self.assertEqual(voxcheck.normalize("80", "fr-XX"), ["quatre", "vingt"])

    def test_currency_with_spaced_thousands(self):
        self.assertEqual(voxcheck.normalize("$10 000"), ["10000", "dollars"])
        self.assertEqual(voxcheck.normalize("\u20ac1 000 000"), ["1000000", "euros"])
        self.assertEqual(voxcheck.normalize("$120 2026"), ["120", "dollars", "2026"])

    def test_heard_tokens_millions_and_split_currency(self):
        self.assertEqual([t for t, _, _ in voxcheck._heard_tokens(say("1 000 000"), None)], ["1000000"])
        self.assertEqual([t for t, _, _ in voxcheck._heard_tokens(say("1 000. 500"), None)], ["1000", "500"])
        self.assertEqual([t for t, _, _ in voxcheck._heard_tokens(say("$ 120"), None)], ["120", "dollars"])
        self.assertEqual([t for t, _, _ in voxcheck._heard_tokens(say("$ 10 000"), None)], ["10000", "dollars"])

    def test_subtitles_empty_cue_note_and_music_symbols(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            srt = p / "empty.srt"
            srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n\n2\n00:00:03,000 --> 00:00:04,000\nHello\n",
                           encoding="utf-8")
            lines = voxcheck.read_script(srt)
            self.assertEqual(lines, [{"id": "2", "text": "Hello", "start": 3.0, "end": 4.0}])   # the subtitle's number

            vtt = p / "note.vtt"
            vtt.write_text("WEBVTT\n\nNOTE\n00:01.000 --> 00:02.000\nIgnored\n\n00:03.000 --> 00:04.000\n\u266a\n\n"
                           "00:05.000 --> 00:06.000\nSpoken\n", encoding="utf-8")
            lines = voxcheck.read_script(vtt)
            self.assertEqual(lines, [{"id": "001", "text": "Spoken", "start": 5.0, "end": 6.0}])

            mac = p / "mac.srt"
            mac.write_bytes(b"1\r00:00:01,000 --> 00:00:02,000\rHello\r\r2\r00:00:03,000 --> 00:00:04,000\rWorld\r")
            self.assertEqual([l["text"] for l in voxcheck.read_script(mac)], ["Hello", "World"])

    def test_subtitles_with_carriage_returns_read_directly(self):
        # read_script reads text with universal newlines: only a direct call sees the raw \r line ends
        raw = "1\r00:00:01,000 --> 00:00:02,000\rHello\r\r2\r00:00:03,000 --> 00:00:04,000\rWorld\r"
        for ends in (raw, raw.replace("\r", "\r\n")):
            self.assertEqual([l["text"] for l in voxcheck._read_subtitles(ends)], ["Hello", "World"])

    def test_json_script_string_times_empty_items_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            good = p / "timeline.json"
            good.write_text(json.dumps({"lines": [
                {"id": None, "text": "Hello", "start": "3", "duration": "2"},
                {"text": None},
                {"text": "   "},
            ]}), encoding="utf-8")
            lines = voxcheck.read_script(good)
            self.assertEqual(lines, [{"id": "001", "text": "Hello", "start": 3.0, "end": 5.0}])

            inverted = p / "inv.json"
            inverted.write_text(json.dumps([{"text": "Hello", "start": 5, "end": 2}]), encoding="utf-8")
            with self.assertRaises(ValueError):
                voxcheck.read_script(inverted)

            for name, raw in [("scalar.json", "42"), ("baditem.json", "[123]"), ("broken.json", "{bad"),
                              ("nan.json", json.dumps([{"text": "Hello", "start": float("nan"), "end": 5}])),
                              ("inf.json", json.dumps([{"text": "Hello", "start": 1, "end": float("inf")}])),
                              ("bool.json", json.dumps([{"text": "Hello", "start": True, "end": 5}]))]:
                bad = p / name
                bad.write_text(raw, encoding="utf-8")
                with self.assertRaises(ValueError, msg=name):
                    voxcheck.read_script(bad)

            with self.assertRaises(IsADirectoryError):
                voxcheck.read_script(p)

    def test_read_transcript_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            for name, raw in [
                ("no_words.json", json.dumps({"lines": []})),
                ("scalar.json", "123"),
                ("bad_words.json", json.dumps({"words": "oops"})),
                ("missing_key.json", json.dumps({"words": [{"word": "hi", "start": 0.0}]})),
                ("bad_time.json", json.dumps({"words": [{"word": "hi", "start": "x", "end": 1.0}]})),
                ("bool_time.json", json.dumps({"words": [{"word": "hi", "start": True, "end": 1.0}]})),
            ]:
                bad = p / name
                bad.write_text(raw, encoding="utf-8")
                with self.assertRaises(ValueError, msg=name):
                    voxcheck.read_transcript(bad)

            ok_file = p / "ok.json"
            ok_file.write_text(json.dumps({"language": None, "words": [{"word": "hi", "start": "0.5", "end": "0.9"}]}),
                               encoding="utf-8")
            data = voxcheck.read_transcript(ok_file)
            self.assertEqual(data["language"], "")
            self.assertEqual(data["words"], [{"word": "hi", "start": 0.5, "end": 0.9}])

            with self.assertRaises(IsADirectoryError):
                voxcheck.read_transcript(p)

    def test_near_match_line_keeps_heard_text_and_timings(self):
        lines = [
            {"id": "001", "text": "Welcome to the channel."},
            {"id": "002", "text": "Vellmora di Quessa."},
            {"id": "003", "text": "You only need one wrench."},
        ]
        r = voxcheck.check(lines, say("Welcome to the channel. Velmora Dikessa. You only need one wrench."))
        self.assertTrue(r["lines"][1]["ok"])
        self.assertEqual(r["lines"][1]["heard"], "velmora dikessa")
        self.assertIsNotNone(r["lines"][1]["start"])
        self.assertIsNotNone(r["lines"][1]["end"])

        line = [{"id": "001", "text": "The place is Vellmora di Quessa."}]
        words = say("The place is Velmora Dikessa.")
        r2 = voxcheck.check(line, words)
        self.assertEqual(r2["lines"][0]["heard"], "the place is velmora dikessa")
        self.assertAlmostEqual(r2["lines"][0]["end"], words[-1]["end"])

    def test_timed_window_includes_boundary_overlapping_word(self):
        lines = [{"id": "1", "text": "Welcome to the channel.", "start": 1.0, "end": 2.0}]
        words = [
            {"word": "earlier", "start": 0.60, "end": 1.05},
            {"word": "Welcome", "start": 0.95, "end": 1.30},
            {"word": "to", "start": 1.35, "end": 1.50},
            {"word": "the", "start": 1.55, "end": 1.70},
            {"word": "channel", "start": 1.75, "end": 2.05},
        ]
        r = voxcheck.check(lines, words, margin=0.0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["lines"][0]["share"], 1.0)
        self.assertNotIn("earlier", r["lines"][0]["heard"])
        self.assertFalse(voxcheck.check([], [])["timed"])

    def test_listen_again_short_slice_empty_fresh_and_past_eof(self):
        fake_audio = [0.0] * (voxcheck.RATE * 10)  # 10 s of audio

        # each case is a subTest: one that fails does not hide the next ones
        with self.subTest("A: short slice <= 2.0 s strictly inside the file must still replace words"):
            lines_a = [{"id": "1", "text": "hello world", "start": 4.2, "end": 5.2}]
            data_a = {"words": [], "language": "en"}
            res_a = voxcheck.check(lines_a, data_a["words"], "en", margin=0.0)
            fresh_a = [{"word": "hello", "start": 4.3, "end": 4.6}, {"word": "world", "start": 4.7, "end": 5.0}]
            with mock.patch.object(voxcheck, "load_audio", return_value=fake_audio), \
                    mock.patch.object(voxcheck, "_run_whisper", return_value=(fresh_a, "en", "faster-whisper")):
                slices = voxcheck.listen_again("fake.mp4", lines_a, data_a, res_a, margin=0.0, pad=0.4)
            self.assertEqual(len(slices), 1)
            self.assertEqual(len(data_a["words"]), 2)

        with self.subTest("B: empty second pass must not erase neighbouring OK lines"):
            lines_b = [
                {"id": "1", "text": "Welcome to the channel."},
                {"id": "2", "text": "Today we fix a leaking tap."},
                {"id": "3", "text": "You only need one wrench."},
            ]
            orig_words = say("Welcome to the channel.", start=1.0) + say("You only need one wrench.", start=6.0)
            data_b = {"words": list(orig_words), "language": "en"}
            res_b = voxcheck.check(lines_b, data_b["words"], "en")
            with mock.patch.object(voxcheck, "load_audio", return_value=fake_audio), \
                    mock.patch.object(voxcheck, "_run_whisper", return_value=([], "en", "faster-whisper")):
                voxcheck.listen_again("fake.mp4", lines_b, data_b, res_b)
            self.assertEqual(data_b["words"], orig_words)

        with self.subTest("B2: no line found before, so the guard protects nothing: the first words stay"):
            lines_b2 = [{"id": "1", "text": "Today we fix a leaking tap under the kitchen sink."}]
            partial = say("Today we fix", start=5.0)
            data_b2 = {"words": list(partial), "language": "en"}
            res_b2 = voxcheck.check(lines_b2, data_b2["words"], "en")
            self.assertEqual(res_b2["relisten"], ["1"])
            with mock.patch.object(voxcheck, "load_audio", return_value=fake_audio), \
                    mock.patch.object(voxcheck, "_run_whisper", return_value=([], "en", "faster-whisper")):
                voxcheck.listen_again("fake.mp4", lines_b2, data_b2, res_b2)
            self.assertEqual(data_b2["words"], partial)

        with self.subTest("C: timed line beyond EOF must not call _run_whisper"):
            lines_c = [{"id": "1", "text": "late line", "start": 100.0, "end": 102.0}]
            data_c = {"words": [], "language": "en"}
            res_c = voxcheck.check(lines_c, data_c["words"], "en")
            with mock.patch.object(voxcheck, "load_audio", return_value=fake_audio), \
                    mock.patch.object(voxcheck, "_run_whisper") as run_mock:
                slices_c = voxcheck.listen_again("fake.mp4", lines_c, data_c, res_c)
            self.assertEqual(slices_c, [])
            run_mock.assert_not_called()

    def test_a_slice_of_the_whole_file_is_not_listened_to_again(self):
        # No line found around the flagged ones (wrong script, silent render): the slice would be the
        # whole file, the audio the first pass already heard. Listening again would only cost minutes.
        fake_audio = [0.0] * (voxcheck.RATE * 10)
        found_around = say("Welcome to the channel.", start=3.0) + say("You only need one wrench.", start=6.0)
        stray = say("unrelated", start=9.5)                     # a word heard, far from the line
        cases = [
            ("untimed, words heard but no line found", SCRIPT, say("something else entirely was said"), 0),
            ("untimed, found before but from the very start, nothing after", SCRIPT[:2],
             say("Welcome to the channel.", start=1.0), 0),
            ("timed, the slice covers the whole file", [dict(SCRIPT[0], start=2.0, end=7.0)], stray, 0),
            ("untimed, nothing heard at all: the whole file", SCRIPT, [], 0),
            ("nothing heard at all, timed, a slice that is not the whole file: listened to",
             [dict(SCRIPT[0], start=4.0, end=5.0)], [], 1),
            ("untimed, lines found on both sides: a real slice, 1 s to 9.9 s", SCRIPT, found_around, 1),
            ("timed, a real slice", [dict(SCRIPT[0], start=4.0, end=5.0)], stray, 1),
        ]
        for name, lines, words, calls in cases:
            with self.subTest(name):
                data = {"words": list(words), "language": "en"}
                res = voxcheck.check(lines, data["words"], "en")
                self.assertFalse(res["ok"])
                with mock.patch.object(voxcheck, "load_audio", return_value=fake_audio), \
                        mock.patch.object(voxcheck, "_run_whisper", return_value=([], "en", "faster-whisper")) as run:
                    slices = voxcheck.listen_again("fake.mp4", lines, data, res)
                self.assertEqual(run.call_count, calls)
                self.assertEqual(len(slices), calls)
                self.assertEqual(data["words"], words)

    def test_listen_again_never_loses_a_line_that_was_found(self):
        fake_audio = [0.0] * (voxcheck.RATE * 20)
        lines = [
            {"id": "1", "text": "Welcome to the channel."},
            {"id": "2", "text": "Today we fix a leaking tap."},
            {"id": "3", "text": "You only need one wrench."},
        ]
        orig = say("Welcome to the channel.", start=5.0) + say("You only need one wrench.", start=12.0)
        data = {"words": list(orig), "language": "en"}
        res = voxcheck.check(lines, data["words"], "en")
        self.assertEqual([r["ok"] for r in res["lines"]], [True, False, True])
        # the second listening hears nothing useful: it would wipe line 1 and line 3
        noise = [{"word": "hmm", "start": 6.0, "end": 6.2}, {"word": "hmm", "start": 12.5, "end": 12.7}]
        with mock.patch.object(voxcheck, "load_audio", return_value=fake_audio), \
                mock.patch.object(voxcheck, "_run_whisper", return_value=(noise, "en", "faster-whisper")):
            voxcheck.listen_again("fake.mp4", lines, data, res)
        self.assertEqual(data["words"], orig)
        after = voxcheck.check(lines, data["words"], "en")
        self.assertEqual([r["ok"] for r in after["lines"]], [True, False, True])

    def test_transcribe_recovers_from_corrupt_cache_and_readonly_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "a.mp4"
            media.write_bytes(b"fake")
            cache_base = Path(tmp) / "cache"
            fake_words = [{"word": "hi", "start": 0.0, "end": 0.2}]
            with mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(cache_base)}), \
                    mock.patch.object(voxcheck, "load_audio", return_value=[]), \
                    mock.patch.object(voxcheck, "_run_whisper", return_value=(fake_words, "en", "faster-whisper")):
                cf = voxcheck._cache_file(media.resolve(), "small", None, "auto")
                cf.write_text("{corrupt json", encoding="utf-8")
                data = voxcheck.transcribe(media)
                self.assertFalse(data["cached"])
                self.assertEqual(data["words"], fake_words)
                self.assertEqual(json.loads(cf.read_text(encoding="utf-8"))["words"], fake_words)

            with mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(cache_base)}), \
                    mock.patch.object(voxcheck, "load_audio", return_value=[]), \
                    mock.patch.object(voxcheck, "_run_whisper", return_value=(fake_words, "en", "faster-whisper")), \
                    mock.patch.object(Path, "write_text", side_effect=PermissionError("read-only")):
                data2 = voxcheck.transcribe(media, use_cache=False)
                self.assertEqual(data2["words"], fake_words)

    def test_run_whisper_gpu_oserror_fallback_and_engine_errors(self):
        seen_devices, seen_langs = [], []

        class FakeWord:
            word, start, end = " hi", 0.0, 0.2

        class FakeSeg:
            words = [FakeWord()]

        class FakeInfo:
            language = "fr"

        class FakeModel:
            def __init__(self, model, device="auto", local_files_only=False):
                seen_devices.append(device)
                self.device = device

            def transcribe(self, audio, language=None, word_timestamps=True):
                if self.device != "cpu":
                    raise OSError("cublas64_12.dll cannot be loaded")
                seen_langs.append(language)
                return [FakeSeg()], FakeInfo()

        fake_fw = mock.MagicMock(WhisperModel=FakeModel)
        old_models = dict(voxcheck._MODELS)
        voxcheck._MODELS.clear()
        try:
            err = io.StringIO()
            # simulated: with the NVIDIA wheels installed, the real one would add their folders to this process's PATH
            with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw}), \
                    mock.patch.object(voxcheck, "_find_gpu_libraries") as gpu_libraries, redirect_stderr(err):
                words, detected, eng = voxcheck._run_whisper([], "small", "FR-FR", "faster-whisper", "auto")
            gpu_libraries.assert_called_once_with()
            self.assertIn("continuing on the CPU", err.getvalue())
            self.assertEqual(eng, "faster-whisper")
            self.assertEqual(detected, "fr")
            self.assertEqual(seen_devices, ["auto", "cpu"])
            self.assertEqual(seen_langs, ["fr"])
            self.assertEqual(words[0]["word"], "hi")

            # the card asked for by name: a clear error, not a silent move to the CPU
            voxcheck._MODELS.clear()
            with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw}), \
                    mock.patch.object(voxcheck, "_find_gpu_libraries"), self.assertRaises(RuntimeError) as ctx:
                voxcheck._run_whisper([], "small", None, "faster-whisper", "cuda")
            self.assertIn("--device cpu", str(ctx.exception))

            class FakeWhisper:                  # openai-whisper: the words are inside the segments
                def transcribe(self, audio, language=None, word_timestamps=True, verbose=None):
                    return {"language": "en", "segments": [{"words": [{"word": " Hello", "start": 0.0, "end": 0.4},
                                                                      {"word": " world", "start": 0.5, "end": 0.9}]}]}
            fake_whisper = types.SimpleNamespace(load_model=lambda model, device=None: FakeWhisper())
            with mock.patch.dict(sys.modules, {"whisper": fake_whisper}):
                words, detected, eng = voxcheck._run_whisper([], "small", None, "whisper", "cpu", offset=10.0)
            self.assertEqual((detected, eng), ("en", "openai-whisper"))
            self.assertEqual(words, [{"word": "Hello", "start": 10.0, "end": 10.4},
                                     {"word": "world", "start": 10.5, "end": 10.9}])

            with mock.patch.dict(sys.modules, {"whisper": None}):
                with self.assertRaises(RuntimeError) as ctx:
                    voxcheck._run_whisper([], "small", None, "whisper", "cpu")
                # its own message, not the general "no speech engine found ... (or openai-whisper)"
                self.assertIn("openai-whisper is not installed", str(ctx.exception))

            with self.assertRaises(ValueError):
                voxcheck._run_whisper([], "small", None, "unknown-engine", "cpu")
        finally:
            voxcheck._MODELS.clear()
            voxcheck._MODELS.update(old_models)

    def test_second_ear_ffmpeg_errors_bad_bounds_and_malformed_gemini(self):
        # each case is a subTest: one that fails does not hide the next ones
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key"}):
            with self.subTest("ffmpeg missing"), \
                    mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("ffmpeg")):
                with self.assertRaises(RuntimeError) as ctx:
                    voxcheck.second_ear("a.mp4")
                self.assertIn("ffmpeg not found", str(ctx.exception))

            err = subprocess.CalledProcessError(1, ["ffmpeg"], stderr=b"no audio stream")
            with self.subTest("ffmpeg cannot read the file"), mock.patch.object(subprocess, "run", side_effect=err):
                with self.assertRaises(RuntimeError) as ctx:
                    voxcheck.second_ear("a.mp4")
                self.assertIn("no audio stream", str(ctx.exception))

            with self.subTest("end before start"), self.assertRaises(ValueError):
                voxcheck.second_ear("a.mp4", start=10.0, end=5.0)
            with self.subTest("negative start"), self.assertRaises(ValueError):
                voxcheck.second_ear("a.mp4", start=-1.0)

            def fake_ffmpeg(cmd, **kwargs):
                Path(cmd[-1]).write_bytes(b"mp3")

            class FakeResp:
                def __init__(self, payload):
                    self.payload = payload

                def read(self):
                    return json.dumps(self.payload).encode()

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            list_payload = {"candidates": [{"content": {"parts": [{"text": "[]"}]}}]}
            with self.subTest("an answer that is not an object"), \
                    mock.patch.object(subprocess, "run", side_effect=fake_ffmpeg), \
                    mock.patch("urllib.request.urlopen", return_value=FakeResp(list_payload)):
                with self.assertRaises(RuntimeError) as ctx:
                    voxcheck.second_ear("a.mp4")
                self.assertIn("no usable answer", str(ctx.exception))

            null_defects = {"candidates": [{"content": {"parts": [{"text": json.dumps({"verdict": "ok", "defects": None})}]}}]}
            with self.subTest("defects: null"), mock.patch.object(subprocess, "run", side_effect=fake_ffmpeg), \
                    mock.patch("urllib.request.urlopen", return_value=FakeResp(null_defects)):
                report = voxcheck.second_ear("a.mp4")
                self.assertEqual(report["blocking"], [])

    # main() on a small case: "It costs 120 dollars.", each check in a test of its own

    def cli_case(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        media = p / "fake.mp4"
        media.write_bytes(b"x")
        script = p / "s.txt"
        script.write_text("It costs 120 dollars.\n", encoding="utf-8")
        tr_list = p / "tr.json"
        tr_list.write_text(json.dumps(say("It costs 120 dollars.")), encoding="utf-8")
        return p, media, script, tr_list

    def cli_out(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = voxcheck.main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()

    def test_cli_bad_threshold_and_margin_give_1(self):
        _, media, script, tr_list = self.cli_case()
        for bad_args, needle in [
            (["--threshold", "70"], "--threshold"),
            (["--threshold", "0"], "--threshold"),
            (["--margin", "-1"], "--margin"),
        ]:
            with self.subTest(bad_args=bad_args):
                code, _, err = self.cli_out(media, script, "--transcript", tr_list, *bad_args)
                self.assertEqual(code, 1)
                self.assertIn(needle, err)

    def test_cli_a_folder_as_media_gives_1(self):
        p, _, script, tr_list = self.cli_case()
        code, _, err = self.cli_out(p, script, "--transcript", tr_list)
        self.assertEqual(code, 1)
        self.assertIn("directory", err.lower())

    def test_cli_json_report_in_folders_that_do_not_exist_yet(self):
        p, media, script, tr_list = self.cli_case()
        nested_out = p / "reports" / "sub" / "out.json"
        self.assertEqual(self.cli_out(media, script, "--transcript", tr_list, "--json", nested_out)[0], 0)
        self.assertTrue(nested_out.exists())

    def test_num2words_notes_when_it_is_installed(self):
        if not has_num2words():
            self.skipTest("num2words not installed")
        _, media, script, tr_list = self.cli_case()
        _, out_nolang, _ = self.cli_out(media, script, "--transcript", tr_list)
        self.assertIn("--lang", out_nolang)
        self.assertNotIn("install num2words", out_nolang)
        _, out_badlang, _ = self.cli_out(media, script, "--transcript", tr_list, "--lang", "xx")
        self.assertIn("does not support", out_badlang)
        self.assertNotIn("install num2words", out_badlang)

    def test_num2words_note_when_it_is_missing(self):
        # runs with or without num2words: its absence is simulated
        _, media, script, tr_list = self.cli_case()
        with mock.patch.dict(sys.modules, {"num2words": None}):
            code, out, _ = self.cli_out(media, script, "--transcript", tr_list, "--lang", "en")
        self.assertEqual(code, 0)                                   # "120" on both sides: found all the same
        self.assertIn("install num2words", out)
        # both sides say "120" here: the note must not claim the digits are on one side only
        self.assertIn("digits (on at least one side); if the other side spells them out", out)
        self.assertNotIn("digits on one side", out)

    def test_duplicate_ids_only_the_flagged_line_is_tagged_by_the_second_pass(self):
        p, media, _, _ = self.cli_case()
        dup_script = p / "dup.json"
        dup_script.write_text(json.dumps([
            {"id": "1", "text": "Welcome to the channel."},
            {"id": "1", "text": "You only need one wrench."},
        ]), encoding="utf-8")
        first_data = {"words": say("Welcome to the channel."), "language": "en",
                      "engine": "faster-whisper", "model": "small", "cached": False}

        def fake_listen(m, lines, data, result, *a, **kw):
            data["words"] = say("Welcome to the channel. You only need one wrench.")
            return [(0.0, 5.0)]

        dup_out = p / "dup_out.json"
        with mock.patch.object(voxcheck, "transcribe", return_value=first_data), \
                mock.patch.object(voxcheck, "listen_again", side_effect=fake_listen), \
                mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(p / "cache")}):
            code = self.cli_out(media, dup_script, "--json", dup_out)[0]
        self.assertEqual(code, 0)
        rep = json.loads(dup_out.read_text(encoding="utf-8"))
        self.assertFalse(rep["lines"][0]["second_pass"])
        self.assertTrue(rep["lines"][1]["second_pass"])

    def test_second_ear_without_defects_and_the_ten_minute_note(self):
        # second_ear returning defects=None must not crash main, and an unsorted transcript over 10 min gives the note
        p, media, script, _ = self.cli_case()
        unsorted_long = p / "long.json"
        unsorted_long.write_text(json.dumps([
            {"word": "It", "start": 700.0, "end": 701.0},
            {"word": "costs", "start": 0.4, "end": 0.7},
            {"word": "120", "start": 0.8, "end": 1.1},
            {"word": "dollars.", "start": 1.2, "end": 1.5},
        ]), encoding="utf-8")
        with mock.patch.object(voxcheck, "second_ear",
                               return_value={"model": "m", "verdict": "ok", "defects": None, "blocking": []}), \
                mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}):
            code, out_ear, _ = self.cli_out(media, script, "--transcript", unsorted_long, "--lang", "en",
                                            "--second-ear", "gemini")
        self.assertEqual(code, 0)
        self.assertIn("first 10 minutes", out_ear)


def heard(text, lang):
    return [t for t, _, _ in voxcheck._heard_tokens(say(text), lang)]


def has_num2words():
    try:
        import num2words  # noqa: F401
    except ImportError:
        return False
    return True


class Numbers(unittest.TestCase):
    """The same thing written two ways must give the same words, on both sides."""

    def test_script_and_heard_words_give_the_same_tokens(self):
        texts = ["En 2026, 500 personnes.", "Etape 1, 250 grammes.", "Il a 1 000. 500 restent.",
                 "En 2024, 150 000 visiteurs.", "In 2024, 150,000 visitors.", "Scores : 12, 450, 3.",
                 "En 2026 500 personnes.", "Il y a 10 000 pas.", "$10 000 et 120 €.", "Rendez-vous a 21 h 30.",
                 "Le 1er mai a 18h.", "A 21h30, 500 personnes.", "It raised $2 million.", "Only 5%.",
                 "Ajoutez 250g de farine.", "Mon cœur bat."]
        for lang in ("fr", "en", None):
            for text in texts:
                with self.subTest(lang=lang, text=text):
                    self.assertEqual(voxcheck.normalize(text, lang), heard(text, lang))

    def test_numbers_apart_are_not_glued_across_punctuation(self):
        self.assertEqual(voxcheck.normalize("Etape 1, 250 grammes.", None), ["etape", "1", "250", "grammes"])
        self.assertEqual(voxcheck.normalize("Il a 1 000. 500 restent.", None), ["il", "a", "1000", "500", "restent"])
        self.assertEqual(voxcheck.normalize("En 2026 500 personnes.", None), ["en", "2026", "500", "personnes"])
        self.assertEqual(voxcheck.normalize("10 000 steps, 1,000,000 people"), ["10000", "steps", "1000000", "people"])
        line = [{"id": "1", "text": "Etape 1, 250 grammes."}]
        self.assertTrue(voxcheck.check(line, say("Etape 1, 250 grammes."), "fr")["ok"])

    def test_number_glued_to_a_unit_or_an_hour(self):
        for apart, glued, lang in [("Rendez-vous a 21 h 30.", "Rendez-vous a 21h30.", "fr"),
                                   ("Ajoutez 250 g de farine.", "Ajoutez 250g de farine.", "fr"),
                                   ("Il court 5 km.", "Il court 5km.", "fr"), ("It weighs 10 kg.", "It weighs 10kg.", "en")]:
            for code in (lang, None):
                with self.subTest(glued=glued, lang=code):
                    self.assertEqual(voxcheck.normalize(glued, code), voxcheck.normalize(apart, code))
        # the hour is split, and its minutes are still not glued to the number after the comma
        self.assertEqual(voxcheck.normalize("A 21h30, 500 personnes.", None), ["a", "21", "h", "30", "500", "personnes"])
        self.assertEqual(voxcheck.normalize("10² et ①", "fr"), ["10²", "et", "①"])

    def test_abbreviated_ordinals(self):
        with mock.patch.dict(sys.modules, {"num2words": None}):        # cannot be spelled: kept as written
            self.assertEqual(voxcheck.normalize("Le 1er mai, au 2e", "fr"), ["le", "1er", "mai", "au", "2e"])
        self.assertEqual(voxcheck.normalize("Le 1er mai", None), ["le", "1er", "mai"])
        if not has_num2words():
            self.skipTest("num2words not installed")
        for short, words, lang in [("Le 1er mai.", "Le premier mai.", "fr"), ("Le 2e étage.", "Le deuxième étage.", "fr"),
                                   ("Au 18ème siècle.", "Au dix-huitième siècle.", "fr"),
                                   ("The 2nd floor.", "The second floor.", "en"), ("The 21st century.", "The twenty-first century.", "en")]:
            with self.subTest(short=short):
                self.assertEqual(voxcheck.normalize(short, lang), voxcheck.normalize(words, lang))
                self.assertEqual(voxcheck.check([{"id": "1", "text": words}], say(short), lang)["lines"][0]["share"], 1.0)

    def test_percent_sign_is_read_as_words(self):
        self.assertEqual(voxcheck.normalize("50% des gens.", "fr"), voxcheck.normalize("50 pour cent des gens.", "fr"))
        self.assertEqual(voxcheck.normalize("Only 5%.", "en"), voxcheck.normalize("Only 5 percent.", "en"))
        self.assertEqual(voxcheck.normalize("50%"), ["50"])                       # unknown language: as before
        line = [{"id": "1", "text": "Only 5 per cent."}]
        self.assertEqual(voxcheck.check(line, say("Only 5%."), "en")["lines"][0]["share"], 1.0)
        if has_num2words():
            line = [{"id": "1", "text": "Cinquante pour cent des gens."}]
            self.assertEqual(voxcheck.check(line, say("50% des gens."), "fr")["lines"][0]["share"], 1.0)

    def test_currency_after_a_magnitude_word(self):
        for lang in ("en", None):
            self.assertEqual(voxcheck.normalize("It raised $2 million.", lang), voxcheck.normalize("It raised 2 million dollars.", lang))
            self.assertEqual(heard("It raised $2 million.", lang), voxcheck.normalize("It raised 2 million dollars.", lang))
        self.assertEqual(voxcheck.normalize("€3 milliards"), ["3", "milliards", "euros"])
        line = [{"id": "1", "text": "It raised 2 million dollars."}]
        self.assertEqual(voxcheck.check(line, say("It raised $2 million."), "en")["lines"][0]["share"], 1.0)

    def test_ligatures(self):
        self.assertEqual(voxcheck.normalize("Mon cœur bat."), voxcheck.normalize("Mon coeur bat."))
        self.assertEqual(voxcheck.normalize("ex æquo, Œuvre"), ["ex", "aequo", "oeuvre"])
        line = [{"id": "1", "text": "Mon coeur bat."}]
        self.assertEqual(voxcheck.check(line, say("Mon cœur bat."), "fr")["lines"][0]["share"], 1.0)

    def test_indic_vowel_signs_stay_in_their_word(self):
        self.assertEqual(len(voxcheck._tokens("नमस्ते दुनिया")), 2)
        self.assertEqual(len(voxcheck._tokens("আমি বাংলায় কথা "
                                              "বলি")), 4)
        self.assertEqual(voxcheck._tokens("L'Été, déjà ! snake_case"), ["l", "ete", "deja", "snake", "case"])

    def test_regional_language_codes(self):
        if not has_num2words():
            self.skipTest("num2words not installed")
        from num2words import num2words
        try:
            if num2words(70, lang="fr_BE") != "septante" or num2words(16, lang="pt_BR") != "dezesseis":
                self.skipTest("this num2words has no Belgian French or Brazilian Portuguese")
        except NotImplementedError:
            self.skipTest("this num2words has no Belgian French or Brazilian Portuguese")
        for code in ("fr-BE", "fr-be", "fr_BE"):
            self.assertEqual(voxcheck._number_words(70, code), ["septante"])
        self.assertEqual(voxcheck._number_words(16, "pt-BR"), ["dezesseis"])
        self.assertEqual(voxcheck.normalize("80", "fr-XX"), ["quatre", "vingt"])

    def test_absurd_numbers_neither_crash_nor_hang(self):
        asked = []

        def fake_num2words(n, lang="en", to="cardinal"):
            asked.append((n, lang))
            if lang.startswith("am"):
                raise AssertionError("num2words never returns on some 7-digit numbers in Amharic")
            raise AttributeError("'NoneType' object has no attribute 'lower'")   # Vietnamese, over 60 digits
        with mock.patch.dict(sys.modules, {"num2words": types.SimpleNamespace(num2words=fake_num2words)}):
            self.assertEqual(voxcheck.normalize("9" * 61, "vi"), ["9" * 61])
            self.assertEqual(voxcheck.normalize("1234567", "am"), ["1234567"])
            # num2words reads a code it does not know by its first two letters: these are Amharic too
            for code in ("amh", "amharic", "am-ET"):
                self.assertEqual(voxcheck.normalize("1234567", code), ["1234567"])
        self.assertEqual([lang for _, lang in asked], ["vi"])
        with self.assertRaises(ValueError):
            voxcheck._as_float(10 ** 400, "start")


class Inputs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p = Path(self.tmp.name)

    def write(self, name, text):
        path = self.p / name
        path.write_text(text, encoding="utf-8")
        return path

    def words(self, path):
        return [voxcheck._tokens(l["text"]) for l in voxcheck.read_script(path)]

    def test_stage_directions_in_subtitles_and_json(self):
        srt = ("1\n00:00:00,000 --> 00:00:04,000\n[Musique]\n\n2\n00:00:04,000 --> 00:00:06,000\n[rires] Bonjour\n\n"
               "3\n00:00:06,000 --> 00:00:07,000\n{\\an8}Salut [Mu\nsique] toi\n")
        self.assertEqual(self.words(self.write("s.srt", srt)), [["bonjour"], ["salut", "toi"]])
        vtt = "WEBVTT\n\n00:00.000 --> 00:04.000\n[Music]\n\n00:04.000 --> 00:06.000\nWelcome <b>back</b>\n"
        self.assertEqual(self.words(self.write("s.vtt", vtt)), [["welcome", "back"]])
        timeline = [{"text": "Bonjour [pause] <break time=\"1s\"/> à tous"}, {"text": "[pause]"}, {"text": "<break/>"}]
        self.assertEqual(self.words(self.write("s.json", json.dumps(timeline))), [["bonjour", "a", "tous"]])

    def test_subtitle_timestamps_without_milliseconds_indented_or_inverted(self):
        for name, srt in [("plain.srt", "1\n00:00:01 --> 00:00:02\nBonjour\n"),
                          ("indent.srt", "1\n  00:00:01,000 --> 00:00:02,000\nBonjour\n")]:
            self.assertEqual(voxcheck.read_script(self.write(name, srt)),
                             [{"id": "1", "text": "Bonjour", "start": 1.0, "end": 2.0}], name)
        with self.assertRaises(ValueError) as ctx:
            voxcheck.read_script(self.write("inverse.srt", "1\n00:00:05,000 --> 00:00:02,000\nBonjour tout le monde.\n"))
        self.assertIn("before start", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            voxcheck.read_script(self.write("nostamp.srt", "1\n00:00:01;000 -> 00:00:02;000\nBonjour\n"))
        self.assertIn("timestamp", str(ctx.exception))

    def test_subtitles_without_blank_lines_between_them(self):
        srt = ("1\n00:00:01,000 --> 00:00:02,500\nBienvenue sur la chaine.\n2\n00:00:03,000 --> 00:00:04,500\n"
               "On commence tout de suite.\n3\n00:00:05,000 --> 00:00:06,500\nMerci de votre attention.\n")
        lines = voxcheck.read_script(self.write("s.srt", srt))
        self.assertEqual([(l["id"], l["text"], l["start"]) for l in lines],
                         [("1", "Bienvenue sur la chaine.", 1.0), ("2", "On commence tout de suite.", 3.0),
                          ("3", "Merci de votre attention.", 5.0)])

    def test_subtitle_html_entities(self):
        vtt = ("WEBVTT\n\n00:01.000 --> 00:02.500\nQuestions &amp; réponses.\n\n00:03.000 --> 00:04.500\n"
               "L&#39;été est là.\n\n00:05.000 --> 00:06.500\nFin&nbsp;du direct.\n")
        lines = voxcheck.read_script(self.write("s.vtt", vtt))
        self.assertEqual(lines[0]["text"], "Questions & réponses.")
        self.assertEqual([voxcheck._tokens(l["text"]) for l in lines],
                         [["questions", "reponses"], ["l", "ete", "est", "la"], ["fin", "du", "direct"]])

    def test_subtitle_ids_are_their_own_numbers(self):
        srt = ("1\n00:00:01,000 --> 00:00:02,000\n[Musique]\n\n2\n00:00:03,000 --> 00:00:04,000\nHello world\n\n"
               "3\n00:00:05,000 --> 00:00:06,000\n♪\n\n4\n00:00:07,000 --> 00:00:08,000\nSecond line here\n")
        self.assertEqual([l["id"] for l in voxcheck.read_script(self.write("s.srt", srt))], ["2", "4"])
        vtt = ("WEBVTT\n\nintro\n00:01.000 --> 00:02.000\n♪\n\ncue-b\n00:03.000 --> 00:04.000\nBonjour\n\n"
               "00:05.000 --> 00:06.000\nSalut\n")
        self.assertEqual([l["id"] for l in voxcheck.read_script(self.write("s.vtt", vtt))], ["cue-b", "002"])
        twice = "5\n00:00:01,000 --> 00:00:02,000\nHello\n\n5\n00:00:03,000 --> 00:00:04,000\nWorld\n"
        self.assertEqual([l["id"] for l in voxcheck.read_script(self.write("twice.srt", twice))], ["5", "002"])

    def test_webvtt_digits_header_lines_and_ids_with_a_comma(self):
        with self.subTest("no blank line between two cues: in a .vtt, a last line of digits is spoken"):
            glued = ("WEBVTT\n00:00:01.000 --> 00:00:03.000\nLe code d'acces est\n4096\n"
                     "00:00:04.000 --> 00:00:05.000\nMerci.\n")
            self.assertEqual([(l["id"], l["text"]) for l in voxcheck.read_script(self.write("glued.vtt", glued))],
                             [("001", "Le code d'acces est 4096"), ("002", "Merci.")])
        with self.subTest("the lines that follow WEBVTT in its own block are its header, not an id"):
            head = "WEBVTT\nKind: captions\nLanguage: fr\n00:00:01.000 --> 00:00:02.000\nBonjour.\n"
            self.assertEqual([l["id"] for l in voxcheck.read_script(self.write("head.vtt", head))], ["001"])
        with self.subTest("identifiers with a comma are quoted in 'listen again': the list reads one way only"):
            ids = ("WEBVTT\n\nScene 1, take 2\n00:00:01.000 --> 00:00:02.000\nHello there.\n\nScene 2, take 1\n"
                   "00:00:03.000 --> 00:00:04.000\nGoodbye now.\n\n3\n00:00:05.000 --> 00:00:06.000\nSee you.\n")
            tr = self.write("t.json", json.dumps({"language": "en", "words": say("See you.", 5.0)}))
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                code = voxcheck.main([str(self.write("m.mp4", "x")), str(self.write("ids.vtt", ids)), "--transcript",
                                      str(tr)])
            self.assertEqual(code, 3)
            self.assertIn('listen again: "Scene 1, take 2", "Scene 2, take 1"\n', out.getvalue())

    def test_unclosed_brackets_stay_fast(self):
        for name, text in [("s.txt", "a<" * 30000 + " end\n"), ("b.txt", "a[" * 30000 + " end\n"),
                           ("s.srt", "1\n00:00:01,000 --> 00:00:02,000\n" + "a<" * 40000 + " end\n"),
                           ("c.srt", "1\n00:00:01,000 --> 00:00:02,000\n" + "a{" * 40000 + " end\n")]:
            path = self.write(name, text)
            begin = time.perf_counter()
            voxcheck.read_script(path)
            self.assertLess(time.perf_counter() - begin, 1.0, name)

    def run_main(self, script_items, words):
        media = self.write("fake.mp4", "x")
        script = self.write("s.json", json.dumps(script_items))
        tr = self.write("t.json", json.dumps({"language": "en", "words": words}))
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = voxcheck.main([str(media), str(script), "--transcript", str(tr)])
        return code, [l for l in out.getvalue().splitlines() if l.startswith("note:")]

    TIMELINE = [{"id": "a", "text": "Welcome to the channel.", "start": 0.0, "end": 1.6},
                {"id": "b", "text": "Today we fix a leaking tap.", "start": 1.6, "end": 5.4},
                {"id": "c", "text": "You only need one wrench.", "start": 5.4, "end": 9.0}]

    def test_partly_timed_json_says_it_is_checked_untimed(self):
        words = say(SPOKEN)
        self.assertEqual(self.run_main(self.TIMELINE, words), (0, []))
        no_end = self.TIMELINE[:2] + [{"id": "c", "text": "You only need one wrench.", "start": 5.4}]
        code, notes = self.run_main(no_end, words)
        self.assertEqual(code, 0)
        self.assertTrue(any("untimed" in n and ": c;" in n for n in notes), notes)
        starts_only = [{"id": l["id"], "text": l["text"], "start": l["start"]} for l in self.TIMELINE]
        code, notes = self.run_main(starts_only, words)
        self.assertTrue(any("untimed" in n and "a, b, c" in n for n in notes), notes)

    def test_times_after_the_last_word_heard_are_noted(self):
        words = say(SPOKEN)
        in_ms = [dict(l, start=l["start"] * 1000, end=l["end"] * 1000) for l in self.TIMELINE]
        code, notes = self.run_main(in_ms, words)
        self.assertEqual(code, 3)
        self.assertTrue(any("after the last word heard" in n and "b, c" in n and "seconds" in n for n in notes), notes)
        self.assertEqual(self.run_main(self.TIMELINE, words), (0, []))


class Alignment(unittest.TestCase):
    def test_missing_short_line_next_to_a_misheard_name_is_flagged(self):
        # with "voila", the gap is still 74 % alike, letter by letter: before the fix, "Voilà." shared the name's credit
        lines = [{"id": "001", "text": "Le hameau s'appelle Vellmora di Quessa."}, {"id": "002", "text": "Voilà."},
                 {"id": "003", "text": "On y monte en deux heures depuis le vieux moulin."}]
        r = voxcheck.check(lines, say("Le hameau s'appelle Velmora Dikessa. On y monte en deux heures depuis le vieux moulin."),
                           "fr")
        self.assertEqual(r["relisten"], ["002"])
        self.assertEqual((r["lines"][1]["share"], r["lines"][1]["heard"], r["lines"][1]["start"]), (0.0, "", None))
        self.assertEqual(r["lines"][0]["heard"], "le hameau s appelle velmora dikessa")
        r = voxcheck.check(lines, say("Le hameau s'appelle Velmora Dikessa. Voilà. On y monte en deux heures depuis le vieux "
                                      "moulin."), "fr")
        self.assertTrue(r["ok"])

        lines = [{"id": "1", "text": "Read Les Miserables, then Middlemarch."}, {"id": "2", "text": "Next week."},
                 {"id": "3", "text": "We start with the first chapter tomorrow."}]
        r = voxcheck.check(lines, say("Read Lay Miserable then Midlemarch. We start with the first chapter tomorrow."), "en")
        self.assertEqual(r["relisten"], ["2"])
        self.assertTrue(r["lines"][0]["heard"].endswith("midlemarch"), r["lines"][0]["heard"])

    def test_a_missing_line_of_two_or_three_letters_next_to_a_misheard_name_is_flagged(self):
        # "Ah." is never said; the next line opens on a name that Whisper writes without its silent h. Half of
        # "ah" (its "a") is found in "almora" by chance: that must not be enough.
        lines = [{"id": "001", "text": "Bonjour a tous et bienvenue."}, {"id": "002", "text": "Nous arrivons enfin au village."},
                 {"id": "003", "text": "Ah."}, {"id": "004", "text": "Hallmora se reveille sous la neige."},
                 {"id": "005", "text": "Merci de nous avoir suivis."}]
        heard = ("Bonjour a tous et bienvenue. Nous arrivons enfin au village. almora se reveille sous la neige. "
                 "Merci de nous avoir suivis.")
        r = voxcheck.check(lines, say(heard), "fr")
        self.assertEqual(r["relisten"], ["003"], [(l["id"], l["share"]) for l in r["lines"]])
        self.assertEqual((r["lines"][2]["share"], r["lines"][2]["heard"]), (0.0, ""))
        self.assertEqual(r["lines"][3]["heard"], "almora se reveille sous la neige")
        r = voxcheck.check(lines, say(heard.replace("village. ", "village. Ah. ")), "fr")
        self.assertTrue(r["ok"], [(l["id"], l["share"]) for l in r["lines"]])
        # three letters: all of them must be found ("non" shares two of them with "noakchott")
        r = voxcheck.check([lines[1], {"id": "002", "text": "Non."}, {"id": "003", "text": "Nouakchott se reveille sous la neige."}],
                           say("Nous arrivons enfin au village. noakchott se reveille sous la neige."), "fr")
        self.assertEqual(r["relisten"], ["002"], [(l["id"], l["share"]) for l in r["lines"]])

    def test_a_short_line_said_between_two_misheard_names_passes(self):
        # "ah" is heard right, but alone between two misheard names: its lone exact match is set aside as a
        # coincidence, and the line keeps its letters only because it is heard word for word inside the gap
        lines = [{"id": "001", "text": "Nous arrivons enfin a Vellmora."}, {"id": "002", "text": "Ah."},
                 {"id": "003", "text": "Hallmora se reveille sous la neige."}]
        r = voxcheck.check(lines, say("Nous arrivons enfin a velmora. Ah. allmora se reveille sous la neige."), "fr")
        self.assertEqual(r["relisten"], [], [(l["id"], l["share"]) for l in r["lines"]])

    def test_a_short_name_with_a_letter_dropped_keeps_its_credit_next_to_another_misheard_name(self):
        # "Lou" written "lu" passes alone (80 % of its letters); next to "Xandor" written "zandor", it must pass too
        lines = [{"id": "001", "text": "Bonjour a tous et bienvenue."}, {"id": "002", "text": "Voici Lou."},
                 {"id": "003", "text": "Xandor habite ici."}, {"id": "004", "text": "Merci de nous avoir suivis."}]
        r = voxcheck.check(lines, say("Bonjour a tous et bienvenue. voici lu zandor habite ici. Merci de nous avoir "
                                      "suivis."), "fr")
        self.assertEqual(r["relisten"], [], [(l["id"], l["share"]) for l in r["lines"]])
        # and a missing "ah" does not pass for having a right word next to it ("Regardez, ah.")
        lines = [{"id": "001", "text": "Nous arrivons enfin au village."}, {"id": "002", "text": "Regardez, ah."},
                 {"id": "003", "text": "Hallmora se reveille sous la neige."}]
        r = voxcheck.check(lines, say("Nous arrivons enfin au village. regardez almora se reveille sous la neige."), "fr")
        self.assertEqual(r["relisten"], ["002"], [(l["id"], l["share"]) for l in r["lines"]])

    def test_two_misheard_names_side_by_side_keep_their_credit(self):
        # every line is said; the end of line 2 and the start of line 3 are names that Whisper writes its own way
        lines = [{"id": "001", "text": "Bonjour a tous et bienvenue."}, {"id": "002", "text": "Le village se nomme Xyndou Zira."},
                 {"id": "003", "text": "Chesan connait bien la region."}, {"id": "004", "text": "Merci de nous avoir suivis."}]
        r = voxcheck.check(lines, say("Bonjour a tous et bienvenue. Le village se nomme xyno zaa cheskn connait bien la "
                                      "region. Merci de nous avoir suivis."), "fr")
        self.assertEqual(r["relisten"], [], [(l["id"], l["share"]) for l in r["lines"]])

    def test_near_match_across_two_lines_keeps_both(self):
        lines = [{"id": "1", "text": "We walked to Vellmora"}, {"id": "2", "text": "di Quessa near the old mill today."}]
        r = voxcheck.check(lines, say("We walked to Velmora Dikessa near the old mill today."))
        self.assertTrue(r["ok"])
        self.assertIn("velmora", r["lines"][0]["heard"])
        self.assertTrue(r["lines"][1]["heard"].startswith("dikessa"), r["lines"][1]["heard"])
        self.assertIsNotNone(r["lines"][1]["start"])

    def test_partly_timed_script_stays_untimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            path.write_text(json.dumps([{"id": "1", "text": SCRIPT[0]["text"], "start": 0.0, "end": 1.5},
                                        {"id": "2", "text": SCRIPT[2]["text"]}]), encoding="utf-8")
            lines = voxcheck.read_script(path)
        r = voxcheck.check(lines, say(f"{SCRIPT[0]['text']} {SCRIPT[2]['text']}"))
        self.assertFalse(r["timed"])
        self.assertTrue(r["ok"])

    def test_threshold_reached_exactly_counts_as_found(self):
        line = [{"id": "1", "text": "one two three four five six seven eight nine ten"}]
        r = voxcheck.check(line, say("one two three four five six seven"))
        self.assertEqual(r["lines"][0]["share"], 0.7)
        self.assertTrue(r["ok"])

    def test_timed_lines_listed_out_of_order(self):
        lines = [{"id": "b", "text": "Nous allons poncer la planche.", "start": 5.0, "end": 9.0},
                 {"id": "c", "text": "Puis nous la vernissons avec soin.", "start": 10.0, "end": 14.0},
                 {"id": "a", "text": "Bienvenue dans cet atelier de menuiserie aujourd'hui.", "start": 0.0, "end": 4.0}]
        words = say("Bienvenue dans cet atelier de menuiserie aujourd'hui.", 0.5) + say("Nous allons poncer la planche.", 5.5) \
            + say("Puis nous la vernissons avec soin.", 10.5)
        r = voxcheck.check(lines, words, "fr")
        self.assertTrue(r["ok"])
        self.assertEqual(r["extra"], [])
        self.assertEqual([l["id"] for l in r["lines"]], ["b", "c", "a"])

    def test_a_script_that_matches_nothing_is_checked_quickly(self):
        rng = random.Random(3)

        def text(syllables, n):
            return ["".join(rng.choice(syllables) for _ in range(rng.randint(1, 3))) for _ in range(n)]
        script = text("ba be bi bo bu da de di do la le li lo ma me mi mo na ne ni ra re ri sa se si ta te ti".split(), 3000)
        lines = [{"id": str(k), "text": " ".join(script[i:i + 37])} for k, i in enumerate(range(0, 3000, 37))]
        words = [{"word": w, "start": i * 0.4, "end": i * 0.4 + 0.3}
                 for i, w in enumerate(text("ghw kst thr wyx zhk qul yph xth wrk sgh tch ght phw kny".split(), 3000))]
        begin = time.perf_counter()
        r = voxcheck.check(lines, words, "fr")
        self.assertLess(time.perf_counter() - begin, 3.0)
        self.assertEqual(len(r["relisten"]), len(lines))


L1, L2, L3 = (l["text"] for l in SCRIPT)


class SecondPass(unittest.TestCase):
    def setUp(self):
        self.audio = [0.0] * (voxcheck.RATE * 20)
        self.orig = say(L1, start=5.0) + say(L3, start=12.0)        # line 2 is missing, 1 and 3 are found
        self.data = {"words": list(self.orig), "language": "en"}
        self.res = voxcheck.check(SCRIPT, self.data["words"], "en")
        self.assertEqual([r["ok"] for r in self.res["lines"]], [True, False, True])

    def listen(self, fresh, lines=SCRIPT, data=None, res=None):
        with mock.patch.object(voxcheck, "load_audio", return_value=self.audio), \
                mock.patch.object(voxcheck, "_run_whisper", return_value=(fresh, "en", "faster-whisper")):
            return voxcheck.listen_again("fake.mp4", lines, data or self.data, res or self.res)

    def test_a_slice_that_loses_one_found_line_is_refused(self):
        self.listen(say(L1, start=5.0))                             # line 1 heard again, line 3 lost
        self.assertEqual(self.data["words"], self.orig)

    def test_a_hole_between_two_found_lines_is_recovered(self):
        self.listen(say(L1, start=5.0) + say(L2, start=8.0) + say(L3, start=12.0))
        after = voxcheck.check(SCRIPT, self.data["words"], "en")
        self.assertTrue(after["ok"], after["relisten"])

    def test_a_stray_word_that_lengthens_a_neighbour_does_not_shrink_the_slice(self):
        spoken = say(L1, start=5.0) + say(L2, start=7.0) + say(L3, start=12.0)
        first = say("Welcome to the chanel", start=5.0) + [{"word": "channel", "start": 10.0, "end": 10.3}] \
            + say(L3, start=12.0)
        data = {"words": list(first), "language": "en"}
        res = voxcheck.check(SCRIPT, data["words"], "en")
        self.assertEqual([r["ok"] for r in res["lines"]], [True, False, True])

        def heard_on_slice(audio, model, lang, engine, device, offset=0.0):
            end = offset + len(audio) / voxcheck.RATE
            return [w for w in spoken if w["start"] >= offset and w["end"] <= end], "en", "faster-whisper"
        with mock.patch.object(voxcheck, "load_audio", return_value=self.audio), \
                mock.patch.object(voxcheck, "_run_whisper", side_effect=heard_on_slice):
            slices = voxcheck.listen_again("fake.mp4", SCRIPT, data, res)
        # from the start of line 1 to the end of line 3, plus 2 s on each side
        self.assertEqual([(round(a, 2), round(b, 2)) for a, b in slices], [(3.0, 15.9)])
        self.assertTrue(voxcheck.check(SCRIPT, data["words"], "en")["ok"])

    def test_timed_slice_bounds(self):
        lines = [{"id": "1", "text": "hello world", "start": 10.0, "end": 11.0}]
        for margin, expected in ((0.0, [(8.0, 13.0)]), (1.5, [(6.5, 14.5)])):     # its time +/- (margin + 2 s)
            with self.subTest(margin=margin):
                data = {"words": [], "language": "en"}
                res = voxcheck.check(lines, [], "en", margin=margin)
                with mock.patch.object(voxcheck, "load_audio", return_value=[0.0] * (voxcheck.RATE * 25)), \
                        mock.patch.object(voxcheck, "_run_whisper", return_value=([], "en", "faster-whisper")):
                    slices = voxcheck.listen_again("fake.mp4", lines, data, res, margin=margin, pad=2.0)
                self.assertEqual(slices, expected)

    def test_a_word_on_an_inner_edge_is_kept_once(self):
        def seq(text, start):
            return [{"word": w, "start": start + i * 0.5, "end": start + i * 0.5 + 0.45} for i, w in enumerate(text.split())]
        lines = [{"id": "1", "text": "Bonjour voici la menuiserie."}, {"id": "2", "text": "Nous parlons du bois."},
                 {"id": "3", "text": "Le chene est un bois tres dur."}, {"id": "4", "text": "Merci de votre attention."}]
        first = seq("Bonjour voici la", 2.2) + [{"word": "menuiserie.", "start": 3.7, "end": 4.2}] \
            + seq("Nous parlons du bois.", 5.0) + seq("Merci de votre attention.", 12.0)
        # heard again: the same word, its timing moved by 0.15 s, now inside the slice
        fresh = [{"word": "menuiserie.", "start": 3.85, "end": 4.35}] + seq("Nous parlons du bois.", 5.0) \
            + seq("Le chene est un bois tres dur.", 8.0) + seq("Merci de votre attention.", 12.0)
        data = {"words": list(first), "language": "fr"}
        res = voxcheck.check(lines, data["words"], "fr")
        self.assertEqual(res["relisten"], ["3"])
        self.listen(fresh, lines, data, res)
        self.assertEqual([w["word"] for w in data["words"]].count("menuiserie."), 1)
        self.assertTrue(voxcheck.check(lines, data["words"], "fr")["ok"])

    def test_the_guard_uses_the_threshold_given_to_main(self):
        ten = "one two three four five six seven eight nine ten"
        first = {"words": say(ten, start=5.0) + say(L3, start=12.0), "language": "en",
                 "engine": "faster-whisper", "model": "small", "cached": False}
        # listening again finds line 2 but loses two words of line 1 (8/10 = 80 %)
        spoken = say("one two three four five six seven eight", start=5.0) + say(L2, start=9.5) + say(L3, start=12.0)

        def on_slice(audio, model, lang, engine, device, offset=0.0):
            end = offset + len(audio) / voxcheck.RATE
            return [w for w in spoken if w["start"] >= offset and w["end"] <= end], "en", "faster-whisper"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            media, script, report = p / "fake.mp4", p / "s.txt", p / "r.json"
            media.write_bytes(b"x")
            script.write_text("\n".join([ten, L2, L3]), encoding="utf-8")
            with mock.patch.object(voxcheck, "transcribe", return_value=first), \
                    mock.patch.object(voxcheck, "load_audio", return_value=self.audio), \
                    mock.patch.object(voxcheck, "_run_whisper", side_effect=on_slice), \
                    mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(p / "cache")}), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                voxcheck.main([str(media), str(script), "--threshold", "0.9", "--json", str(report)])
            lines = json.loads(report.read_text(encoding="utf-8"))["lines"]
        self.assertTrue(lines[0]["ok"], "line 1, found at 100 %, was lost by the second pass")


class CommandLine(unittest.TestCase):
    """main() as a user or a program sees it: exit codes, messages, the --json report, the cache."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p = Path(self.tmp.name)
        self.media = self.write("fake.mp4", "not a video")
        self.script = self.write("s.txt", "\n".join(l["text"] for l in SCRIPT))

    def write(self, name, text):
        path = self.p / name
        path.write_text(text, encoding="utf-8")
        return path

    def words(self, words, name="t.json"):
        return self.write(name, json.dumps({"language": "en", "words": words}))

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = voxcheck.main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()

    def report(self, *args):
        path = self.p / "report.json"
        if path.exists():
            path.unlink()
        code, out, err = self.run_main(*args, "--json", path)
        return code, out, err, (json.loads(path.read_text(encoding="utf-8")) if path.exists() else None)

    def first_pass(self, spoken):
        return {"words": say(spoken), "language": "en", "engine": "faster-whisper", "model": "small", "cached": False}

    def test_comment_lines_are_counted_and_a_spoken_looking_one_is_quoted(self):
        # "#1 tip..." is a spoken line to its writer and a comment to the tool: the note counts the lines skipped and
        # quotes first a line where # touches a word or a number, rather than the title of the script
        script = self.write("c.txt", "# scene 1\n" + "\n".join(l["text"] for l in SCRIPT) + "\n  #1 tip: never skip this\n")
        code, out, _ = self.run_main(self.media, script, "--transcript", self.words(say(SPOKEN)))
        self.assertEqual(code, 0)
        self.assertIn('note: 2 line(s) starting with # skipped as comments, not checked; one of them: '
                      '"#1 tip: never skip this"', out)
        script = self.write("t.md", "# How to fix a tap\n" + "\n".join(l["text"] for l in SCRIPT) + "\n## Shot 2\n")
        code, out, _ = self.run_main(self.media, script, "--transcript", self.words(say(SPOKEN)))
        self.assertIn('note: 2 line(s) starting with # skipped as comments, not checked; one of them: '
                      '"# How to fix a tap"', out)
        code, out, _ = self.run_main(self.media, self.script, "--transcript", self.words(say(SPOKEN)))
        self.assertNotIn("skipped as comments", out)

    def test_a_second_pass_that_would_hear_nothing_new_is_not_done_and_said_so(self):
        audio = [0.0] * (voxcheck.RATE * 10)
        why = "their slice would be the whole file, already heard by the first pass"
        for spoken in ("", "something else entirely was said here"):    # a silent render, the wrong script
            with self.subTest(spoken=spoken):
                with mock.patch.object(voxcheck, "transcribe", return_value=self.first_pass(spoken)), \
                        mock.patch.object(voxcheck, "load_audio", return_value=audio), \
                        mock.patch.object(voxcheck, "_run_whisper") as run:
                    code, out, _ = self.run_main(self.media, self.script)
                self.assertEqual(code, 3)
                run.assert_not_called()
                self.assertIn(f"second pass: nothing listened to again for 3 flagged line(s): {why}", out)

    def test_help_and_usage_errors_to_a_reader_gone_are_no_crash(self):
        # as argparse itself does: "voxcheck --help | head" must not end in a broken pipe trace
        class Gone(io.StringIO):
            def write(self, s):
                raise BrokenPipeError(32, "Broken pipe")
        with redirect_stdout(Gone()), redirect_stderr(Gone()), self.assertRaises(SystemExit) as end:
            voxcheck.main(["--help"])
        self.assertEqual(end.exception.code, 0)
        with redirect_stdout(io.StringIO()), redirect_stderr(Gone()), self.assertRaises(SystemExit) as end:
            voxcheck.main([str(self.media)])                     # no script: a usage error
        self.assertEqual(end.exception.code, 2)

    # ------------------------------------------------------------ mutation ----

    def test_mutation_says_the_file_is_not_judged_and_reports_it(self):
        # line 3 is really missing: --mutation still only answers "is the mutation caught?"
        code, out, _, rep = self.report(self.media, self.script, "--transcript", self.words(say(f"{L1} {L2}")),
                                        "--mutation")
        self.assertEqual(code, 0)
        self.assertIn("this run does not judge the file: run it again without --mutation for the verdict", out)
        self.assertEqual((rep["mutation"], rep["ok"], rep["exit_code"]), ({"line": "002", "caught": True}, False, 0))
        help_text = io.StringIO()
        with redirect_stdout(help_text), self.assertRaises(SystemExit):
            voxcheck.main(["-h"])
        self.assertIn("This run does not judge the file: exit code 0 = caught, 1 = not caught",
                      " ".join(help_text.getvalue().split()))
        self.assertIn("With --mutation the file is not judged", " ".join(voxcheck.__doc__.split()))

    def test_mutation_is_done_on_a_line_found_without_it(self):
        cut = self.words(say(f"{L1} Today we fix. {L3}"))             # line 2 fails already: mutating it proves nothing
        code, out, _ = self.run_main(self.media, self.script, "--transcript", cut, "--mutation")
        self.assertIn("MUTATION: line 001 replaced", out)
        self.assertEqual(code, 0)
        code, out, _, rep = self.report(self.media, self.script, "--transcript", self.words([], "empty.json"), "--mutation")
        self.assertIn("mutation inconclusive", out)                     # nothing heard: nothing to prove
        self.assertEqual((code, rep["mutation"]), (1, {"line": None, "caught": False}))

    def test_mutation_is_judged_by_position_when_ids_repeat(self):
        script = self.write("dup.json", json.dumps([{"id": "x", "text": L1}, {"id": "x", "text": L2},
                                                     {"id": "y", "text": L3}]))
        # the foreign sentence is really said: the check cannot fail here, whatever the other "x" does
        tr = self.words(say(f"{L2} {voxcheck.MUTATION_LINE} {L3}"))
        code, out, _ = self.run_main(self.media, script, "--transcript", tr, "--mutation")
        self.assertIn("mutation NOT caught", out)
        self.assertEqual(code, 1)

    def test_mutation_not_caught_gives_1(self):
        for name, spoken in (("said.json", f"{L1} {voxcheck.MUTATION_LINE} {L3}"),
                             ("said_no3.json", f"{L1} {voxcheck.MUTATION_LINE}")):
            with self.subTest(name):
                code, out, _ = self.run_main(self.media, self.script, "--transcript", self.words(say(spoken), name),
                                             "--mutation")
                self.assertIn("mutation NOT caught: do not trust this check here.", out)
                self.assertEqual(code, 1)

    # -------------------------------------------------------------- inputs ----

    def test_the_json_written_by_whisper_is_read(self):
        words = [dict(w, word=" " + w["word"], probability=0.9) for w in say(SPOKEN)]
        native = self.write("whisper.json", json.dumps({"text": SPOKEN, "language": "en", "segments": [
            {"id": 0, "start": 0.0, "end": 1.6, "text": L1, "words": words[:4]},
            {"id": 1, "start": 1.6, "end": 6.0, "text": f"{L2} {L3}", "words": words[4:]}]}))
        data = voxcheck.read_transcript(native)
        self.assertEqual((len(data["words"]), data["language"]), (len(words), "en"))
        self.assertEqual(self.run_main(self.media, self.script, "--transcript", native)[0], 0)
        no_words = self.write("no_words.json", json.dumps({"text": SPOKEN, "segments": [{"id": 0, "text": SPOKEN}]}))
        with self.assertRaises(ValueError) as ctx:
            voxcheck.read_transcript(no_words)
        self.assertIn("--word_timestamps True", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            voxcheck.read_transcript(self.write("other.json", json.dumps({"lines": []})))
        self.assertIn('{"words": [{"word", "start", "end"}, ...]}', str(ctx.exception))

    def test_files_that_are_not_utf8(self):
        utf16 = self.p / "s16.txt"
        utf16.write_text(f"{L1}\n{L2}\n", encoding="utf-16")         # what > writes in Windows PowerShell 5.1
        self.assertEqual([l["text"] for l in voxcheck.read_script(utf16)], [L1, L2])
        tr16 = self.p / "t16.json"
        tr16.write_text(json.dumps({"language": "en", "words": say(SPOKEN)}), encoding="utf-16")
        self.assertEqual(len(voxcheck.read_transcript(tr16)["words"]), len(SPOKEN.split()))
        old_srt = self.p / "old.srt"
        old_srt.write_bytes("1\n00:00:01,000 --> 00:00:02,000\nDéjà là.\n".encode("cp1252"))
        old_tr = self.p / "old.json"
        old_tr.write_bytes(json.dumps({"words": [{"word": "déjà", "start": 0, "end": 1}]},
                                      ensure_ascii=False).encode("cp1252"))
        for path, read in ((old_srt, voxcheck.read_script), (old_tr, voxcheck.read_transcript)):
            with self.subTest(path.name), self.assertRaises(ValueError) as ctx:
                read(path)
            self.assertIn(path.name, str(ctx.exception))
            self.assertIn("not UTF-8 text", str(ctx.exception))

    def test_unsupported_script_formats_are_refused(self):
        ass = self.write("subs.ass", "[Script Info]\nTitle: demo\n\n[Events]\n"
                                     f"Dialogue: 0,0:00:00.00,0:00:01.50,Default,,0,0,0,,{L1}\n")
        with self.assertRaises(ValueError) as ctx:
            voxcheck.read_script(ass)
        self.assertIn("unsupported script format '.ass'", str(ctx.exception))
        for name in ("s.md", "s.text", "script"):
            self.assertEqual([l["text"] for l in voxcheck.read_script(self.write(name, f"{L1}\n"))], [L1])
        # the two arguments swapped: the video is taken for the script
        code, _, err = self.run_main(self.script, self.media, "--transcript", self.words(say(SPOKEN)))
        self.assertEqual(code, 1)
        self.assertIn("MEDIA then SCRIPT", err)

    def test_with_a_transcript_the_media_is_not_needed(self):
        tr = self.words(say(SPOKEN))
        self.assertEqual(self.run_main(self.p / "nope.mp4", self.script, "--transcript", tr)[0], 0)
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}), \
                mock.patch.object(voxcheck, "second_ear") as ear:          # the second ear reads it
            code, _, err = self.run_main(self.p / "nope.mp4", self.script, "--transcript", tr, "--second-ear", "gemini")
        self.assertEqual(code, 1)
        self.assertIn("file not found", err)
        ear.assert_not_called()
        self.assertEqual(self.run_main(self.p, self.script, "--transcript", tr)[0], 1)   # a folder is never a media

    # ------------------------------------------------------------ the run ----

    def test_a_missing_key_or_a_bad_report_path_is_found_before_transcribing(self):
        blocker = self.write("blocker.txt", "a file, not a folder")
        readonly = self.write("readonly.json", "{}")
        os.chmod(readonly, stat.S_IREAD)
        self.addCleanup(os.chmod, readonly, stat.S_IREAD | stat.S_IWRITE)
        cases = [("--second-ear", "gemini"), ("--json", blocker / "r.json"), ("--json", self.p)]
        if not os.access(readonly, os.W_OK):
            cases.append(("--json", readonly))
        for extra in cases:
            with self.subTest(extra=extra), \
                    mock.patch.object(voxcheck, "transcribe", return_value=self.first_pass(SPOKEN)) as transcribe, \
                    mock.patch.object(voxcheck, "second_ear", side_effect=RuntimeError("not asked in this test")):
                code, _, err = self.run_main(self.media, self.script, *extra)
                self.assertEqual(code, 1)
                transcribe.assert_not_called()
                if extra[0] == "--second-ear":
                    self.assertIn("set GEMINI_API_KEY", err)

    def test_the_report_never_overwrites_an_input(self):
        for name in ("t.json", "s.txt", "fake.mp4"):
            tr = self.words(say(SPOKEN))                                # the inputs, written again for each case
            self.write(self.script.name, "\n".join(l["text"] for l in SCRIPT))
            self.write(self.media.name, "not a video")
            target = self.p / name
            before = target.read_bytes()
            with self.subTest(target=name):
                code, _, err = self.run_main(self.media, self.script, "--transcript", tr, "--json", target)
                self.assertEqual(code, 1)
                self.assertIn("would overwrite an input file", err)
                self.assertEqual(target.read_bytes(), before)
        if os.name == "nt":                                             # the same file, written another way
            before = tr.read_bytes()
            self.assertEqual(self.run_main(self.media, self.script, "--transcript", tr, "--json", str(tr).upper())[0], 1)
            self.assertEqual(tr.read_bytes(), before)

    def test_the_report_gives_the_final_verdict_and_its_context(self):
        good, cut = self.words(say(SPOKEN)), self.words(say(f"{L1} {L3}"), "cut.json")
        code, _, _, rep = self.report(self.media, self.script, "--transcript", good)
        self.assertEqual((code, rep["exit_code"], rep["ok"]), (0, 0, True))
        self.assertEqual((rep["margin"], rep["language"], rep["version"]), (1.5, "en", voxcheck.__version__))
        self.assertEqual(rep["transcript"], {"engine": "provided", "model": "", "cached": False})
        self.assertEqual([l["second_pass"] for l in rep["lines"]], [False, False, False])
        code, _, _, rep = self.report(self.media, self.script, "--transcript", cut)
        self.assertEqual((code, rep["exit_code"], rep["ok"]), (3, 3, False))
        code, _, _, rep = self.report(self.media, self.script, "--transcript", good, "--mutation")
        self.assertEqual((code, rep["exit_code"], rep["ok"]), (0, 0, False))
        blocking = {"type": "cut", "severity": "blocking"}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}):
            with mock.patch.object(voxcheck, "second_ear", return_value={"model": "m", "verdict": "defect",
                                                                          "defects": [blocking], "blocking": [blocking]}):
                code, _, _, rep = self.report(self.media, self.script, "--transcript", good, "--second-ear", "gemini",
                                              "--strict")
            self.assertEqual((code, rep["exit_code"], rep["ok"]), (3, 3, True))
            with mock.patch.object(voxcheck, "second_ear", side_effect=RuntimeError("Gemini answered 503")):
                code, _, _, rep = self.report(self.media, self.script, "--transcript", good, "--second-ear", "gemini")
            self.assertEqual((code, rep["exit_code"], rep["ok"]), (1, 1, True))

    def test_a_crash_of_the_second_pass_keeps_the_first_verdict(self):
        with mock.patch.object(voxcheck, "transcribe", return_value=self.first_pass(f"{L1} {L3}")), \
                mock.patch.object(voxcheck, "listen_again", side_effect=RuntimeError("CUDA failed with error out of memory")):
            code, out, err, rep = self.report(self.media, self.script)
        self.assertEqual(code, 1)
        self.assertIn("!!  002", out)
        self.assertIn("2/3 lines found", out)
        self.assertNotIn("second pass:", out)
        self.assertIn("second pass failed: RuntimeError: CUDA failed with error out of memory", err)
        self.assertEqual(rep["second_pass"], {"error": "RuntimeError: CUDA failed with error out of memory"})
        self.assertEqual((rep["exit_code"], rep["relisten"]), (1, ["002"]))

    def test_no_second_pass_and_the_lower_case_ok(self):
        with mock.patch.object(voxcheck, "transcribe", return_value=self.first_pass(f"{L1} {L3}")), \
                mock.patch.object(voxcheck, "listen_again") as again:
            code, _, _ = self.run_main(self.media, self.script, "--no-second-pass")
        self.assertEqual(code, 3)
        again.assert_not_called()

        def heard_again(media, lines, data, result, *a, **kw):
            data["words"] = say(SPOKEN)
            return [(0.0, 8.0)]
        with mock.patch.object(voxcheck, "transcribe", return_value=self.first_pass(f"{L1} {L3}")), \
                mock.patch.object(voxcheck, "listen_again", side_effect=heard_again):
            code, out, _ = self.run_main(self.media, self.script)
        self.assertEqual(code, 0)
        self.assertEqual([l[:2] for l in out.splitlines() if l[:2] in ("OK", "ok", "!!")], ["OK", "ok", "OK"])

    def test_a_line_to_listen_to_again_never_shows_the_threshold(self):
        script = self.write("abc.txt", "alpha beta gamma\n")
        code, out, _, rep = self.report(self.media, script, "--transcript", self.words(say("alpha beta")),
                                        "--threshold", "0.67")
        self.assertEqual(code, 3)
        self.assertIn("!!  001", out)
        self.assertIn(" 66%  heard: alpha beta", out)                    # 2/3, not "67%" next to "67% or more"
        self.assertIn("0/1 lines found at 67% or more", out)
        self.assertLess(rep["lines"][0]["share"], 0.67)

    def test_strict_without_the_second_ear_says_it_does_nothing(self):
        code, _, err = self.run_main(self.media, self.script, "--transcript", self.words(say(SPOKEN)), "--strict")
        self.assertEqual(code, 0)
        self.assertIn("note: --strict only acts with --second-ear", err)

    def test_the_defects_that_count_for_strict_are_marked(self):
        counted = {"t": "00:03", "type": "script_mismatch", "severity": "to_check", "excerpt": "x"}
        other = {"t": "00:05", "type": "noise", "severity": "to_check", "excerpt": "y"}
        ear = {"model": "m", "verdict": "defect", "defects": [counted, other], "blocking": [counted]}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}), \
                mock.patch.object(voxcheck, "second_ear", return_value=ear):
            code, out, _ = self.run_main(self.media, self.script, "--transcript", self.words(say(SPOKEN)),
                                         "--second-ear", "gemini")
        self.assertEqual(code, 0)                                       # without --strict, the code does not move
        self.assertIn("  * [to_check] 00:03 script_mismatch: x", out)
        self.assertIn("    [to_check] 00:05 noise: y", out)
        self.assertIn("(* = counts for --strict)", out)

    def test_exit_codes_of_the_second_ear_and_of_extra_speech(self):
        tr = self.words(say(SPOKEN))
        cut = {"t": "00:02", "type": "cut", "severity": "to_check", "excerpt": "tap"}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}):
            with mock.patch.object(voxcheck, "second_ear", return_value={"model": "m", "verdict": "defect",
                                                                          "defects": [cut], "blocking": [cut]}):
                self.assertEqual(self.run_main(self.media, self.script, "--transcript", tr, "--second-ear", "gemini")[0], 0)
                self.assertEqual(self.run_main(self.media, self.script, "--transcript", tr, "--second-ear", "gemini",
                                               "--strict")[0], 3)
            with mock.patch.object(voxcheck, "second_ear", side_effect=RuntimeError("Gemini answered 503")):
                code, out, err = self.run_main(self.media, self.script, "--transcript", tr, "--second-ear", "gemini")
            self.assertEqual(code, 1)
            self.assertIn("3/3 lines found", out)                       # the main check keeps its report
            self.assertIn("second ear failed: RuntimeError: Gemini answered 503", err)
        extra = self.words(say(SPOKEN) + say("Please subscribe and ring the bell right now.", start=20.0), "extra.json")
        code, out, _ = self.run_main(self.media, self.script, "--transcript", extra)
        self.assertEqual(code, 0)
        self.assertIn("extra speech", out)

    def test_the_second_ear_gets_only_the_lines_said_in_its_ten_minutes(self):
        tr = self.words(say(L1, start=5.0) + say(L2, start=500.0) + say(L3, start=1100.0))
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}), \
                mock.patch.object(voxcheck, "second_ear",
                                  return_value={"model": "m", "verdict": "ok", "defects": [], "blocking": []}) as ear:
            code, out, _ = self.run_main(self.media, self.script, "--transcript", tr, "--second-ear", "gemini")
        self.assertEqual(code, 0)
        self.assertEqual(ear.call_args[0][1], f"{L1}\n{L2}")              # not the line said at 1100 s
        self.assertIn("first 10 minutes; it gets the 2 line(s) said in them", out)

    def test_voxcheck_debug_zero_means_off(self):
        for value in ("0", "", "false", "no"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"VOXCHECK_DEBUG": value}):
                self.assertEqual(self.run_main(self.p / "missing.mp4", self.script)[0], 1)
        with mock.patch.dict(os.environ, {"VOXCHECK_DEBUG": "1"}), self.assertRaises(FileNotFoundError):
            self.run_main(self.p / "missing.mp4", self.script)

    def test_a_program_calling_main_keeps_its_own_streams(self):
        spoken = "Добро пожаловать на канал. Сегодня мы чиним кран."
        russian = self.write("ru.txt", spoken.replace(". ", ".\n") + "\n")
        cases = [(self.script, self.words(say(SPOKEN))),
                 (russian, self.write("ru.json", json.dumps({"language": "ru", "words": say(spoken)})))]
        for script, tr in cases:
            with self.subTest(script=script.name):
                out, err = (io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict") for _ in range(2))
                try:
                    with redirect_stdout(out), redirect_stderr(err):
                        code = voxcheck.main([str(self.media), str(script), "--transcript", str(tr)])
                    # what cp1252 cannot write (Cyrillic) comes out as "?": the verdict is given all the same
                    self.assertEqual((code, out.encoding, out.errors, out.line_buffering), (0, "cp1252", "strict", False))
                    self.assertEqual((err.encoding, err.errors), ("cp1252", "strict"))
                    out.flush()
                    self.assertIn(b"lines found", out.buffer.getvalue())
                finally:
                    out.detach()
                    err.detach()

    def test_a_program_calling_main_never_has_its_streams_reconfigured(self):
        # Its streams are not ours: other threads may be writing to them. A reconfigured utf-8-sig stream writes
        # its mark again in the middle of the text, and a stream the program closed cannot be reconfigured at all.
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="utf-8-sig")
        out.write("host: before\n")
        err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        err.close()                                     # the program wants no messages
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = voxcheck.main([str(self.media), str(self.script), "--transcript", str(self.words(say(SPOKEN)))])
            settings = (out.encoding, out.errors, out.line_buffering)
            out.flush()
            text = raw.getvalue().decode("utf-8-sig")
        finally:
            out.detach()
        self.assertEqual(code, 0)
        self.assertEqual(settings, ("utf-8-sig", "strict", False))
        self.assertIn("lines found", text)
        self.assertNotIn("﻿", text)

    def test_the_command_line_keeps_the_order_of_both_streams_in_one_log(self):
        raw = io.BytesIO()                                              # "> log 2>&1": one file for both
        out = io.TextIOWrapper(raw, encoding="cp1252")                  # redirected stdout is written by blocks
        err = io.TextIOWrapper(raw, encoding="cp1252", write_through=True)   # stderr at once
        argv = ["voxcheck", str(self.media), str(self.script), "--transcript", str(self.words(say(SPOKEN))),
                "--second-ear", "gemini"]
        try:
            with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdout", out), \
                    mock.patch.object(sys, "stderr", err), mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}), \
                    mock.patch.object(voxcheck, "second_ear", side_effect=RuntimeError("Gemini answered 503")):
                code = voxcheck.main()
            settings = (out.encoding, out.errors, out.line_buffering)
            out.flush()
            log = raw.getvalue().decode("utf-8")
        finally:
            out.detach()
            err.detach()
        self.assertEqual(code, 1)
        self.assertLess(log.index("lines found"), log.index("second ear failed"), log)
        self.assertEqual(settings, ("utf-8", "replace", True))           # what the command line sets

    # ------------------------------------------------------------- the cache ----

    def test_no_cache_writes_nothing(self):
        cache = self.p / "cache"
        with mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(cache)}), \
                mock.patch.object(voxcheck, "load_audio", return_value=[]), \
                mock.patch.object(voxcheck, "_run_whisper", return_value=(say(SPOKEN), "en", "faster-whisper")):
            self.assertFalse(voxcheck.transcribe(self.media, use_cache=False)["cached"])
        self.assertFalse(cache.exists())

    def test_the_cache_is_reused_and_its_key_follows_date_and_size(self):
        whisper = mock.Mock(return_value=(say(SPOKEN), "en", "faster-whisper"))
        with mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(self.p / "cache")}), \
                mock.patch.object(voxcheck, "load_audio", return_value=[]), \
                mock.patch.object(voxcheck, "_run_whisper", whisper):
            self.assertFalse(voxcheck.transcribe(self.media)["cached"])
            self.assertTrue(voxcheck.transcribe(self.media)["cached"])
            self.assertEqual(whisper.call_count, 1)
            st = self.media.stat()
            os.utime(self.media, ns=(st.st_atime_ns, st.st_mtime_ns + 5 * 10 ** 9))   # same size, another date
            self.assertFalse(voxcheck.transcribe(self.media)["cached"])
            self.assertTrue(voxcheck.transcribe(self.media)["cached"])
            st = self.media.stat()
            self.media.write_text("rendered again, a longer file", encoding="utf-8")
            os.utime(self.media, ns=(st.st_atime_ns, st.st_mtime_ns))                 # same date, another size
            self.assertFalse(voxcheck.transcribe(self.media)["cached"])
            self.assertFalse(voxcheck.transcribe(self.media, use_cache=False)["cached"])
            self.assertEqual(whisper.call_count, 4)

    def test_the_same_command_twice_gives_the_same_verdict(self):
        # Over music, Whisper only hears speech near the start of what it is given. When the cache kept the
        # transcript repaired by the second pass, the next run listened elsewhere and turned 3 into 0.
        l4 = "Thanks for watching and see you soon."
        script = self.write("s4.txt", "\n".join([L1, L2, L3, l4]))
        spoken = say(L1, 1.0) + say(L2, 10.0) + say(L3, 20.0) + say(l4, 30.0)
        music = {w["start"] for w in say(L2, 10.0) + say(L3, 20.0)}

        def whisper(audio, model, lang, engine, device, offset=0.0):
            end = offset + len(audio) / voxcheck.RATE
            whole = offset == 0.0 and end >= 40.0 - 0.01
            return [w for w in spoken if offset <= w["start"] and w["end"] <= end and (
                w["start"] not in music or (not whole and w["start"] - offset <= 14.0))], "en", "faster-whisper"
        cache, runs = self.p / "cache", []
        with mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(cache)}), \
                mock.patch.object(voxcheck, "load_audio", return_value=FakeAudio(40.0)), \
                mock.patch.object(voxcheck, "_run_whisper", side_effect=whisper):
            for _ in range(2):
                code, _, _, rep = self.report(self.media, script, "--lang", "en")
                runs.append((code, [(l["ok"], l["share"], l["second_pass"]) for l in rep["lines"]]))
        self.assertEqual(runs[0], runs[1])
        self.assertEqual(runs[0][0], 3)
        cached = [json.loads(f.read_text(encoding="utf-8")) for f in cache.rglob("*.json")]
        self.assertEqual([c["words"] for c in cached], [[w for w in spoken if w["start"] not in music]])

    def test_a_transcript_cached_by_an_older_version_is_not_trusted(self):
        # an older voxcheck wrote the repaired transcript under the same key, in the same shape
        whisper = mock.Mock(return_value=(say(f"{L1} {L3}"), "en", "faster-whisper"))
        with mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(self.p / "cache")}), \
                mock.patch.object(voxcheck, "load_audio", return_value=[]), \
                mock.patch.object(voxcheck, "_run_whisper", whisper):
            old = voxcheck._cache_file(self.media.resolve(), "small", None, "auto")
            old.write_text(json.dumps({"words": say(SPOKEN), "language": "en", "engine": "faster-whisper",
                                       "model": "small"}), encoding="utf-8")
            data = voxcheck.transcribe(self.media)
            self.assertEqual((data["cached"], data["words"], whisper.call_count), (False, say(f"{L1} {L3}"), 1))
            self.assertTrue(voxcheck.transcribe(self.media)["cached"])       # what it writes now, it reads back
            self.assertEqual(whisper.call_count, 1)

    def test_a_file_replaced_during_the_check_is_not_cached_as_the_new_one(self):
        spoken = say(L1, 1.0) + say(L2, 6.0) + say(L3, 12.0)

        def line_2_heard_on_its_slice_only(audio, model, lang, engine, device, offset=0.0):
            if offset == 0.0 and len(audio) == 20 * voxcheck.RATE:
                return [w for w in spoken if not 6.0 <= w["start"] < 12.0], "en", "faster-whisper"
            self.media.write_text("the video, rendered again meanwhile", encoding="utf-8")
            end = offset + len(audio) / voxcheck.RATE
            return [w for w in spoken if offset <= w["start"] and w["end"] <= end], "en", "faster-whisper"
        with mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(self.p / "cache")}), \
                mock.patch.object(voxcheck, "load_audio", return_value=FakeAudio(20.0)), \
                mock.patch.object(voxcheck, "_run_whisper", side_effect=line_2_heard_on_its_slice_only) as whisper:
            self.assertEqual(self.run_main(self.media, self.script, "--lang", "en")[0], 0)
            calls = whisper.call_count
            again = voxcheck.transcribe(self.media, lang="en")             # the new file
        self.assertFalse(again["cached"])                                  # transcribed, not judged on the old words
        self.assertEqual(whisper.call_count, calls + 1)

        def replaced_while_heard(audio, *a, **kw):
            self.media.write_text("rendered once more, and a little longer", encoding="utf-8")
            return say(SPOKEN), "en", "faster-whisper"
        cache = self.p / "cache2"
        with mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(cache)}), \
                mock.patch.object(voxcheck, "load_audio", return_value=[]), \
                mock.patch.object(voxcheck, "_run_whisper", side_effect=replaced_while_heard):
            voxcheck.transcribe(self.media)
        self.assertEqual(list(cache.rglob("*.json")), [])                  # which version was heard? none is kept

    def test_a_cache_folder_that_cannot_be_made_is_skipped(self):
        blocker = self.write("blocker.txt", "a file where the cache folder should go")
        whisper = mock.Mock(return_value=(say(SPOKEN), "en", "faster-whisper"))
        with mock.patch.dict(os.environ, {"VOXCHECK_CACHE": str(blocker / "cache")}), \
                mock.patch.object(voxcheck, "load_audio", return_value=[]), \
                mock.patch.object(voxcheck, "_run_whisper", whisper):
            data = voxcheck.transcribe(self.media)                         # no cache, but no crash either
            self.assertEqual((data["cached"], data["words"]), (False, say(SPOKEN)))
            voxcheck.transcribe(self.media)
        self.assertEqual(whisper.call_count, 2)                            # nothing could be kept
        self.assertTrue(blocker.is_file())

    def test_missing_numpy_is_named(self):
        with mock.patch.dict(sys.modules, {"numpy": None}), self.assertRaises(RuntimeError) as ctx:
            voxcheck.load_audio(self.media)
        self.assertIn("numpy is missing", str(ctx.exception))

    # ---------------------------------------------------------------- help ----

    def help_text(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            voxcheck.main(["-h"])
        self.assertEqual(ctx.exception.code, 0)
        return " ".join(out.getvalue().split())

    def test_the_help_gives_every_exit_code(self):
        text = self.help_text()
        self.assertIn("exit codes: 0 = every line found, 3 = at least one line to listen to again, 1 = error, "
                      "2 = invalid command line", text)
        self.assertIn("2 = invalid command line", " ".join(voxcheck.__doc__.split()))
        # what argparse refuses gives 2, as written; what voxcheck refuses itself gives 1
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            voxcheck.main([str(self.media), str(self.script), "--threshold", "0,7"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("invalid float value", err.getvalue())
        self.assertEqual(self.run_main(self.media, self.script, "--transcript", self.words(say(SPOKEN)),
                                       "--threshold", "70")[0], 1)

    def test_the_second_ear_says_what_leaves_the_machine_and_which_keys_it_reads(self):
        text = self.help_text()
        self.assertIn("sends the audio (10 minutes at most) and the first 12,000 characters of the script", text)
        self.assertIn("needs GEMINI_API_KEY (or GOOGLE_API_KEY); VOXCHECK_GEMINI_MODEL names the model tried first", text)
        with mock.patch.dict(os.environ), mock.patch.object(subprocess, "run") as ffmpeg:
            for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):              # no key at all, even if run alone
                os.environ.pop(name, None)
            with self.assertRaises(RuntimeError) as ctx:
                voxcheck.second_ear(self.media)
        self.assertIn("set GEMINI_API_KEY (or GOOGLE_API_KEY)", str(ctx.exception))
        ffmpeg.assert_not_called()


class SecondEar(unittest.TestCase):
    """second_ear with ffmpeg and the network simulated."""

    def test_a_key_with_a_line_end_is_cleaned_and_never_shown(self):
        sent = []

        def urlopen(request, timeout=None):
            # what urllib does first: http.client checks each header, and its error quotes the value
            conn = http.client.HTTPConnection("localhost")
            conn.putrequest("POST", "/")
            for name, value in request.header_items():
                conn.putheader(name, value)
            sent.append(request.get_header("X-goog-api-key"))
            raise OSError("no network in the tests")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            media, script, tr, report = p / "fake.mp4", p / "s.txt", p / "t.json", p / "r.json"
            media.write_bytes(b"x")
            script.write_text("\n".join(l["text"] for l in SCRIPT), encoding="utf-8")
            tr.write_text(json.dumps({"language": "en", "words": say(SPOKEN)}), encoding="utf-8")
            for raw in (FAKE_KEY + "\r\n", FAKE_KEY + "\n", "\r\n" + FAKE_KEY + "\r"):
                out, err = io.StringIO(), io.StringIO()
                with self.subTest(raw=repr(raw)), mock.patch.dict(os.environ, {"GEMINI_API_KEY": raw}), \
                        mock.patch.object(subprocess, "run", side_effect=fake_ffmpeg), \
                        mock.patch("urllib.request.urlopen", side_effect=urlopen), \
                        redirect_stdout(out), redirect_stderr(err):
                    code = voxcheck.main([str(media), str(script), "--transcript", str(tr), "--second-ear", "gemini",
                                          "--json", str(report)])
                    self.assertEqual(code, 1)
                    self.assertNotIn(FAKE_KEY, out.getvalue() + err.getvalue())
                    self.assertNotIn(FAKE_KEY, report.read_text(encoding="utf-8"))
        self.assertEqual(sent, [FAKE_KEY] * 3)                              # cleaned, then sent

    def test_a_blank_gemini_key_does_not_hide_the_google_one(self):
        sent = []

        def urlopen(request, timeout=None):
            sent.append(request.get_header("X-goog-api-key"))
            return GeminiAnswer({"verdict": "ok", "defects": []})
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "\r\n", "GOOGLE_API_KEY": FAKE_KEY}), \
                mock.patch.object(subprocess, "run", side_effect=fake_ffmpeg), \
                mock.patch("urllib.request.urlopen", side_effect=urlopen):
            voxcheck.second_ear("a.mp4")
        self.assertEqual(sent, [FAKE_KEY])

    def test_a_key_with_a_space_inside_is_refused_without_being_quoted(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "FAKE key-0000"}), \
                mock.patch.object(subprocess, "run", side_effect=fake_ffmpeg), \
                mock.patch("urllib.request.urlopen", return_value=GeminiAnswer({"verdict": "ok", "defects": []})) \
                as urlopen, self.assertRaises(RuntimeError) as ctx:
            voxcheck.second_ear("a.mp4")
        self.assertIn("contains a space or a control character", str(ctx.exception))
        self.assertNotIn("FAKE", str(ctx.exception))
        urlopen.assert_not_called()

    def test_the_key_is_hidden_in_any_error_even_escaped(self):
        raw = FAKE_KEY + "\r\n"

        def urlopen(request, timeout=None):
            raise ValueError("Invalid header value %r" % (raw.encode(),))  # the words of http.client
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": raw}), \
                mock.patch.object(subprocess, "run", side_effect=fake_ffmpeg), \
                mock.patch("urllib.request.urlopen", side_effect=urlopen), self.assertRaises(Exception) as ctx:
            voxcheck.second_ear("a.mp4")
        self.assertNotIn(FAKE_KEY, str(ctx.exception))
        self.assertIn("Invalid header value b'***", str(ctx.exception))

    def test_gemini_http_errors_keep_their_own_words(self):
        quoted = json.dumps({"error": {"message": f"Permission denied for key {FAKE_KEY}"}}).encode()
        for status, body, words in [
                (400, b'{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.", '
                      b'"status": "INVALID_ARGUMENT"}}', "API key not valid"),
                (429, b"Resource has been exhausted (e.g. check quota).", "Resource has been exhausted"),
                (403, quoted, "Permission denied for key ***")]:
            def urlopen(request, timeout=None, status=status, body=body):
                raise urllib.error.HTTPError(request.full_url, status, "error", {}, io.BytesIO(body))
            with self.subTest(status=status), mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}), \
                    mock.patch.object(subprocess, "run", side_effect=fake_ffmpeg), \
                    mock.patch("urllib.request.urlopen", side_effect=urlopen), self.assertRaises(RuntimeError) as ctx:
                voxcheck.second_ear("a.mp4")
            self.assertIn(f"Gemini answered {status}", str(ctx.exception))
            self.assertIn(words, str(ctx.exception))
            self.assertNotIn(FAKE_KEY, str(ctx.exception))

    def test_severity_and_type_written_in_capitals_still_count(self):
        defects = [{"type": "noise", "severity": "Blocking"}, {"type": "Cut", "severity": "to_check"},
                   {"type": "cut", "severity": "MINOR"}, {"type": "Music", "severity": "to_check"}]
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}), \
                mock.patch.object(subprocess, "run", side_effect=fake_ffmpeg), \
                mock.patch("urllib.request.urlopen", return_value=GeminiAnswer({"verdict": "defect", "defects": defects})):
            report = voxcheck.second_ear("a.mp4")
        self.assertEqual(report["blocking"], defects[:2])

    def test_ten_minutes_at_most_the_next_model_after_404_and_what_counts(self):
        commands, asked = [], []
        defects = [{"type": "cut", "severity": "to_check"}, {"type": "music", "severity": "to_check"},
                   {"type": "cut", "severity": "minor"}]

        def ffmpeg(cmd, **kwargs):
            commands.append(cmd)
            fake_ffmpeg(cmd)

        def urlopen(request, timeout=None):
            asked.append(request.full_url)
            if len(asked) == 1:
                raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b"{}"))
            return GeminiAnswer({"verdict": "defect", "defects": defects})
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}), \
                mock.patch.object(subprocess, "run", side_effect=ffmpeg), \
                mock.patch("urllib.request.urlopen", side_effect=urlopen):
            report = voxcheck.second_ear("a.mp4")
            voxcheck.second_ear("a.mp4", end=5000)
        self.assertEqual([c[c.index("-t") + 1] for c in commands], ["600", "600"])
        self.assertEqual(report["model"], "gemini-2.5-flash")
        self.assertIn("gemini-flash-latest", asked[0])
        self.assertEqual(report["blocking"], defects[:1])

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_ffmpeg_is_never_taken_from_the_current_folder(self):
        name, seen = "NoDefaultCurrentDirectoryInExePath", []

        def ffmpeg(cmd, **kwargs):
            seen.append(os.environ.get(name))
            fake_ffmpeg(cmd)
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": FAKE_KEY}), \
                mock.patch.object(subprocess, "run", side_effect=ffmpeg), \
                mock.patch("urllib.request.urlopen", return_value=GeminiAnswer({"verdict": "ok", "defects": []})):
            os.environ.pop(name, None)
            voxcheck.second_ear("a.mp4")
            self.assertNotIn(name, os.environ)                              # put back as it was
        self.assertEqual(seen, ["1"])
        try:
            import numpy  # noqa: F401
        except ImportError:
            return

        def ffmpeg_wav(cmd, **kwargs):
            import wave
            seen.append(os.environ.get(name))
            with wave.open(cmd[-1], "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(voxcheck.RATE)
                out.writeframes(b"\x00\x00" * 160)
        with mock.patch.dict(os.environ), mock.patch.object(subprocess, "run", side_effect=ffmpeg_wav):
            os.environ.pop(name, None)
            self.assertEqual(len(voxcheck.load_audio("a.mp4")), 160)
        self.assertEqual(seen, ["1", "1"])


class Engines(unittest.TestCase):
    def test_a_model_missing_offline_is_not_called_a_gpu_failure(self):
        devices = []

        class OfflineModel:
            def __init__(self, model, device="auto", local_files_only=False):
                devices.append(device)
                raise FileNotFoundError("Cannot find an appropriate cached snapshot folder for the specified revision "
                                        "on the local disk and outgoing traffic has been disabled.")
        old_models = dict(voxcheck._MODELS)
        try:
            for device in ("auto", "cuda"):
                voxcheck._MODELS.clear()
                devices.clear()
                err = io.StringIO()
                with self.subTest(device=device), \
                        mock.patch.dict(sys.modules, {"faster_whisper": mock.MagicMock(WhisperModel=OfflineModel)}), \
                        mock.patch.object(voxcheck, "_find_gpu_libraries"), redirect_stderr(err), \
                        self.assertRaises(FileNotFoundError):
                    voxcheck._run_whisper([], "small", "fr", "auto", device)
                self.assertEqual(set(devices), {device})                    # not tried again on the CPU
                self.assertNotIn("GPU", err.getvalue())
        finally:
            voxcheck._MODELS.clear()
            voxcheck._MODELS.update(old_models)

    def test_a_model_on_disk_is_loaded_without_the_network(self):
        # a model server that stops answering hung a check for 12 minutes: a model on disk needs no network at all
        class Info:
            language = "en"

        def model_class(on_disk):
            calls = []

            class Model:
                def __init__(self, model, device="auto", local_files_only=False):
                    calls.append(local_files_only)
                    if local_files_only and not on_disk:
                        raise FileNotFoundError("not in the local cache")

                def transcribe(self, audio, language=None, word_timestamps=True):
                    return [], Info()
            return Model, calls

        old_models = dict(voxcheck._MODELS)
        try:
            for on_disk, expected in ((True, [True]), (False, [True, False])):
                voxcheck._MODELS.clear()
                Model, calls = model_class(on_disk)
                with self.subTest(on_disk=on_disk), \
                        mock.patch.dict(sys.modules, {"faster_whisper": mock.MagicMock(WhisperModel=Model)}):
                    voxcheck._run_whisper([], "small", "en", "faster-whisper", "cpu")
                    self.assertEqual(calls, expected)       # on disk: no download attempt; else: downloaded once
        finally:
            voxcheck._MODELS.clear()
            voxcheck._MODELS.update(old_models)


class Verdict(unittest.TestCase):
    def test_share_and_verdict_never_contradict_each_other(self):
        r = voxcheck.check([{"id": "1", "text": "alpha beta gamma"}], say("alpha beta"), threshold=0.667)
        self.assertEqual((r["lines"][0]["share"], r["lines"][0]["ok"]), (0.666, False))    # 2/3, rounded down
        # each of the six words gets 0.7: the share IS the threshold, though its float sum is 0.69999...
        r = voxcheck.check([{"id": "1", "text": "napkin window marble gentle parrot anchor"}],
                           say("wifdow marole xentle parrot"), "en")
        self.assertEqual((r["lines"][0]["share"], r["lines"][0]["ok"]), (0.7, True))


if __name__ == "__main__":
    unittest.main()
