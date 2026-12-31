#!/usr/bin/python3
"""The calibrated output itself, which is meant to stay out of the way.

While headphones are in, some laptops have no speaker output at all.  The
volume keys then find nothing behind the filter and turn the filter itself
down or mute it, and it is still that way when the speakers come back: the
calibration plays, and nobody hears it.  So its own volume stays at 100%,
unmuted, and while headphones play it is not the default output.
"""

import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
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

UNPATCHED_CODE_CHANGED_AT = helper.plugin_code_changed_at
FILTER = helper.VIRTUAL_SINK
SPEAKER = "alsa_output.pci-test.HiFi__Speaker__sink"
HEADPHONES = "alsa_output.pci-test.HiFi__Headphones__sink"
MONITOR = "alsa_output.pci-test.HiFi__HDMI1__sink"
BLUETOOTH = "bluez_output.00_11_22_33_44_55.1"
OTHER_CARD = "alsa_output.usb-test.HiFi__Headphones__sink"
SPEAKER_PORT = "[Out] Speaker"
HEADPHONE_PORT = "[Out] Headphones"
FULL = 65536
# One percent, for what rounding does to a volume.
ROUNDING = FULL // 100


def percent(value):
    return round(FULL * value / 100)


class FakeSound:
    """A sound server that remembers its volumes, and how loud the speakers got."""

    def __init__(self, *, default=FILTER, **volumes):
        names = {"filter": FILTER, "speaker": SPEAKER, "headphones": HEADPHONES, "monitor": MONITOR,
                 "bluetooth": BLUETOOTH, "other_card": OTHER_CARD}
        # The outputs chosen so far, the last one first: the sound server
        # plays on the first of them that is there.
        self.chosen = [default] if default == FILTER else [default, FILTER]
        self.volumes, self.muted, self.ports, self.unavailable = {}, set(), {}, set()
        for key, value in volumes.items():
            self.plug(names[key], *(value if isinstance(value, tuple) else (value,) * 2))
        self.heard = []
        self.services = []      # what systemd was asked, verb and unit
        self.streams = []       # application streams, as index and sink name
        self.moved = []         # what move-sink-input was asked

    @property
    def default(self):
        """The first output chosen that is there, and not on a jack with nothing in it."""
        return next((name for name in self.chosen if name in self.volumes
                     and not (name in self.unavailable and self.ports.get(name) == HEADPHONE_PORT)),
                    next(iter(self.volumes), ""))

    def plug(self, name, *percents):
        self.volumes[name] = [percent(value) for value in percents]
        self.ports.setdefault(name, HEADPHONE_PORT if "Headphones" in name else
                              SPEAKER_PORT if name == SPEAKER else None)

    def unplug(self, name):
        del self.volumes[name]

    def port(self, name, port):
        """The jack of an output that the speakers and headphones share."""
        self.ports[name] = port

    def loudness(self):
        """Both volumes together, per channel, as one raw volume; nothing while muted."""
        if self.muted & {FILTER, SPEAKER} or self.ports.get(SPEAKER) != SPEAKER_PORT:
            return [0, 0]
        return [round(a * b / FULL) for a, b in zip(self.volumes[FILTER], self.volumes[SPEAKER])]

    def sink(self, index, name, values):
        item = {"index": index, "name": name, "description": name, "mute": name in self.muted,
                "base_volume": {"value": FULL}, "properties": {"object.id": str(index)},
                "volume": {side: {"value": value, "value_percent": f"{value * 100 // FULL}%"}
                           for side, value in zip(("front-left", "front-right", "rear-left", "rear-right"), values)}}
        if name.startswith("alsa_output."):
            item["properties"]["device.name"] = "alsa_card." + name[len("alsa_output."):].rsplit(".", 1)[0]
        if self.ports.get(name):
            item["active_port"] = self.ports[name]
            item["ports"] = [
                {"name": SPEAKER_PORT, "type": "Speaker", "availability": "availability unknown"},
                {"name": HEADPHONE_PORT, "type": "Headphones",
                 "availability": "not available" if name in self.unavailable else "available"}]
        return item

    def pactl_json(self, kind):
        if kind == "sink-inputs":
            order = list(self.volumes)
            return [{"index": index, "sink": order.index(name) + 1,
                     "properties": {"application.name": "Music"}}
                    for index, name in self.streams if name in order]
        if kind != "sinks":
            return []
        return [self.sink(index, name, values) for index, (name, values) in enumerate(self.volumes.items(), 1)]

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
            self.moved.append(tuple(rest))
            return answer()
        name = rest[0]
        if name not in self.volumes:
            return answer(1)
        if command == "set-default-sink":
            self.chosen = [name] + [other for other in self.chosen if other != name]
        elif command == "get-sink-volume":
            return answer(out="Volume: " + ", ".join(
                f"front: {value} / {value * 100 // FULL}% / "
                + (f"{60 * helper.math.log10(value / FULL):.2f} dB" if value else "-inf dB")
                for value in self.volumes[name]))
        elif command == "set-sink-mute":
            (self.muted.add if rest[1] in ("1", "yes", "true") else self.muted.discard)(name)
            if SPEAKER in self.volumes:
                self.heard.append(max(self.loudness()))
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
        self.patch("DATA", self.root)
        self.patch("STEPPED_ASIDE", self.root / "stepped-aside.json")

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


class StatusTests(PanelTestCase):
    """What the panel is told about the speakers behind the calibration."""

    def test_speakers_that_can_play_are_not_away(self):
        for volumes in (dict(filter=100, speaker=50), dict(filter=10, speaker=0)):
            with self.subTest(**volumes):
                self.sound(**volumes)
                self.assertIs(helper.status_payload()["speakersAway"], False)

    def test_speakers_gone_or_switched_to_headphones_are_away(self):
        gone = self.sound(filter=100, headphones=20, default=HEADPHONES)
        self.assertIs(helper.status_payload()["speakersAway"], True)
        shared = self.sound(filter=100, speaker=50)
        shared.port(SPEAKER, HEADPHONE_PORT)
        self.assertIs(helper.status_payload()["speakersAway"], True)
        self.assertIn(FILTER, gone.volumes)

    def test_a_mute_or_a_low_volume_adds_no_sentence_to_the_panel(self):
        sound = self.sound(filter=100, speaker=0)
        sound.muted.add(SPEAKER)
        payload = helper.status_payload()
        self.assertTrue(payload["enabled"])
        self.assertNotIn("outputWarning", payload)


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
        # Asked for by name, so it is heard: this mute is dropped, not handed on.
        self.assertEqual(sound.muted, set())
        self.assert_volume(sound, SPEAKER, 50, 50)

    def test_without_the_speakers_it_says_so_and_leaves_the_headphones_playing(self):
        sound = self.sound(filter=100, headphones=20, default=HEADPHONES)
        with self.assertRaisesRegex(SystemExit, "(?i)speaker"):
            helper.use_calibrated_output()
        self.assertEqual(sound.default, HEADPHONES)

    def test_with_headphones_on_the_speakers_own_output_it_says_so_too(self):
        sound = self.sound(filter=100, speaker=50, default=SPEAKER)
        sound.port(SPEAKER, HEADPHONE_PORT)
        with self.assertRaisesRegex(SystemExit, "(?i)headphones"):
            helper.use_calibrated_output()
        self.assertEqual(sound.default, SPEAKER)


class SettleTests(VolumeTestCase):
    def test_a_filter_that_cannot_be_raised_leaves_the_speakers_as_they_were(self):
        sound = self.sound(filter=10, speaker=100)
        set_volume = helper.set_sink_volume
        self.patch("set_sink_volume", lambda name, values: name != FILTER and set_volume(name, values))
        for _ in range(2):          # a second try must not take it off twice
            self.assertFalse(helper.settle_filter_volume())
            self.assert_volume(sound, SPEAKER, 100, 100)

    def test_a_filter_that_went_up_without_saying_so_leaves_the_speakers_down(self):
        # The sound server took the volume and the answer was lost: a command that ran out of time.
        sound = self.sound(filter=10, speaker=100)
        loudness = sound.loudness()
        set_volume = helper.set_sink_volume
        self.patch("set_sink_volume", lambda name, values: set_volume(name, values) and name != FILTER)
        self.assertFalse(helper.settle_filter_volume())
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 10, 10)
        self.assertTrue(helper.settle_filter_volume())          # nothing is left to hand on
        self.assert_volume(sound, SPEAKER, 10, 10)
        self.assert_never_louder_than(sound, loudness)

    def test_one_volume_for_all_goes_to_speakers_with_other_channels(self):
        sound = self.sound(filter=25, speaker=(80, 80, 80, 80))
        self.assertTrue(helper.settle_filter_volume())
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 20, 20, 20, 20)

    def test_a_balance_stays_on_the_filter_when_the_speakers_have_other_channels(self):
        # At full, the side that was turned off would be heard.
        for balance in ((0, 100), (30, 60)):
            with self.subTest(balance=balance):
                sound = self.sound(filter=balance, speaker=(80, 80, 80, 80))
                self.assertTrue(helper.settle_filter_volume())
                self.assert_volume(sound, FILTER, *balance)
                self.assert_volume(sound, SPEAKER, 80, 80, 80, 80)

    def test_a_boost_on_the_filter_is_not_passed_on(self):
        sound = self.sound(filter=150, speaker=80)
        self.assertTrue(helper.settle_filter_volume())
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 80, 80)

    def test_a_mute_on_the_filter_goes_to_the_speakers_without_a_sound(self):
        # The mute key only reaches the speakers, so it could never undo this one.
        for volume in (100, 20):
            with self.subTest(filter=volume):
                sound = self.sound(filter=volume, speaker=60)
                sound.muted.add(FILTER)
                self.assertTrue(helper.settle_filter_volume())
                self.assertEqual(sound.muted, {SPEAKER})
                self.assert_volume(sound, FILTER, 100, 100)
                self.assert_volume(sound, SPEAKER, 60 * volume / 100, 60 * volume / 100)
                self.assertEqual(max(sound.heard), 0, "something was heard while a mute was moved")

    def test_speakers_that_cannot_be_muted_leave_the_filter_muted(self):
        sound = self.sound(filter=100, speaker=60)
        sound.muted.add(FILTER)
        set_mute = helper.set_sink_mute
        self.patch("set_sink_mute", lambda name, muted: name != SPEAKER and set_mute(name, muted))
        self.assertFalse(helper.settle_filter_volume())
        self.assertEqual(sound.muted, {FILTER})

    def test_headphones_on_the_speakers_own_output_get_none_of_it(self):
        # The volume there is the headphones' own while they are plugged in.
        sound = self.sound(filter=10, speaker=80)
        sound.muted.add(FILTER)
        sound.port(SPEAKER, HEADPHONE_PORT)
        self.assertTrue(helper.settle_filter_volume())
        self.assert_volume(sound, FILTER, 10, 10)
        self.assert_volume(sound, SPEAKER, 80, 80)
        self.assertEqual(sound.muted, {FILTER})


class RestartTests(VolumeTestCase):
    """The sound server remembers the filter's volume across a reinstall."""

    def test_the_filter_asks_not_to_be_given_what_was_remembered(self):
        graph = helper.filter_config(SPEAKER, {"input_gain_linear": 1.0, "filters": []})
        for node in ("capture.props", "playback.props"):
            body = graph.split(node + " = {", 1)[1].split("}", 1)[0]
            self.assertIn("state.restore-props = false", body, node)

    def written_by_an_older_version(self):
        """A filter file as it was before it asked, and as it is written now."""
        graph = helper.filter_config(SPEAKER, {"input_gain_linear": 1.0, "filters": []})
        older = "".join(line for line in graph.splitlines(keepends=True) if "state.restore-props" not in line)
        self.assertEqual(graph.count("\n") - older.count("\n"), 2)
        self.patch("FRAGMENT", self.root / "90-tuning.conf")
        helper.FRAGMENT.write_text(older)
        return graph, older

    def test_a_filter_file_from_an_older_version_gets_it_and_nothing_else(self):
        graph, _ = self.written_by_an_older_version()
        sound = self.sound(filter=100, speaker=50)
        self.assertTrue(helper.refresh_filter_file())
        self.assertEqual(helper.FRAGMENT.read_text(), graph)
        self.assertEqual(sound.services, [], "refreshing the file restarted something")
        self.assertFalse(helper.refresh_filter_file(), "a file that has it was written again")

    def test_a_file_that_is_not_the_plugins_own_is_left_as_it_is(self):
        _, older = self.written_by_an_older_version()
        for name, text in (("somebody else's", older.replace(helper.CALIBRATOR_HEADER, "# Written by hand")),
                           ("another shape", older.replace("    playback.props = {", "    playback.props = { #")),
                           ("empty", "")):
            with self.subTest(name):
                helper.FRAGMENT.write_text(text)
                self.assertFalse(helper.refresh_filter_file())
                self.assertEqual(helper.FRAGMENT.read_text(), text)

    def test_no_filter_file_is_no_reason_to_write_one(self):
        self.patch("FRAGMENT", self.root / "90-tuning.conf")
        self.assertFalse(helper.refresh_filter_file())
        self.assertFalse(helper.FRAGMENT.exists())

    def restarting(self, sound):
        """As the real one: the filter that comes back knows nothing of the volume and mute of the one before."""
        answer = sound.run

        def run(args, **options):
            if args[:3] == ["systemctl", "--user", "restart"] and args[-1] == helper.SERVICE:
                sound.volumes[FILTER] = [FULL, FULL]
                sound.muted.discard(FILTER)
                if SPEAKER in sound.volumes:
                    sound.heard.append(max(sound.loudness()))
            return answer(args, **options)

        self.patch("run", run)
        self.patch("calibration_sink_present", lambda: True)

    def test_a_restart_does_not_drop_what_the_filter_was_turned_down_by(self):
        sound = self.sound(filter=10, speaker=100)
        self.restarting(sound)
        loudness = sound.loudness()
        helper.restart_tuning()
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 10, 10)
        self.assert_never_louder_than(sound, loudness)

    def test_a_restart_does_not_drop_a_mute_of_the_filter(self):
        sound = self.sound(filter=100, speaker=60)
        sound.muted.add(FILTER)
        self.restarting(sound)
        helper.restart_tuning()
        self.assertEqual(sound.muted, {SPEAKER})
        self.assert_never_louder_than(sound, [0, 0])

    def test_with_the_speakers_away_the_new_filter_keeps_it(self):
        sound = self.sound(filter=10, headphones=20, default=HEADPHONES)
        sound.muted.add(FILTER)
        self.restarting(sound)
        helper.restart_tuning()
        self.assert_volume(sound, FILTER, 10, 10)
        self.assertEqual(sound.muted, {FILTER})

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
        self.now = 1000.0
        self.tracker.clock = lambda: self.now

    def later(self, seconds=5.0):
        self.now += seconds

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
        sound.volumes[FILTER] = [percent(10)] * 2     # the volume keys, quicker than this
        self.assertTrue(self.tracker.follow_volume())
        # Raised now, the 10% would be forgotten and the speakers come back at full.
        self.assert_volume(sound, FILTER, 10, 10)

        self.later()
        sound.unplug(HEADPHONES)                 # and out again
        sound.plug(SPEAKER, 100, 100)
        loudness = sound.loudness()
        self.assertTrue(self.tracker.follow_volume())
        self.later(tracker_module.STEADY_SECONDS)
        self.assertTrue(self.tracker.follow_volume())
        self.assert_recovered(sound, loudness)

    def test_speakers_that_get_their_own_volume_a_moment_after_they_are_back(self):
        # The filter was turned down long ago, so it has stood still for as long as anyone asks.
        sound = self.sound(filter=20, headphones=20, default=HEADPHONES)
        self.assertTrue(self.tracker.follow_volume())
        self.later()
        self.assertTrue(self.tracker.follow_volume())

        sound.unplug(HEADPHONES)
        sound.plug(SPEAKER, 100, 100)            # back, and not yet at the volume they had
        self.assertTrue(self.tracker.follow_volume())
        self.assert_volume(sound, FILTER, 20, 20)
        self.assert_volume(sound, SPEAKER, 100, 100)
        self.assertIsNotNone(self.tracker.look_again, "nothing would wake the follower to hand it on")
        sound.volumes[SPEAKER] = [percent(60)] * 2      # the sound server gives it back
        loudness = sound.loudness()

        self.later(tracker_module.STEADY_SECONDS)
        self.assertTrue(self.tracker.follow_volume())
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 12, 12)
        self.assert_never_louder_than(sound, loudness)

    def test_a_filter_already_down_at_login_is_put_right(self):
        # After a reboot nothing here ever saw the speakers go away.
        sound = self.sound(filter=10, speaker=100)
        loudness = sound.loudness()
        self.assertTrue(self.tracker.follow_volume())
        self.later(tracker_module.STEADY_SECONDS)
        self.assertTrue(self.tracker.follow_volume())
        self.assert_recovered(sound, loudness)

    def test_it_is_put_right_while_the_calibration_is_switched_off(self):
        # The plain sound goes through the same filter, so it is as silent.
        self.patch("compare_state", lambda: {"bypass": True})
        sound = self.sound(filter=10, speaker=100)
        loudness = sound.loudness()
        self.assertTrue(self.tracker.follow_volume())
        self.later(tracker_module.STEADY_SECONDS)
        self.assertTrue(self.tracker.follow_volume())
        self.assert_recovered(sound, loudness)
        self.assertEqual(self.written, [], "the plain sound's controls are not the follower's to write")

    def test_it_is_put_right_with_nothing_else_to_follow(self):
        self.loudness_off()
        sound = self.sound(filter=10, speaker=100)
        loudness = sound.loudness()
        watched = []

        def watch():
            # What the real one does once the wait it was left with is over.
            watched.append(True)
            self.assertIsNotNone(self.tracker.look_again, "nothing would wake the follower to put it right")
            self.later(tracker_module.STEADY_SECONDS)
            self.tracker.stop()
            return self.tracker.follow_volume()

        self.tracker.watch = watch
        self.tracker.run()
        self.assert_recovered(sound, loudness)
        self.assertEqual(watched, [True], "the follower left before the headphones could come out")
        self.assertFalse(any(controls.get("loudcomp:enabled") for controls in self.written))

    def test_speakers_back_before_the_subscription_is_up_are_noticed(self):
        sound = self.sound(filter=10)
        self.tracker.clock = time.monotonic      # the waits below are real ones, and short
        self.assertTrue(self.tracker.follow_volume())
        # Nothing is left to wake the follower but the look that follows subscribing.
        self.tracker.look_again = None
        read_end, write_end = os.pipe()
        # Something else happens, but nothing is ever said about the speakers.
        os.write(write_end, b"Event 'new' on client #9\n")
        closed = []
        # Ends the wait of a follower that never looks again.
        hang_up = threading.Timer(2.0, lambda: closed.append(os.close(write_end)))

        def subscribe(*args, **options):
            sound.plug(SPEAKER, 100, 100)
            hang_up.start()
            return mock.Mock(stdout=os.fdopen(read_end, "rb", buffering=0))

        follow = self.tracker.follow_volume

        def follow_until_handed_on():
            done = follow()
            if min(sound.volumes[FILTER]) >= FULL - ROUNDING:
                self.tracker.stop()
            return done

        self.tracker.follow_volume = follow_until_handed_on
        with mock.patch.object(tracker_module.subprocess, "Popen", subscribe), \
                mock.patch.object(tracker_module, "SUBSCRIBE_SECONDS", 0.05), \
                mock.patch.object(tracker_module, "STEADY_SECONDS", 0.05):
            self.tracker.watch()
        hang_up.cancel()
        hang_up.join()
        if not closed:
            os.close(write_end)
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


class FollowerStartTests(FollowerTestCase):
    """What the follower does once, before it follows anything."""

    def older_filter_file(self):
        graph = helper.filter_config(SPEAKER, {"input_gain_linear": 1.0, "filters": []})
        self.patch("FRAGMENT", self.root / "90-tuning.conf")
        helper.FRAGMENT.write_text(
            "".join(line for line in graph.splitlines(keepends=True) if "state.restore-props" not in line))
        return graph

    def start_and_stop(self):
        self.sound(filter=100, speaker=50)
        self.tracker.running = False
        self.tracker.run()

    def test_a_filter_file_from_an_older_version_is_refreshed_at_the_start(self):
        graph = self.older_filter_file()
        self.start_and_stop()
        self.assertEqual(helper.FRAGMENT.read_text(), graph)

    def test_it_waits_for_the_next_start_while_a_measurement_holds_the_state(self):
        graph = self.older_filter_file()

        def busy():
            raise SystemExit("Another calibration action is running.")

        self.patch("state_lock", busy)
        self.start_and_stop()
        self.assertNotEqual(helper.FRAGMENT.read_text(), graph)

    def test_speakers_given_their_volume_a_moment_after_they_appear_are_read_then(self):
        # The sound server creates an output first and gives it its volume after.
        sound = self.sound(filter=20, speaker=100)
        self.assertTrue(self.tracker.follow_volume())
        self.assert_volume(sound, FILTER, 20, 20)
        self.assert_volume(sound, SPEAKER, 100, 100)
        self.assertIsNotNone(self.tracker.look_again, "nothing would wake the follower to hand it on")
        sound.volumes[SPEAKER] = [percent(60)] * 2
        loudness = sound.loudness()
        self.later(tracker_module.STEADY_SECONDS)
        self.assertTrue(self.tracker.follow_volume())
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 12, 12)
        self.assert_never_louder_than(sound, loudness)

    def test_without_a_calibration_nothing_is_written(self):
        self.older_filter_file()
        before = helper.FRAGMENT.read_text()
        helper.PROFILE.unlink()
        self.start_and_stop()
        self.assertEqual(helper.FRAGMENT.read_text(), before)


class FilterFileTests(FollowerTestCase):
    """The follower gives a filter file from an older version what it lacks."""

    def test_a_file_left_alone_while_the_state_was_held_is_looked_at_later(self):
        # During an update the status that starts the follower may hold the state itself.
        looked, held = [], [True]
        self.patch("refresh_filter_file", lambda: looked.append(True))

        @contextlib.contextmanager
        def lock(wait_seconds=0.0):
            if held[0]:
                raise SystemExit("Another change to the calibration is running; try again when it has finished.")
            yield

        self.patch("state_lock", lock)
        self.sound(filter=100, speaker=50)
        self.assertFalse(self.tracker.follow_volume())
        self.assertEqual(looked, [])
        held[0] = False
        for _ in range(3):
            self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(looked, [True], "once is enough")

    def test_a_helper_from_before_there_was_such_a_file_to_put_right_is_asked_nothing(self):
        self.patch("refresh_filter_file", None)
        self.sound(filter=100, speaker=50)
        self.assertTrue(self.tracker.follow_volume())
        self.assertTrue(self.tracker.filter_file_seen)


class HeadphonesTests(FollowerTestCase):
    """While headphones play in the speakers' place, the sound is theirs."""

    def test_headphones_with_an_output_of_their_own_take_the_sound(self):
        sound = self.sound(filter=100, speaker=60)
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.default, FILTER)

        sound.unplug(SPEAKER)                    # headphones in
        sound.plug(HEADPHONES, 20, 20)
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.default, HEADPHONES)

        sound.unplug(HEADPHONES)                 # and out: the sound server falls back by itself
        sound.plug(SPEAKER, 60, 60)
        self.assertEqual(sound.default, FILTER)
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.default, FILTER)
        self.assertFalse(helper.STEPPED_ASIDE.exists())
        self.assert_volume(sound, SPEAKER, 60, 60)

    def test_headphones_on_the_speakers_own_output_take_the_sound_and_give_it_back(self):
        sound = self.sound(filter=100, speaker=60)
        self.assertTrue(self.tracker.follow_volume())

        sound.port(SPEAKER, HEADPHONE_PORT)      # headphones in
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.default, SPEAKER, "the headphones still get the speakers' correction")

        sound.port(SPEAKER, SPEAKER_PORT)        # and out
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.default, FILTER)
        self.assertFalse(helper.STEPPED_ASIDE.exists())

    def test_the_calibration_is_chosen_again_before_the_sound_server_has_gone_back(self):
        # The port was switched by hand with nothing in the jack, so the sound
        # server never played there and still has the calibration as default.
        sound = self.sound(filter=100, speaker=60)
        sound.unavailable.add(SPEAKER)
        sound.port(SPEAKER, HEADPHONE_PORT)
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.chosen[0], SPEAKER)
        self.assertEqual(sound.default, FILTER)

        answer, asked = sound.run, []

        def still_the_calibration(args, **options):
            if args[:2] == ["pactl", "get-default-sink"] and not asked:
                asked.append(True)
                return subprocess.CompletedProcess(args, 0, FILTER + "\n", "")
            return answer(args, **options)

        self.patch("run", still_the_calibration)
        sound.port(SPEAKER, SPEAKER_PORT)
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.default, FILTER, "the plain speakers were left as the default")
        self.assertFalse(helper.STEPPED_ASIDE.exists())

    def test_it_is_handed_over_while_the_calibration_is_switched_off_too(self):
        self.patch("compare_state", lambda: {"bypass": True})
        sound = self.sound(filter=100, speaker=60)
        sound.port(SPEAKER, HEADPHONE_PORT)
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.default, SPEAKER)

    def test_an_output_chosen_while_the_headphones_were_in_is_kept(self):
        sound = self.sound(filter=100, speaker=60, bluetooth=30)
        sound.port(SPEAKER, HEADPHONE_PORT)
        self.assertTrue(self.tracker.follow_volume())
        helper.run(["pactl", "set-default-sink", BLUETOOTH])
        sound.port(SPEAKER, SPEAKER_PORT)
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.default, BLUETOOTH)
        self.assertFalse(helper.STEPPED_ASIDE.exists())

    def test_switching_the_plugin_off_leaves_nothing_to_take_back_later(self):
        sound = self.sound(filter=100, speaker=60)
        sound.port(SPEAKER, HEADPHONE_PORT)
        self.assertTrue(self.tracker.follow_volume())
        self.assertTrue(helper.STEPPED_ASIDE.exists())
        helper.forget_loudness_tracker()
        self.assertFalse(helper.STEPPED_ASIDE.exists())

    def test_plain_speakers_chosen_by_the_user_are_not_taken_back(self):
        # Nothing was handed over here, so there is nothing to take back.
        sound = self.sound(filter=100, speaker=60, default=SPEAKER)
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.default, SPEAKER)

    def test_a_stream_pinned_to_the_calibration_is_let_go(self):
        sound = self.sound(filter=100, speaker=60)
        sound.streams = [(41, FILTER), (42, SPEAKER)]
        sound.port(SPEAKER, HEADPHONE_PORT)
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(sound.moved, [("41", "@DEFAULT_SINK@")])

    def test_the_sound_is_handed_over_before_a_burst_of_changes_is_waited_out(self):
        sound = self.sound(filter=100, speaker=60)
        self.assertTrue(self.tracker.follow_volume())
        read_end, write_end = os.pipe()
        hang_up = threading.Timer(2.0, os.close, [write_end])
        found = []

        def subscribe(*args, **options):
            sound.port(SPEAKER, HEADPHONE_PORT)
            os.write(write_end, b"Event 'change' on sink #2\n")
            hang_up.start()
            return mock.Mock(stdout=os.fdopen(read_end, "rb", buffering=0))

        def after_the_burst():
            found.append(sound.default)
            self.tracker.stop()
            return True

        self.tracker.follow_volume = after_the_burst
        with mock.patch.object(tracker_module.subprocess, "Popen", subscribe):
            self.tracker.watch()
        hang_up.cancel()
        os.close(write_end)
        self.assertEqual(found, [SPEAKER], "the headphones got the speakers' correction for a whole burst")

    def test_the_contour_keeps_what_the_speakers_left_it_at(self):
        sound = self.sound(filter=100, speaker=60)
        self.assertTrue(self.tracker.follow_volume())
        written = len(self.written)
        self.assertTrue(written)
        sound.port(SPEAKER, HEADPHONE_PORT)
        sound.volumes[SPEAKER] = [percent(15)] * 2       # the headphones' own volume
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(len(self.written), written, "the headphones' volume was written into the speakers' contour")
        sound.port(SPEAKER, SPEAKER_PORT)
        sound.volumes[SPEAKER] = [percent(60)] * 2
        self.assertTrue(self.tracker.follow_volume())
        self.assertEqual(len(self.written), written)

    def test_a_volume_left_on_the_filter_waits_for_the_speakers(self):
        sound = self.sound(filter=100, speaker=60)
        self.assertTrue(self.tracker.follow_volume())
        sound.port(SPEAKER, HEADPHONE_PORT)
        sound.volumes[FILTER] = [percent(50)] * 2
        sound.muted.add(FILTER)
        self.assertTrue(self.tracker.follow_volume())
        self.later()
        self.assertTrue(self.tracker.follow_volume())
        self.assert_volume(sound, FILTER, 50, 50)
        self.assert_volume(sound, SPEAKER, 60, 60)

        sound.port(SPEAKER, SPEAKER_PORT)
        self.assertTrue(self.tracker.follow_volume())
        self.later(tracker_module.STEADY_SECONDS)
        self.assertTrue(self.tracker.follow_volume())
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 30, 30)
        self.assertEqual(sound.muted, {SPEAKER})

    def test_the_note_stays_until_the_sound_is_back_on_the_calibration(self):
        for name, broken in (("the default is not told", "get-default-sink"),
                             ("the calibration is not taken", "set-default-sink")):
            with self.subTest(name):
                sound = self.sound(filter=100, speaker=60)
                self.tracker = tracker_module.Tracker(helper)
                self.tracker.clock = lambda: self.now
                self.assertTrue(self.tracker.follow_volume())
                sound.port(SPEAKER, HEADPHONE_PORT)      # headphones in
                self.assertTrue(self.tracker.follow_volume())
                self.assertEqual(sound.default, SPEAKER)
                self.assertTrue(helper.STEPPED_ASIDE.exists())

                answer, working = sound.run, []

                def run(args, **options):
                    if args[:2] == ["pactl", broken] and not working:
                        # As a command that ran out of time answers.
                        return subprocess.CompletedProcess(args, helper.TIMED_OUT, "", "")
                    return answer(args, **options)

                self.patch("run", run)
                sound.port(SPEAKER, SPEAKER_PORT)        # and out, while the sound server does not answer
                self.assertFalse(self.tracker.follow_volume(), "nothing would have it tried again")
                self.assertEqual(sound.default, SPEAKER)
                self.assertTrue(helper.STEPPED_ASIDE.exists(), "forgotten, the sound stays off the calibration")

                working.append(True)
                self.assertTrue(self.tracker.follow_volume())
                self.assertEqual(sound.default, FILTER)
                self.assertFalse(helper.STEPPED_ASIDE.exists())


class SliderTests(FollowerTestCase):
    """Turned down in a mixer, with the speakers there to hear it."""

    def test_a_slider_being_dragged_is_handed_on_once_when_it_rests(self):
        sound = self.sound(filter=100, speaker=80)
        self.assertTrue(self.tracker.follow_volume())
        for volume in (90, 70, 50):
            sound.volumes[FILTER] = [percent(volume)] * 2
            self.later(0.3)
            self.assertTrue(self.tracker.follow_volume())
            self.assert_volume(sound, SPEAKER, 80, 80)
        self.assertIsNotNone(self.tracker.look_again, "nothing would wake the follower when the slider rests")
        self.later(tracker_module.STEADY_SECONDS)
        loudness = sound.loudness()
        self.assertTrue(self.tracker.follow_volume())
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 40, 40)
        self.assert_never_louder_than(sound, loudness)

    def test_the_follower_wakes_by_itself_when_the_slider_rests(self):
        sound = self.sound(filter=100, speaker=80)
        self.tracker.clock = tracker_module.time.monotonic
        self.assertTrue(self.tracker.follow_volume())
        read_end, write_end = os.pipe()
        hang_up = threading.Timer(1.5, os.close, [write_end])

        def subscribe(*args, **options):
            sound.volumes[FILTER] = [percent(50)] * 2
            os.write(write_end, b"Event 'change' on sink #1\n")
            hang_up.start()
            return mock.Mock(stdout=os.fdopen(read_end, "rb", buffering=0))

        with mock.patch.object(tracker_module.subprocess, "Popen", subscribe), \
                mock.patch.object(tracker_module, "STEADY_SECONDS", 0.2), \
                mock.patch.object(tracker_module, "SUBSCRIBE_SECONDS", 30.0):
            self.tracker.watch()
        hang_up.join()
        self.assert_volume(sound, FILTER, 100, 100)
        self.assert_volume(sound, SPEAKER, 40, 40)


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

    def test_a_mute_of_the_speakers_is_the_users_own(self):
        sound = self.sound(filter=10, speaker=100)
        sound.muted.add(SPEAKER)
        self.tracker.follow_volume()
        self.assertEqual(sound.muted, {SPEAKER})

    def test_nothing_is_unmuted_that_can_be_heard(self):
        sound = self.sound(filter=100, speaker=100)
        sound.muted.add(FILTER)
        self.tracker.follow_volume()
        self.later(tracker_module.STEADY_SECONDS)
        self.tracker.follow_volume()
        self.assertEqual(sound.muted, {SPEAKER})
        self.assertEqual(max(sound.heard), 0)

    def test_sound_that_plays_elsewhere_stays_there(self):
        for default, extra in ((BLUETOOTH, dict(bluetooth=30)), (MONITOR, dict(monitor=30))):
            with self.subTest(default):
                sound = self.sound(filter=100, headphones=20, default=default, **extra)
                self.tracker.follow_volume()
                self.assertEqual(sound.default, default)
                self.assertFalse(helper.STEPPED_ASIDE.exists())

    def test_only_headphones_of_the_speakers_own_card_take_the_sound(self):
        for name, extra in (("a monitor", dict(monitor=30)), ("a Bluetooth speaker", dict(bluetooth=30)),
                            ("headphones on another card", dict(other_card=30))):
            with self.subTest(name):
                sound = self.sound(filter=100, **extra)
                self.tracker.follow_volume()
                self.assertEqual(sound.default, FILTER)

    def test_a_headphone_output_with_nothing_plugged_in_is_not_chosen(self):
        sound = self.sound(filter=100, headphones=20)
        sound.unavailable.add(HEADPHONES)
        self.tracker.follow_volume()
        self.assertEqual(sound.default, FILTER)


class UpdateTests(VolumeTestCase):
    """An update replaces the plugin's files and restarts nothing."""

    STARTED = 1_798_673_420

    def setUp(self):
        super().setUp()
        self.asked = []
        self.systemd = {"tuning": "active", "ActiveState": "active",
                        "ExecMainStartTimestamp": f"@{self.STARTED}"}
        self.changed = self.STARTED - 3600.0
        self.patch("run", self.systemctl)
        self.patch("graph_kind", lambda: "calibrator")
        self.patch("plugin_code_changed_at", lambda: self.changed)
        self.patch("ensure_loudness_unit", lambda: self.asked.append(("unit", helper.LOUDNESS_SERVICE)))
        # The calibration switched off or not, and what was written of the plain sound.
        self.bypass, self.plain = False, []
        self.patch("state_lock", lambda wait_seconds=0.0: contextlib.nullcontext())
        self.patch("compare_state", lambda: {"bypass": self.bypass})
        self.patch("bypass_level_match", lambda profile: -8.5)
        self.patch("apply_controls_live", lambda controls: self.plain.append((list(self.asked), controls)) or True)

    def systemctl(self, args, **options):
        self.assertEqual(args[:2], ["systemctl", "--user"], args)
        if args[2] == "is-active":
            self.assertEqual(args[3], helper.SERVICE)
            return subprocess.CompletedProcess(args, 0, self.systemd["tuning"] + "\n", "")
        if args[2] == "show":
            self.assertEqual(args[3], helper.LOUDNESS_SERVICE)
            self.assertIn("--timestamp=unix", args)
            return subprocess.CompletedProcess(args, 0, "".join(
                f"{name}={self.systemd[name]}\n" for name in ("ActiveState", "ExecMainStartTimestamp")), "")
        self.assertNotIn("--no-block", args, "the status that follows would find the tracker between two states")
        self.asked.append((args[2], args[-1]))
        return subprocess.CompletedProcess(args, 0, "", "")

    def test_a_tracker_from_before_the_update_is_started_again(self):
        self.changed = self.STARTED + 600.0
        self.assertTrue(helper.keep_tracker_current())
        # Its unit first: an older version's may start the tracker in another way.
        self.assertEqual(self.asked, [("unit", helper.LOUDNESS_SERVICE), ("restart", helper.LOUDNESS_SERVICE)])
        self.assertEqual(self.plain, [], "the calibration plays: nothing of the plain sound is written")

    def test_the_plain_sound_keeps_its_level_when_an_older_tracker_is_restarted(self):
        # A tracker of 1.3.0 writes the calibration's gain over it as it stops.
        self.changed = self.STARTED + 600.0
        self.bypass = True
        self.assertTrue(helper.keep_tracker_current())
        (asked, controls), = self.plain
        self.assertEqual(asked[-1], ("restart", helper.LOUDNESS_SERVICE), "written before the old tracker had stopped")
        self.assertEqual(controls, helper.transparent_controls(level_match_db=-8.5))
        self.assertAlmostEqual(controls["limiter:g_in"], 10 ** (-8.5 / 20), places=5)
        self.assertEqual(controls["loudcomp:enabled"], 0.0)

    def test_the_plain_sound_is_left_alone_where_no_tracker_was_stopped(self):
        self.bypass = True
        self.systemd["ActiveState"] = "inactive"
        self.assertTrue(helper.keep_tracker_current())
        self.assertEqual(self.asked[-1], ("start", helper.LOUDNESS_SERVICE))
        self.assertEqual(self.plain, [])
        self.asked.clear()
        self.systemd["ActiveState"] = "active"
        self.assertFalse(helper.keep_tracker_current())         # current: nothing was restarted
        self.assertEqual(self.plain, [])

    def test_a_measurement_that_holds_the_state_keeps_the_plain_sound_its_own(self):
        self.changed = self.STARTED + 600.0
        self.bypass = True

        @contextlib.contextmanager
        def held(wait_seconds=0.0):
            raise SystemExit("Another change to the calibration is running; try again when it has finished.")
            yield

        self.patch("state_lock", held)
        self.assertTrue(helper.keep_tracker_current(), "the tracker was started again all the same")
        self.assertEqual(self.plain, [])

    def test_the_slots_of_before_are_taken_over_before_the_tracker_starts(self):
        # The tracker reads the playing profile as it starts.
        for name, slots in (("taken over", None), ("held by another change", SystemExit("busy")),
                            ("unreadable", helper.LibraryUnreadable("no list")), ("no folder", OSError("gone"))):
            with self.subTest(name):
                order = []

                def take_over(slots=slots):
                    order.append("slots")
                    if slots is not None:
                        raise slots

                self.patch("library_entries", take_over)
                self.patch("keep_tracker_current", lambda: order.append("tracker"))
                self.patch("status_payload", lambda: order.append("status") or {})
                with contextlib.redirect_stdout(io.StringIO()) as said:
                    helper.dispatch(mock.Mock(), "status-json")
                self.assertEqual(order, ["slots", "tracker", "status"])
                self.assertEqual(json.loads(said.getvalue()), {})

    def test_a_tracker_started_after_the_update_is_left_alone(self):
        for name, changed in (("an hour before", self.STARTED - 3600.0), ("in the same second", self.STARTED + 0.9)):
            with self.subTest(name):
                self.changed = changed
                self.assertFalse(helper.keep_tracker_current())
                self.assertEqual(self.asked, [])

    def test_a_file_dated_ahead_of_the_clock_does_not_restart_it_at_every_status(self):
        self.changed = time.time() + 86400.0
        self.assertFalse(helper.keep_tracker_current())
        self.assertEqual(self.asked, [])

    def test_a_tracker_an_older_version_had_stopped_is_started(self):
        for state in ("inactive", "failed"):
            with self.subTest(state):
                self.asked.clear()
                self.systemd["ActiveState"] = state
                self.assertTrue(helper.keep_tracker_current())
                self.assertEqual(self.asked, [("unit", helper.LOUDNESS_SERVICE), ("start", helper.LOUDNESS_SERVICE)])

    def test_nothing_is_started_where_no_calibration_plays(self):
        self.changed = self.STARTED + 600.0
        for tracker in ("active", "inactive"):
            self.systemd["ActiveState"] = tracker
            with self.subTest("the calibration is switched off completely", tracker=tracker):
                self.systemd["tuning"] = "inactive"
                self.assertFalse(helper.keep_tracker_current())
                self.systemd["tuning"] = "active"
            with self.subTest("the filter is somebody else's", tracker=tracker):
                with mock.patch.object(helper, "graph_kind", lambda: "other"):
                    self.assertFalse(helper.keep_tracker_current())
            with self.subTest("there is no calibration", tracker=tracker):
                with mock.patch.object(helper, "PROFILE", self.root / "none.json"):
                    self.assertFalse(helper.keep_tracker_current())
        self.assertEqual(self.asked, [])

    def test_a_start_time_that_cannot_be_read_restarts_nothing(self):
        self.changed = self.STARTED + 600.0
        for stamp in ("", "n/a", "Thu 2026-12-31 00:38:39 CET", "@", "@-5", "@1e9", "@" + "9" * 13):
            with self.subTest(stamp):
                self.systemd["ExecMainStartTimestamp"] = stamp
                self.assertFalse(helper.keep_tracker_current())
        self.assertEqual(self.asked, [])

    def test_a_systemd_that_does_not_answer_is_no_reason_to_fail_the_status(self):
        def hangs(args, **options):
            if options.get("check", True):
                raise subprocess.CalledProcessError(helper.TIMED_OUT, args)
            return subprocess.CompletedProcess(args, helper.TIMED_OUT, "", "")

        self.patch("run", hangs)
        self.assertFalse(helper.keep_tracker_current())

    def test_the_newest_of_the_plugins_python_files_counts(self):
        self.assertEqual(sorted(helper.PLUGIN_CODE), sorted(path.name for path in ROOT.glob("*.py")))
        self.assertIn(helper.LOUDNESS_TRACKER, helper.PLUGIN_CODE)
        patcher = mock.patch.object(helper, "plugin_code_changed_at", UNPATCHED_CODE_CHANGED_AT)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(helper.plugin_code_changed_at(), max(path.stat().st_mtime for path in ROOT.glob("*.py")))

    def test_the_status_looks_before_it_answers(self):
        order = []
        self.patch("keep_tracker_current", lambda: order.append("tracker"))
        self.patch("status_payload", lambda: order.append("status") or {})
        with mock.patch.object(sys, "argv", ["speaker-calibrate.py", "status-json"]), \
             contextlib.redirect_stdout(io.StringIO()):
            helper.main()
        self.assertEqual(order, ["tracker", "status"])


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

    def test_no_way_back_is_offered_while_headphones_play(self):
        # It would be refused: there are no speakers to go back to.
        offers = [" && ".join(block["visible"] for block in self.blocks_around(number) if "visible" in block)
                  for number, line in enumerate(self.lines) if "service.useCalibratedOutput()" in line]
        self.assertTrue(offers)
        for shown in offers:
            self.assertIn("service.status.speakersAway !== true", shown)

    def test_the_panel_has_no_sentence_about_volumes(self):
        text = "\n".join(self.lines)
        self.assertNotIn("outputWarning", text)
        self.assertNotIn("outputFixable", text)

    def test_what_is_typed_into_the_panel_has_a_length(self):
        fields = [number for number, line in enumerate(self.lines)
                  if line.strip().endswith("{") and line.strip().split(".")[-1].split()[0]
                  in ("TextField", "TextInput", "TextEdit", "TextArea")]
        self.assertTrue(fields)
        for number in fields:
            block = self.blocks_around(number + 1)[0]
            self.assertRegex(block.get("maximumLength", ""), r"^\s*[1-9][0-9]{0,3}\s*$", self.lines[number].strip())

    def test_what_the_helper_says_is_read_in_chunks_with_a_limit(self):
        # A reader that splits lines itself holds a whole line before any
        # limit applies to it; both streams are split here, after the limit.
        service = (ROOT / "Service.qml").read_text()
        markers = re.findall(r"splitMarker:\s*(\S+)", service)
        self.assertEqual(markers, ['""', '""'])
        self.assertEqual(len(re.findall(r"\bSplitParser\s*\{", service)), 2)
        self.assertNotIn("StdioCollector", service)
        for stream, reader in (("stdout", "_collect(chunk, false)"), ("stderr", "_collectError(chunk)")):
            self.assertRegex(service, rf"{stream}: SplitParser \{{\s*splitMarker: \"\"\s*"
                                      rf"onRead: function \(chunk\) \{{ root\.{re.escape(reader)} \}}")



class ServiceSourceTests(unittest.TestCase):
    """What the panel does with a command that has ended, as no test here can run it."""

    def setUp(self):
        self.source = (ROOT / "Service.qml").read_text()
        start = self.source.index("    onExited: function(exitCode) {")
        self.exited = self.source[start:self.source.index("\n    }\n", start)]

    def test_the_status_is_asked_for_whatever_the_two_reads_before_it_gave(self):
        # The status is what keeps the volume follower on the installed version.
        chain = self.source[self.source.index("  function _continueStartup(ended) {"):]
        chain = chain[:chain.index("\n  }\n")]
        self.assertIn('if (ended === "cache") Qt.callLater(root.refresh)', chain)
        self.assertIn('else if (ended === "devices") Qt.callLater(root.refreshStatus)', chain)
        # Too much output, a failure, an answer that cannot be read.
        self.assertEqual(self.exited.count("root._continueStartup(ended)"), 3)
        for ending in ("if (root._overflowed) {", "if (shown) root.error = err || raw", "} catch (exception) {"):
            after = self.exited[self.exited.index(ending):]
            self.assertLess(after.index("root._continueStartup(ended)"), after.index("return"), ending)

    def test_a_failure_of_the_last_known_state_is_not_put_on_the_screen(self):
        self.assertIn('var shown = ended !== "cache"', self.exited)
        self.assertEqual(self.exited.count("root.error = "), self.exited.count("if (shown) root.error = ") + 1,
                         "only the failure that comes with an offer is shown without asking")

    def test_the_timer_that_ends_a_run_does_not_outlive_it(self):
        # Left running, it would end the next run in its place.
        finished = self.exited.index("root._finishError()")
        self.assertLess(finished, self.exited.index("killTimer.stop()"), "the last line can still start it")
        self.assertLess(self.exited.index("killTimer.stop()"), self.exited.index("var raw"))
        start = self.source[self.source.index("  function start(operation, arguments) {"):]
        self.assertIn("killTimer.stop()", start[:start.index("process.running = true")])


if __name__ == "__main__":
    unittest.main()
