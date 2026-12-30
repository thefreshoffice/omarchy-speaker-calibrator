#!/usr/bin/python3
"""The calibrated output's own volume, which is meant to stay at 100%.

While headphones are in, some laptops have no speaker output at all.  The
volume keys then find nothing behind the filter and turn the filter itself
down, and it is still down when the speakers come back: the calibration plays,
and nobody hears it.
"""

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox  # noqa: E402,F401  (keeps every test off this machine's calibrator)


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = load("speaker_calibrate_volume", "speaker-calibrate.py")
tracker_module = load("loudness_tracker_volume", "loudness-tracker.py")

FILTER = helper.VIRTUAL_SINK
SPEAKER = "alsa_output.pci-test.HiFi__Speaker__sink"
HEADPHONES = "alsa_output.pci-test.HiFi__Headphones__sink"
FULL = 65536
# One percent, for what rounding does to a volume.
ROUNDING = FULL // 100


def percent(value):
    return round(FULL * value / 100)


class FakeSound:
    """A sound server that remembers its volumes, and how loud the speakers got."""

    def __init__(self, *, default=FILTER, **volumes):
        names = {"filter": FILTER, "speaker": SPEAKER, "headphones": HEADPHONES}
        self.default = default
        self.volumes, self.muted = {}, set()
        for key, value in volumes.items():
            self.plug(names[key], *(value if isinstance(value, tuple) else (value,) * 2))
        self.heard = []
        self.services = []      # what systemd was asked, verb and unit

    def plug(self, name, *percents):
        self.volumes[name] = [percent(value) for value in percents]

    def unplug(self, name):
        del self.volumes[name]

    def loudness(self):
        """Both volumes together, per channel, as one raw volume."""
        return [round(a * b / FULL) for a, b in zip(self.volumes[FILTER], self.volumes[SPEAKER])]

    def pactl_json(self, kind):
        if kind != "sinks":
            return []
        return [{"index": index, "name": name, "description": name, "mute": name in self.muted,
                 "base_volume": {"value": FULL}, "properties": {"object.id": str(index)},
                 "volume": {side: {"value": value, "value_percent": f"{value * 100 // FULL}%"}
                            for side, value in zip(("front-left", "front-right"), values)}}
                for index, (name, values) in enumerate(self.volumes.items(), 1)]

    def run(self, args, **options):
        def answer(code=0, out=""):
            return subprocess.CompletedProcess(args, code, out, "")

        if args[0] == "systemctl":
            words = [word for word in args[2:] if not word.startswith("-")]
            self.services.append((words[0], words[-1]))
        if args[0] != "pactl":
            return answer(out="active\n" if "is-active" in args else "")
        command, rest = args[1], args[2:]
        if command == "get-default-sink":
            return answer(out=self.default + "\n")
        if command == "move-sink-input":
            return answer()
        name = rest[0]
        if name not in self.volumes:
            return answer(1)
        if command == "set-default-sink":
            self.default = name
        elif command == "get-sink-volume":
            return answer(out="Volume: " + ", ".join(
                f"front: {value} / {value * 100 // FULL}% / "
                + (f"{60 * helper.math.log10(value / FULL):.2f} dB" if value else "-inf dB")
                for value in self.volumes[name]))
        elif command == "set-sink-mute":
            (self.muted.add if rest[1] in ("1", "yes", "true") else self.muted.discard)(name)
        elif command == "set-sink-volume":
            values = [percent(float(value[:-1])) if value.endswith("%") else int(value) for value in rest[1:]]
            self.volumes[name] = values * 2 if len(values) == 1 else values
            if SPEAKER in self.volumes:
                self.heard.append(max(self.loudness()))
        else:
            raise AssertionError(f"the fake sound server does not know {args!r}")
        return answer()


class VolumeTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        path = self.root / "active-profile.json"
        path.write_text(json.dumps({
            "schema_version": 5, "speaker": {"name": SPEAKER, "description": "Speaker"},
            "loudness_compensation": "on", "fit": {"input_gain_linear": 1.0, "filters": []}}))
        self.patch("PROFILE", path)
        self.patch("STATUS_CACHE", self.root / "status-cache.json")

    def patch(self, name, value):
        patcher = mock.patch.object(helper, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sound(self, **volumes):
        sound = FakeSound(**volumes)
        self.patch("run", sound.run)
        self.patch("pactl_json", sound.pactl_json)
        return sound

    def assert_volume(self, sound, name, *percents):
        for found, wanted in zip(sound.volumes[name], percents, strict=True):
            self.assertAlmostEqual(found, percent(wanted), delta=ROUNDING, msg=f"{name}: {sound.volumes[name]}")

    def assert_never_louder_than(self, sound, before):
        self.assertLessEqual(max(sound.heard, default=0), max(before) + ROUNDING,
                             "the speakers jumped up while the volumes were put right")


class PanelTestCase(VolumeTestCase):
    """What the panel asks of the helper, with everything but the volumes faked."""

    def setUp(self):
        super().setUp()
        for name in ("vendor_trial_active", "vendor_export_status", "load_verification", "harmonic_bass_status",
                     "library_entries", "library_status", "loudness_running", "archived_microphones", "hardware_id",
                     "shared_profiles", "status_registry", "asahi_array_hidden", "measurement_support"):
            self.patch(name, lambda *args, **options: None)
        self.patch("graph_kind", lambda: "calibrator")
        self.patch("compare_payload", lambda profile: {"bypass": False})
        self.patch("unusable_microphones", lambda: [])


class StatusWarningTests(PanelTestCase):
    """A calibration nobody can hear must not be reported as simply on.

    ``outputWarning`` is a sentence for the panel, or None when all is well.
    """

    def warning(self, sound):
        payload = helper.status_payload()
        self.assertEqual(payload["enabled"], sound.default == FILTER)
        self.fixable = payload.get("outputFixable")
        return payload.get("outputWarning")

    def test_a_calibrated_output_turned_down_is_reported(self):
        for volume in (10, (100, 50)):
            with self.subTest(volume):
                self.assertTrue(self.warning(self.sound(filter=volume, speaker=100)))
                self.assertTrue(self.fixable)

    def test_a_muted_calibrated_output_is_reported(self):
        sound = self.sound(filter=100, speaker=50)
        sound.muted.add(FILTER)
        self.assertTrue(self.warning(sound))

    def test_speakers_at_zero_behind_the_calibration_are_reported(self):
        self.assertTrue(self.warning(self.sound(filter=100, speaker=0)))
        self.assertFalse(self.fixable, "the speakers' own volume is the user's to raise")

    def test_muted_speakers_behind_the_calibration_are_reported(self):
        sound = self.sound(filter=100, speaker=50)
        sound.muted.add(SPEAKER)
        self.assertTrue(self.warning(sound))

    def test_only_a_calibration_that_should_be_heard_is_reported(self):
        for wanted, volumes in (
            (True, dict(filter=10, speaker=100)),
            # An ordinary quiet evening: the speakers are down, the filter is not.
            (False, dict(filter=100, speaker=20)),
            # Playing on headphones; the filter is not in the path at all.
            (False, dict(filter=10, headphones=20, default=HEADPHONES)),
        ):
            with self.subTest(**volumes):
                self.assertEqual(bool(self.warning(self.sound(**volumes))), wanted)


class PlayThroughCalibrationTests(PanelTestCase):
    """The button "Play through the calibrated speakers"."""

    def test_it_moves_the_attenuation_to_the_speakers(self):
        for name, before, speakers in (
            ("only the filter is down", dict(filter=10, speaker=100), (10, 10)),
            ("both are down", dict(filter=20, speaker=50), (10, 10)),
            ("the balance is kept", dict(filter=50, speaker=(100, 50)), (50, 25)),
        ):
            with self.subTest(name):
                sound = self.sound(headphones=20, default=HEADPHONES, **before)
                loudness = sound.loudness()
                helper.use_calibrated_output()
                self.assertEqual(sound.default, FILTER)
                self.assert_volume(sound, FILTER, 100, 100)
                self.assert_volume(sound, SPEAKER, *speakers)
                self.assert_never_louder_than(sound, loudness)

    def test_it_unmutes_the_calibrated_output(self):
        sound = self.sound(filter=100, speaker=50, headphones=20, default=HEADPHONES)
        sound.muted.add(FILTER)
        helper.use_calibrated_output()
        self.assertNotIn(FILTER, sound.muted)
        self.assert_volume(sound, SPEAKER, 50, 50)

    def test_without_the_speakers_it_says_so_and_leaves_the_headphones_playing(self):
        sound = self.sound(filter=100, headphones=20, default=HEADPHONES)
        with self.assertRaisesRegex(SystemExit, "(?i)speaker"):
            helper.use_calibrated_output()
        self.assertEqual(sound.default, HEADPHONES)


class SettleTests(VolumeTestCase):
    def test_a_filter_that_cannot_be_raised_leaves_the_speakers_as_they_were(self):
        sound = self.sound(filter=10, speaker=100)
        set_volume = helper.set_sink_volume
        self.patch("set_sink_volume", lambda name, values: name != FILTER and set_volume(name, values))
        for _ in range(2):          # a second try must not take it off twice
            self.assertFalse(helper.settle_filter_volume())
            self.assert_volume(sound, SPEAKER, 100, 100)

    def test_a_boost_on_the_filter_is_not_passed_on(self):
        sound = self.sound(filter=150, speaker=80)
        self.assertTrue(helper.settle_filter_volume())
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 80, 80)


class RestartTests(VolumeTestCase):
    """The sound server remembers the filter's volume across a reinstall."""

    def test_starting_the_calibration_moves_the_attenuation_to_the_speakers(self):
        for running, default in ((False, SPEAKER), (True, FILTER)):
            with self.subTest(running=running):
                sound = self.sound(filter=10, speaker=100, default=default)
                self.patch("calibration_sink_present", lambda running=running: running)
                loudness = sound.loudness()
                helper.restart_tuning()
                self.assertEqual(sound.default, FILTER)
                self.assert_volume(sound, FILTER, 100, 100)
                self.assert_volume(sound, SPEAKER, 10, 10)
                self.assert_never_louder_than(sound, loudness)


class FollowerTestCase(VolumeTestCase):
    """The volume follower, with the running filter faked."""

    def setUp(self):
        super().setUp()
        self.patch("compare_state", lambda: {"bypass": False})
        self.patch("state_lock", contextlib.nullcontext)
        self.patch("tuning_node_id", lambda: 7)
        self.patch("live_controls", lambda node: {"loudcomp:volume": 0.0})
        self.written = []
        self.patch("write_controls", lambda node, controls: self.written.append(controls) or True)
        self.patch("ControlSession", None)
        sleep = mock.patch.object(tracker_module.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        self.tracker = tracker_module.Tracker(helper)

    def loudness_off(self):
        profile = json.loads(helper.PROFILE.read_text())
        profile["loudness_compensation"] = "off"
        helper.PROFILE.write_text(json.dumps(profile))
        self.assertFalse(helper.needs_volume_tracker(profile))
        return profile

    def assert_recovered(self, sound, loudness):
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 10, 10)
        self.assert_never_louder_than(sound, loudness)


class SpeakersComeBackTests(FollowerTestCase):
    """The volume follower is what is running when the headphones come out."""

    def test_what_was_turned_on_the_filter_ends_up_on_the_speakers(self):
        sound = self.sound(filter=100, speaker=100)
        self.assertTrue(self.tracker.follow_volume())

        sound.unplug(SPEAKER)                    # headphones in
        sound.plug(HEADPHONES, 20, 20)
        sound.volumes[FILTER] = [percent(10)] * 2     # the volume keys
        self.assertTrue(self.tracker.follow_volume())
        # Raised now, the 10% would be forgotten and the speakers come back at full.
        self.assert_volume(sound, FILTER, 10, 10)

        sound.unplug(HEADPHONES)                 # and out again
        sound.plug(SPEAKER, 100, 100)
        loudness = sound.loudness()
        self.assertTrue(self.tracker.follow_volume())
        self.assert_recovered(sound, loudness)

    def test_a_filter_already_down_at_login_is_put_right(self):
        # After a reboot nothing here ever saw the speakers go away.
        sound = self.sound(filter=10, speaker=100)
        loudness = sound.loudness()
        self.assertTrue(self.tracker.follow_volume())
        self.assert_recovered(sound, loudness)

    def test_it_is_put_right_while_the_calibration_is_switched_off(self):
        # The plain sound goes through the same filter, so it is as silent.
        self.patch("compare_state", lambda: {"bypass": True})
        sound = self.sound(filter=10, speaker=100)
        loudness = sound.loudness()
        self.assertTrue(self.tracker.follow_volume())
        self.assert_recovered(sound, loudness)
        self.assertEqual(self.written, [], "the plain sound's controls are not the follower's to write")

    def test_it_is_put_right_with_nothing_else_to_follow(self):
        self.loudness_off()
        sound = self.sound(filter=10, speaker=100)
        loudness = sound.loudness()
        watched = []

        def watch():
            watched.append(True)
            self.tracker.stop()
            return True

        self.tracker.watch = watch
        self.tracker.run()
        self.assert_recovered(sound, loudness)
        self.assertEqual(watched, [True], "the follower left before the headphones could come out")
        self.assertFalse(any(controls.get("loudcomp:enabled") for controls in self.written))

    def test_speakers_back_before_the_subscription_is_up_are_noticed(self):
        sound = self.sound(filter=10)
        self.assertTrue(self.tracker.follow_volume())
        read_end, write_end = os.pipe()
        # Something else happens, but nothing is ever said about the speakers.
        os.write(write_end, b"Event 'new' on client #9\n")
        # Ends the wait of a follower that never looks again.
        hang_up = threading.Timer(2.0, os.close, [write_end])

        def subscribe(*args, **options):
            sound.plug(SPEAKER, 100, 100)
            hang_up.start()
            return mock.Mock(stdout=os.fdopen(read_end, "rb", buffering=0))

        follow = self.tracker.follow_volume

        def follow_and_stop():
            self.tracker.stop()
            return follow()

        self.tracker.follow_volume = follow_and_stop
        with mock.patch.object(tracker_module.subprocess, "Popen", subscribe), \
                mock.patch.object(tracker_module, "SUBSCRIBE_SECONDS", 0.05):
            self.tracker.watch()
        hang_up.join()
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 10, 10)

    def test_installing_without_loudness_leaves_the_follower_running(self):
        profile = {**self.loudness_off(), "quality": {"accepted": True}}
        self.patch("install_profile", lambda profile: "live")
        self.patch("loudness_unit_path", lambda: self.root / "follower.service")
        sound = self.sound(filter=100, speaker=50)
        helper.install_now(profile)
        verbs = [verb for verb, unit in sound.services
                 if unit == helper.LOUDNESS_SERVICE and verb in ("start", "restart", "stop", "disable")]
        self.assertIn(verbs[-1:], (["start"], ["restart"]))


class LeftAloneTests(FollowerTestCase):
    """What putting the volume right must not touch.  These pass without it, too."""

    def test_a_measurement_keeps_the_volumes_it_set(self):
        def busy():
            raise SystemExit("A measurement is running.")

        self.patch("state_lock", busy)
        for bypass in (False, True):
            with self.subTest(bypass=bypass):
                self.patch("compare_state", lambda bypass=bypass: {"bypass": bypass})
                sound = self.sound(filter=10, speaker=100)
                self.tracker.follow_volume()
                self.assert_volume(sound, FILTER, 10, 10)
                self.assert_volume(sound, SPEAKER, 100, 100)

    def test_a_mute_is_the_users_own(self):
        for name in (FILTER, SPEAKER):
            with self.subTest(name):
                sound = self.sound(filter=10, speaker=100)
                sound.muted.add(name)
                self.tracker.follow_volume()
                self.assertEqual(sound.muted, {name})


class PanelSourceTests(unittest.TestCase):
    """The panel's own text, as no test here can draw it."""

    def setUp(self):
        self.lines = (ROOT / "Panel.qml").read_text().splitlines()

    @staticmethod
    def indent(line):
        return len(line) - len(line.lstrip())

    def blocks_around(self, number):
        """The QML items around a line, innermost first, each as its own properties."""
        blocks, depth = [], self.indent(self.lines[number])
        for start in range(number, -1, -1):
            line = self.lines[start]
            if not line.strip() or self.indent(line) >= depth or not line.rstrip().endswith("{"):
                continue
            depth, properties, name = self.indent(line), {}, None
            for inner in self.lines[start + 1:]:
                if inner.strip() and self.indent(inner) <= depth:
                    break
                if self.indent(inner) == depth + 2:
                    name, _, value = inner.strip().partition(":")
                    properties[name] = value
                elif name:
                    properties[name] += " " + inner.strip()
            blocks.append(properties)
        return blocks

    def test_the_warning_is_shown_as_plain_text(self):
        shown = [self.blocks_around(number)[0] for number, line in enumerate(self.lines)
                 if "service.status.outputWarning" in line]
        self.assertTrue(any("outputWarning" in block.get("text", "")
                            and block.get("textFormat", "").strip() == "Text.PlainText" for block in shown),
                        "no text in the panel says what outputWarning says")

    def test_the_way_back_is_offered_while_the_silent_output_is_the_default(self):
        # The button there is hides as soon as the calibrated output is the
        # default, which is when nothing is heard.
        offers = []
        for number, line in enumerate(self.lines):
            if "service.useCalibratedOutput()" in line:
                offers.append(" && ".join(block["visible"] for block in self.blocks_around(number)
                                          if "visible" in block))
        self.assertTrue(offers)
        self.assertTrue(any("outputWarning" in shown and "!service.status.enabled" not in shown
                            for shown in offers), offers)


if __name__ == "__main__":
    unittest.main()
