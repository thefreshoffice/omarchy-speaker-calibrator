#!/usr/bin/python3
"""State files are read as strictly as they are written.

Another program of the same user can put anything where the helper keeps its
notes.  What is read back has to be a note this helper could have written, or
it counts as none; it must not end a command, and never the tracker, which
systemd would start again without end.
"""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox  # noqa: E402,F401  (keeps every test off this machine's calibrator)

sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location("speaker_calibrate_state", ROOT / "speaker-calibrate.py")
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)

# Deep enough for Python to give up on, and well within what a state file may hold.
TOO_DEEP = "[" * 200_000


class StateTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.data.chmod(0o700)
        for name, value in (("DATA", self.data), ("STATUS_CACHE", self.data / "status-cache.json"),
                            ("VERIFICATION", self.data / "verification.json"),
                            ("COMPARE_STATE", self.data / "compare-state.json")):
            patcher = mock.patch.object(helper, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, text):
        path = self.data / name
        path.write_text(text)
        path.chmod(0o600)
        return path


class DeepNestingTests(StateTestCase):
    def test_python_gives_up_on_such_a_document_in_its_own_way(self):
        with self.assertRaises(RecursionError):
            json.loads(TOO_DEEP)
        with self.assertRaises(ValueError):
            helper.parse_json(TOO_DEEP)
        self.assertEqual(helper.parse_json('{"a": [1, 2]}'), {"a": [1, 2]})
        with self.assertRaises(ValueError):
            helper.parse_json("{")

    def test_no_state_file_ends_a_command_with_it(self):
        self.write("positions.json", TOO_DEEP)
        self.assertIsNone(helper.load_position_state())
        self.write("status-cache.json", TOO_DEEP)
        self.assertFalse(helper.cached_status())
        self.write("verification.json", TOO_DEEP)
        self.assertIsNone(helper.load_verification())
        self.write("compare-state.json", TOO_DEEP)
        self.assertEqual(helper.compare_state()["bypass"], False)
        self.write("pending-comparison.json", TOO_DEEP)
        report = {"verdict": "pass"}
        self.assertEqual(helper.finish_check({"fit": {}}, report), report)


class PositionSessionTests(StateTestCase):
    GOOD = {"token": "ab" * 16, "settings": ["sink", "mic", 0, "balanced", None, "protected", "normal", "off"],
            "measurements": [{"microphone_calibration": None, "quality": {"accepted": True}}]}

    def stored(self, **changes):
        self.write("positions.json", json.dumps(dict(self.GOOD, **changes)))
        return helper.load_position_state()

    def test_a_session_as_it_is_written_is_read(self):
        self.assertEqual(self.stored(), self.GOOD)
        two = self.GOOD["measurements"] * 2
        self.assertEqual(self.stored(measurements=two)["measurements"], two)

    def test_anything_else_is_no_session(self):
        measured = self.GOOD["measurements"][0]
        for name, changes in (
                ("no settings", {"settings": None}), ("settings of another shape", {"settings": "sink"}),
                ("no token", {"token": None}), ("a token that is not text", {"token": 7}),
                ("nothing measured yet", {"measurements": []}),
                ("more than a session holds", {"measurements": [measured] * 3}),
                ("a measurement that is not one", {"measurements": ["center"]}),
                ("a measurement without its microphone", {"measurements": [{"quality": {}}]}),
                ("a measurement without its verdict", {"measurements": [{"microphone_calibration": None}]})):
            with self.subTest(name):
                self.assertIsNone(self.stored(**changes))
        self.write("positions.json", "[]")
        self.assertIsNone(helper.load_position_state())

    def test_the_next_position_then_says_the_session_has_ended(self):
        self.stored(settings=None)
        with self.assertRaisesRegex(SystemExit, "session has ended"):
            helper.position_session(self.GOOD["token"])


class BassFiguresTests(unittest.TestCase):
    FIT = {"bass_shelf": {"gain_db": 4.0}, "bass_protection": {"taper_start_db": -3.0, "taper_floor": 0.5}}

    def controls(self, volume_db=-1.5, **changes):
        fit = json.loads(json.dumps(self.FIT))
        for key, value in changes.items():
            section, name = key.split("__")
            if name == "itself":
                fit[section] = value
            else:
                fit[section][name] = value
        return helper.dynamic_bass_controls(fit, volume_db)

    def test_a_fit_as_it_is_written_eases_the_shelf_back(self):
        self.assertEqual(self.controls(volume_db=-3.0), {"bs_l:Gain": 4.0, "bs_r:Gain": 4.0})
        self.assertEqual(self.controls(volume_db=0.0), {"bs_l:Gain": 2.0, "bs_r:Gain": 2.0})
        self.assertEqual(self.controls(volume_db=-1.5), {"bs_l:Gain": 3.0, "bs_r:Gain": 3.0})

    def test_figures_that_are_not_numbers_in_their_range_never_stop_the_tracker(self):
        for name, changes in (
                ("a zero to divide by", {"bass_protection__taper_start_db": 0}),
                ("a start above full volume", {"bass_protection__taper_start_db": 3.0}),
                ("a start out of range", {"bass_protection__taper_start_db": -40.0}),
                ("a start that is text", {"bass_protection__taper_start_db": "soon"}),
                ("a start that is not a number", {"bass_protection__taper_start_db": float("nan")}),
                ("a floor above one", {"bass_protection__taper_floor": 4.0}),
                ("a floor that is a list", {"bass_protection__taper_floor": [0.5]}),
                ("protection of another shape", {"bass_protection__itself": True}),
                ("a shelf of another shape", {"bass_shelf__itself": [4.0]}),
                ("a lift that is text", {"bass_shelf__gain_db": "much"}),
                ("a lift without end", {"bass_shelf__gain_db": float("inf")}),
                ("no lift", {"bass_shelf__gain_db": 0.0})):
            with self.subTest(name):
                self.assertEqual(self.controls(**changes), {})

    def test_an_older_fit_keeps_its_static_sound(self):
        self.assertEqual(helper.dynamic_bass_controls({"bass_shelf": {"gain_db": 4.0}}, -3.0), {})
        self.assertEqual(helper.dynamic_bass_controls({}, -3.0), {})


if __name__ == "__main__":
    unittest.main()
