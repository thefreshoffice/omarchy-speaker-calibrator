#!/usr/bin/env python3

import importlib.util
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox  # noqa: E402,F401  (keeps every test off this machine's calibrator)
sys.dont_write_bytecode = True

SPEC = importlib.util.spec_from_file_location(
    "speaker_calibrate_gain", Path(__file__).resolve().parents[1] / "speaker-calibrate.py"
)
speaker_calibrate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(speaker_calibrate)

MIC = "alsa_input.pci-0000_00_1f.3.analog-stereo"
SINK = "alsa_output.pci-0000_00_1f.3.analog-stereo"


class FakePipeWire:
    """pactl as the helper sees it: one source whose volume can be read and set."""

    def __init__(self, values=(65536, 65536), fail=False):
        self.values = list(values)
        self.base = None                # where the hardware adds no gain, when it says so
        self.fail = fail
        self.present = True             # False once the microphone is pulled out
        self.calls = []

    def pactl_json(self, kind):
        if kind != "sources" or not self.present:
            return []
        return [{"name": MIC, "mute": False, "base_volume": {"value": self.base} if self.base else None,
                 "volume": {f"ch{index}": {"value": value} for index, value in enumerate(self.values)}}]

    def run(self, args, *, check=True, capture=False):
        self.calls.append(args)
        if args[:2] == ["pactl", "set-source-volume"] and not self.present:
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="")
        if args[:2] == ["pactl", "set-source-volume"] and not self.fail:
            if args[3].endswith("dB"):
                factor = 10 ** (float(args[3][:-2]) / 60.0)      # PipeWire's cubic volume
                self.values = [max(1, round(value * factor)) for value in self.values]
            else:
                self.values = [int(value) for value in args[3:]]
        return subprocess.CompletedProcess(args, 1 if self.fail else 0, stdout="", stderr="")


class GainTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        data = Path(self.folder.name) / "data"
        data.mkdir(mode=0o700)
        self.pipewire = FakePipeWire()
        for name, value in (("DATA", data), ("MIC_GAIN_STATE", data / "microphone-volume-restore.json"),
                            ("OWED_VOLUME_STATE", data / "volume-restore-owed.json")):
            patch = mock.patch.object(speaker_calibrate, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        for name, value in (("pactl_json", self.pipewire.pactl_json), ("run", self.pipewire.run)):
            patch = mock.patch.object(speaker_calibrate, name, side_effect=value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(speaker_calibrate.time, "sleep")
        patch.start()
        self.addCleanup(patch.stop)


class MicrophoneGainTests(GainTestCase):
    def test_lowered_in_steps_and_put_back_exactly(self):
        self.pipewire.values = [65536, 52000]
        with speaker_calibrate.microphone_gain_managed(MIC) as gain:
            self.assertTrue(gain.lower("background-too-loud"))
            self.assertTrue(gain.lower("clipped-at-a-quiet-level"))
            self.assertEqual(gain.lowered_db, 24)
            self.assertLess(self.pipewire.values[0], 65536)
            record = json.loads(speaker_calibrate.MIC_GAIN_STATE.read_text())
            self.assertEqual(record["values"], [65536, 52000])
            self.assertEqual(record["microphone"], MIC)
        self.assertEqual(self.pipewire.values, [65536, 52000])
        self.assertFalse(speaker_calibrate.MIC_GAIN_STATE.exists())

    def test_never_more_than_three_steps(self):
        with speaker_calibrate.microphone_gain_managed(MIC) as gain:
            self.assertEqual([gain.lower("x") for _ in range(5)], [True, True, True, False, False])
            self.assertEqual(gain.lowered_db, 36)

    def test_a_failing_measurement_still_puts_it_back(self):
        with self.assertRaises(ValueError):
            with speaker_calibrate.microphone_gain_managed(MIC) as gain:
                gain.lower("background-too-loud")
                raise ValueError("the recorder died")
        self.assertEqual(self.pipewire.values, [65536, 65536])

    def test_untouched_means_nothing_written_and_nothing_set(self):
        with speaker_calibrate.microphone_gain_managed(MIC):
            pass
        self.assertEqual(self.pipewire.calls, [])
        self.assertFalse(speaker_calibrate.MIC_GAIN_STATE.exists())

    def test_a_volume_that_cannot_be_read_or_set_is_left_alone(self):
        with speaker_calibrate.microphone_gain_managed("alsa_input.usb-gone") as gain:
            self.assertFalse(gain.lower("x"))
        self.pipewire.fail = True
        with speaker_calibrate.microphone_gain_managed(MIC) as gain:
            self.assertFalse(gain.lower("x"))
            self.assertEqual(gain.lowered_db, 0)

    def quiet_microphone(self, tone_at_base, *, noise=0.0, prominence=20.0):
        """Probes as a microphone at the current input volume records them."""
        played = []

        def probe(level):
            gain = 60.0 * math.log10(self.pipewire.values[0] / self.pipewire.base)
            played.append((level, round(gain)))
            tone = tone_at_base + level + 24.0 + gain
            return {"tonal_peak_dbfs": tone, "peak_dbfs": tone + noise, "prominence_db": prominence,
                    "clipped_samples": 0, "background_rms_dbfs": -70.0}
        return probe, played

    def raised(self, tone_at_base, **options):
        from calibration_dsp import LevelSearchPolicy
        probe, played = self.quiet_microphone(tone_at_base, **options)
        with mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True), \
             speaker_calibrate.microphone_gain_managed(MIC) as gain:
            speaker_calibrate.raise_microphone_first(gain, probe, -24.0)
            return gain, played, list(self.pipewire.values)

    def test_it_starts_where_the_hardware_adds_nothing_whatever_it_was_left_at(self):
        self.pipewire.base = 13076                      # a laptop whose 100% is +42 dB
        for before in ([65536, 65536], [30000, 22000], [13076, 13076]):
            self.pipewire.values = list(before)
            with speaker_calibrate.microphone_gain_managed(MIC) as gain:
                self.assertEqual(self.pipewire.values, [13076, 13076])
                self.assertEqual((gain.gain_db, gain.headroom_db), (0, 42))
            self.assertEqual(self.pipewire.values, before)

    def test_the_microphone_is_raised_as_far_as_it_needs_on_quiet_probes(self):
        self.pipewire.base = 13076
        gain, played, during = self.raised(-41.0)
        self.assertEqual(gain.gain_db, 22)              # -19 dBFS at the quiet level is -7 at the usual one
        self.assertEqual(played, [(-24.0, 0), (-24.0, 22)])     # listened to again, and nothing louder played
        self.assertEqual(during[0], during[1])
        self.assertEqual(self.pipewire.values, [65536, 65536])

    def test_a_weak_microphone_stops_at_its_own_maximum(self):
        self.pipewire.base = 35466                      # a USB microphone whose 100% is +16 dB
        gain, _, during = self.raised(-51.0)
        self.assertEqual((gain.gain_db, gain.headroom_db), (16, 16))
        self.assertEqual(during, [65536, 65536])        # never past what the hardware has

    def test_the_gain_is_aimed_with_the_peak_the_level_search_steers_on(self):
        # The end of a sweep stands well above the rest of it, in every probe,
        # and it is that peak the search then puts on its target.
        self.pipewire.base = 13076
        gain, played, _ = self.raised(-41.0, noise=13.0)
        self.assertEqual(gain.gain_db, 9)               # -41 + 13 + 9 is -19
        self.assertEqual(played, [(-24.0, 0), (-24.0, 9)])

    def test_the_same_recording_gives_the_same_gain_whether_its_peaks_count_as_tone_or_not(self):
        # Measured on a Slimbook: +20 dB for a calibration and +33 dB for the
        # check straight after it, on first probes that peaked at the same -39.3 dBFS.
        self.pipewire.base = 13076
        found = []
        for peaks_are_tone in (True, False):
            def probe(level, peaks_are_tone=peaks_are_tone):
                added = 60.0 * math.log10(self.pipewire.values[0] / self.pipewire.base)
                peak = -39.3 + added
                return {"peak_dbfs": peak, "tonal_peak_dbfs": peak + (0.8 if peaks_are_tone else -12.2),
                        "tonal_blocks": 9, "prominence_db": 17.0, "clipped_samples": 0, "background_rms_dbfs": -60.0}
            from calibration_dsp import LevelSearchPolicy
            with mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True), \
                 speaker_calibrate.microphone_gain_managed(MIC) as gain:
                speaker_calibrate.raise_microphone_first(gain, probe, -24.0)
                found.append(gain.gain_db)
        self.assertLessEqual(abs(found[0] - found[1]), 1, found)
        self.assertEqual(found[1], 20)

    def test_a_knock_in_one_probe_is_put_right_by_the_next(self):
        self.pipewire.base = 13076
        knocks = iter([15.0])

        def probe(level):
            added = 60.0 * math.log10(self.pipewire.values[0] / self.pipewire.base)
            tone = -41.0 + added
            return {"tonal_peak_dbfs": tone, "peak_dbfs": tone + next(knocks, 0.0), "prominence_db": 20.0,
                    "clipped_samples": 0, "background_rms_dbfs": -70.0}
        from calibration_dsp import LevelSearchPolicy
        with mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True), \
             speaker_calibrate.microphone_gain_managed(MIC) as gain:
            speaker_calibrate.raise_microphone_first(gain, probe, -24.0)
            self.assertEqual(gain.gain_db, 22)

    def test_a_key_struck_during_the_first_probe_does_not_leave_the_gain_half_set(self):
        # Measured on a Slimbook: the first probe read -30.9 dBFS where five
        # earlier ones read -39 to -42, the gain went up 11 dB, and the second
        # probe read -28.3.  That is not a control that does nothing.
        self.pipewire.base = 13076
        keys = iter([8.4])

        def probe(level):
            added = 60.0 * math.log10(self.pipewire.values[0] / self.pipewire.base)
            peak = -39.3 + added
            return {"tonal_peak_dbfs": peak + 0.6, "peak_dbfs": peak + next(keys, 0.0), "tonal_blocks": 14,
                    "prominence_db": 18.0, "clipped_samples": 0, "background_rms_dbfs": -57.0}
        from calibration_dsp import LevelSearchPolicy
        with mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True), \
             speaker_calibrate.microphone_gain_managed(MIC) as gain:
            heard = speaker_calibrate.raise_microphone_first(gain, probe, -24.0)
            self.assertIn(gain.gain_db, (19, 20, 21))
            self.assertLess(abs(heard["peak_dbfs"] + 19.0), 1.5)

    def test_the_gain_is_set_to_within_a_decibel_and_a_half_of_its_aim(self):
        # The control of this one adds 0.8 dB for every decibel asked: the
        # first step lands 4.6 dB short, which used to be left to the speakers.
        self.pipewire.base = 13076

        def probe(level):
            added = 0.8 * 60.0 * math.log10(self.pipewire.values[0] / self.pipewire.base)
            tone = -41.0 + added
            return {"tonal_peak_dbfs": tone, "peak_dbfs": tone, "prominence_db": 20.0,
                    "clipped_samples": 0, "background_rms_dbfs": -70.0}
        from calibration_dsp import LevelSearchPolicy
        with mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True), \
             speaker_calibrate.microphone_gain_managed(MIC) as gain:
            heard = speaker_calibrate.raise_microphone_first(gain, probe, -24.0)
            self.assertIsNotNone(heard)
            self.assertLess(abs(heard["peak_dbfs"] + 19.0), 1.5)

    def test_a_gain_that_came_out_too_high_is_taken_back_once_and_left(self):
        self.pipewire.base = 13076
        asked = []

        def probe(level):
            added = 60.0 * math.log10(self.pipewire.values[0] / self.pipewire.base)
            asked.append(round(added))
            # The first step adds twice what it says.
            tone = -41.0 + (2.0 * added if len(asked) == 2 else added + 3.0 * (len(asked) > 2))
            return {"tonal_peak_dbfs": tone, "peak_dbfs": tone, "prominence_db": 20.0,
                    "clipped_samples": 0, "background_rms_dbfs": -70.0}
        from calibration_dsp import LevelSearchPolicy
        with mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True), \
             speaker_calibrate.microphone_gain_managed(MIC) as gain:
            self.assertIsNone(speaker_calibrate.raise_microphone_first(gain, probe, -24.0))
            self.assertEqual(len(asked), 2)             # no third probe after the step down
            self.assertLess(gain.gain_db, 22)

    def test_a_control_that_does_nothing_ends_the_search(self):
        self.pipewire.base = 13076
        played = []

        def probe(level):
            played.append(level)
            return {"tonal_peak_dbfs": -30.0, "peak_dbfs": -30.0, "prominence_db": 20.0,
                    "clipped_samples": 0, "background_rms_dbfs": -70.0}
        from calibration_dsp import LevelSearchPolicy
        with mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True), \
             speaker_calibrate.microphone_gain_managed(MIC) as gain:
            speaker_calibrate.raise_microphone_first(gain, probe, -24.0)
        self.assertEqual(len(played), 3)                # asked twice, ignored twice

    def test_an_unheard_tone_raises_in_steps_and_ends(self):
        self.pipewire.base = 13076
        gain, played, _ = self.raised(-90.0, prominence=1.0)
        self.assertEqual(gain.gain_db, 42)
        self.assertEqual([at for _, at in played], [0, 12, 24, 36, 42])

    def test_a_microphone_without_hardware_gain_gets_no_extra_probe(self):
        self.pipewire.base = 65536
        gain, played, _ = self.raised(-41.0)
        self.assertEqual((gain.gain_db, played), (0, []))

    def test_a_killed_run_is_repaired_by_the_next_start(self):
        self.pipewire.values = [16461, 16461]
        speaker_calibrate.MIC_GAIN_STATE.write_text(json.dumps(
            {"pid": 2 ** 22 + 4321, "microphone": MIC, "values": [65536, 65536]}))
        speaker_calibrate.MIC_GAIN_STATE.chmod(0o600)
        self.assertTrue(speaker_calibrate.restore_microphone_volume())
        self.assertEqual(self.pipewire.values, [65536, 65536])
        self.assertFalse(speaker_calibrate.MIC_GAIN_STATE.exists())

    def test_a_microphone_pulled_out_says_so_and_gets_its_level_back_when_it_returns(self):
        self.pipewire.values = [9000, 9000]
        with self.assertRaisesRegex(ValueError, "microphone was disconnected"):
            with speaker_calibrate.microphone_gain_managed(MIC):
                self.pipewire.present = False
        # It comes back at the level the measurement left it at, not the user's.
        owed = speaker_calibrate.OWED_VOLUME_STATE
        self.assertFalse(speaker_calibrate.MIC_GAIN_STATE.exists())
        self.assertEqual(json.loads(owed.read_text())["sources"][MIC]["values"], [9000, 9000])
        speaker_calibrate.restore_owed_volumes()                 # still out
        self.assertTrue(owed.exists())
        self.pipewire.present, self.pipewire.values = True, [65536, 65536]
        speaker_calibrate.restore_owed_volumes()
        self.assertEqual(self.pipewire.values, [9000, 9000])
        self.assertFalse(owed.exists())

    def test_a_microphone_that_returns_and_was_set_by_hand_is_left_alone(self):
        self.pipewire.values = [9000, 9000]
        with self.assertRaisesRegex(ValueError, "microphone was disconnected"):
            with speaker_calibrate.microphone_gain_managed(MIC) as gain:
                gain.lower("background-too-loud")
                left = list(self.pipewire.values)
                self.pipewire.present = False
        owed = json.loads(speaker_calibrate.OWED_VOLUME_STATE.read_text())["sources"][MIC]
        self.assertEqual([owed["left"]] * 2, left)               # where the measurement had it
        self.pipewire.present, self.pipewire.values = True, [20000, 20000]
        speaker_calibrate.restore_owed_volumes()
        self.assertEqual(self.pipewire.values, [20000, 20000])
        self.assertFalse(speaker_calibrate.OWED_VOLUME_STATE.exists())

    def test_a_microphone_pulled_out_during_the_level_search_says_so_too(self):
        # Silence there reads as a cable to check or another microphone to try.
        with self.assertRaisesRegex(ValueError, "microphone was disconnected") as caught:
            with speaker_calibrate.microphone_gain_managed(MIC):
                self.pipewire.present = False
                raise speaker_calibrate.NoSignal("The microphone did not pick up the level probe.")
        self.assertNotIsInstance(caught.exception, speaker_calibrate.NoSignal)
        with self.assertRaisesRegex(speaker_calibrate.NoSignal, "did not pick up"):
            with speaker_calibrate.microphone_gain_managed(MIC):
                raise speaker_calibrate.NoSignal("The microphone did not pick up the level probe.")

    def test_a_level_that_would_not_go_back_stays_owed(self):
        speaker_calibrate.owe_volume("sources", MIC, [9000, 9000])
        self.pipewire.fail = True
        speaker_calibrate.restore_owed_volumes()
        self.assertEqual(list(json.loads(speaker_calibrate.OWED_VOLUME_STATE.read_text())["sources"]), [MIC])
        self.pipewire.fail = False
        speaker_calibrate.restore_owed_volumes()
        self.assertEqual(self.pipewire.values, [9000, 9000])
        self.assertFalse(speaker_calibrate.OWED_VOLUME_STATE.exists())

    def test_what_a_measurement_adds_while_another_helper_gives_back_is_kept(self):
        # A status poll gives this microphone its level back; a measurement that
        # ends while it asks the sound server writes down what it owes to speakers.
        speakers = "alsa_output.usb-Generic_USB_Speakers-00.analog-stereo"
        speaker_calibrate.owe_volume("sources", MIC, [9000, 9000])
        answer = self.pipewire.run

        def meanwhile(args, **options):
            if args[:2] == ["pactl", "set-source-volume"]:
                speaker_calibrate.owe_volume("sinks", speakers, [20000, 20000])
            return answer(args, **options)
        with mock.patch.object(speaker_calibrate, "run", side_effect=meanwhile):
            speaker_calibrate.restore_owed_volumes()
        self.assertEqual(self.pipewire.values, [9000, 9000])
        self.assertEqual(json.loads(speaker_calibrate.OWED_VOLUME_STATE.read_text()),
                         {"sinks": {speakers: {"values": [20000, 20000], "since": mock.ANY}}})

    def test_what_is_owed_to_one_microphone_survives_a_measurement_with_another(self):
        other = "alsa_input.usb-Generic_USB_Microphone-00.mono-fallback"
        speaker_calibrate.owe_volume("sources", other, [30000])
        self.pipewire.values = [9000, 9000]
        with speaker_calibrate.microphone_gain_managed(MIC):
            pass
        self.assertEqual(self.pipewire.values, [9000, 9000])
        self.assertEqual(list(json.loads(speaker_calibrate.OWED_VOLUME_STATE.read_text())["sources"]), [other])

    def test_what_is_owed_is_forgotten_after_a_week_and_read_with_suspicion(self):
        owed = speaker_calibrate.OWED_VOLUME_STATE
        now = speaker_calibrate.time.time()
        owed.write_text(json.dumps({"sources": {
            MIC: {"values": [9000, 9000], "since": now - 8 * 86400},
            "-rf": {"values": [9000], "since": now}, "x.y": {"values": ["-rf"], "since": now},
            "a.b": {"values": [10 ** 9], "since": now}, "c.d": {"values": [9000], "since": "soon"},
            "e.f": {"values": [9000], "since": 10 ** 400}, "g.h": {"values": [9000], "since": float("nan")},
            "i.j": {"values": [9000], "since": -now}, "k.l": {"values": [9000], "since": float("inf")}},
            "elsewhere": {MIC: {"values": [9000], "since": now}}}))
        owed.chmod(0o600)
        self.assertEqual(speaker_calibrate.owed_volumes(), {})
        speaker_calibrate.restore_owed_volumes()
        self.assertEqual([call for call in self.pipewire.calls if "set-source-volume" in call], [])
        self.assertFalse(owed.exists())

    def test_a_tone_that_was_not_found_does_not_raise_what_is_already_loud_enough(self):
        # No tonal block, and clicks that still stood out: the tone then reads
        # as -240 dBFS.  That is not 221 dB of gain missing, and with the
        # recording already at its aim it is not a step of 12 dB either: one
        # such step took a real check from -14 to -2.8 dBFS.
        self.pipewire.base = 13076
        steps = []

        def probe(level):
            steps.append(round(60.0 * math.log10(self.pipewire.values[0] / self.pipewire.base)))
            return {"tonal_peak_dbfs": -240.0, "tonal_blocks": 0, "peak_dbfs": -19.8, "prominence_db": 23.0,
                    "clipped_samples": 0, "background_rms_dbfs": -60.0}
        from calibration_dsp import LevelSearchPolicy
        with mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True), \
             speaker_calibrate.microphone_gain_managed(MIC) as gain:
            speaker_calibrate.raise_microphone_first(gain, probe, -24.0)
        self.assertEqual(steps, [0])

    def test_a_quiet_recording_without_a_tone_is_raised_by_what_its_peak_is_short(self):
        self.pipewire.base = 13076
        steps = []

        def probe(level):
            added = 60.0 * math.log10(self.pipewire.values[0] / self.pipewire.base)
            steps.append(round(added))
            return {"tonal_peak_dbfs": -240.0, "tonal_blocks": 0, "peak_dbfs": -30.0 + added, "prominence_db": 2.0,
                    "clipped_samples": 0, "background_rms_dbfs": -60.0}
        from calibration_dsp import LevelSearchPolicy
        with mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True), \
             speaker_calibrate.microphone_gain_managed(MIC) as gain:
            speaker_calibrate.raise_microphone_first(gain, probe, -24.0)
        self.assertEqual(steps, [0, 11])               # what its peak was short, and no more

    def test_a_failed_measurement_keeps_its_own_message_when_the_microphone_is_there(self):
        with self.assertRaisesRegex(ValueError, "too loud"):
            with speaker_calibrate.microphone_gain_managed(MIC):
                raise ValueError("Background sound is too loud.")

    def test_a_record_of_a_run_still_alive_is_left_to_it(self):
        speaker_calibrate.MIC_GAIN_STATE.write_text(json.dumps(
            {"pid": speaker_calibrate.os.getpid(), "microphone": MIC, "values": [65536]}))
        speaker_calibrate.MIC_GAIN_STATE.chmod(0o600)
        self.assertFalse(speaker_calibrate.restore_microphone_volume())
        self.assertEqual(self.pipewire.calls, [])

    def test_a_record_someone_else_wrote_is_read_with_suspicion(self):
        for state in ({"pid": 1, "microphone": 'x" } ] context.exec', "values": [65536]},
                      {"pid": 2 ** 22 + 1, "microphone": MIC, "values": [10 ** 9]},
                      {"pid": 2 ** 22 + 1, "microphone": MIC, "values": ["-rf"]},
                      {"pid": 2 ** 22 + 1, "microphone": "-rf", "values": [65536]}, [1, 2]):
            speaker_calibrate.MIC_GAIN_STATE.write_text(json.dumps(state))
            speaker_calibrate.MIC_GAIN_STATE.chmod(0o600)
            speaker_calibrate.restore_microphone_volume()
            self.assertEqual([call for call in self.pipewire.calls if "set-source-volume" in call], [], state)


def search(status, selected=-24.0, attempts=None):
    return {"status": status, "selected_level_dbfs": selected, "level_bounds_dbfs": [-36.0, -6.0],
            "attempts": attempts or [{"level_dbfs": selected, "peak_dbfs": -9.0, "prominence_db": 30.0,
                                      "clipped_samples": 0, "background_rms_dbfs": -48.0}]}


class SpeakerBaseTests(unittest.TestCase):
    """Every measurement starts from the same volume and gives the user's back."""

    def setUp(self):
        self.volumes = {SINK: [58982, 40000], "omarchy_speaker_tuning": [65536, 65536]}
        self.muted = False
        self.obeys = True
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.port = None
        self.playing = False
        self.listened = []
        self.turned = None              # what the user turns the volume to while the speakers are listened to
        self.lands = None               # where a control in steps ends up when asked for 100%
        self.enterContext(mock.patch.multiple(
            speaker_calibrate, DATA=data, SPEAKER_VOLUME_STATE=data / "speaker-volume-restore.json",
            OWED_VOLUME_STATE=data / "volume-restore-owed.json",
            pactl_json=self.sinks, run=self.run_command, load_dsp=lambda: None,
            refuse_playing_speakers=self.listen))
        self.enterContext(mock.patch.object(speaker_calibrate.time, "sleep"))
        self.state = speaker_calibrate.SPEAKER_VOLUME_STATE
        self.owed = speaker_calibrate.OWED_VOLUME_STATE

    def sinks(self, kind):
        return [{"name": name, "mute": self.muted, "active_port": self.port,
                 "volume": {str(i): {"value": v} for i, v in enumerate(values)}}
                for name, values in self.volumes.items()]

    def listen(self, names, remember=False):
        self.listened.append((list(names), [list(values) for values in self.volumes.values()]))
        if self.turned is not None:
            self.volumes[SINK] = list(self.turned)
        if self.playing:
            raise speaker_calibrate.SpeakersPlaying("Sound is playing through the speakers.")

    def run_command(self, args, **options):
        if args[:2] == ["pactl", "set-sink-volume"] and (args[2] not in self.volumes or self.obeys is None):
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="")     # pulled out, or no answer
        if args[:2] == ["pactl", "set-sink-volume"] and self.obeys:
            self.volumes[args[2]] = [self.lands if self.lands and int(value) == 65536 else int(value)
                                     for value in args[3:]]
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def base(self):
        return speaker_calibrate.speakers_at_base([SINK, "omarchy_speaker_tuning"])

    def test_base_level_and_balance_during_the_users_own_afterwards(self):
        with self.base():
            self.assertEqual(self.volumes[SINK], [65536, 65536])
            with self.base():                                    # a check wraps its own measurement
                pass
            self.assertEqual(self.volumes[SINK], [65536, 65536])
            self.assertEqual(json.loads(self.state.read_text())["sinks"], {SINK: [58982, 40000]})
        self.assertEqual(self.volumes[SINK], [58982, 40000])
        self.assertFalse(self.state.exists())

    def test_music_that_is_playing_never_gets_the_full_volume(self):
        self.playing = True
        with self.assertRaisesRegex(ValueError, "Sound is playing"):
            with self.base():
                self.fail("measured over music")
        # Listened to at the user's own volume, and only on the real speakers.
        self.assertEqual(self.listened, [([SINK], [[58982, 40000], [65536, 65536]])])
        self.assertEqual(self.volumes[SINK], [58982, 40000])
        self.assertFalse(self.state.exists())

    def test_nor_when_only_the_calibrated_output_in_front_of_them_is_turned_down(self):
        self.volumes = {SINK: [65536, 65536], "omarchy_speaker_tuning": [20000, 20000]}
        self.playing = True
        with self.assertRaisesRegex(ValueError, "Sound is playing"):
            with self.base():
                self.fail("measured over music")
        self.assertEqual(self.listened, [([SINK], [[65536, 65536], [20000, 20000]])])     # at the real speakers
        self.assertEqual(self.volumes["omarchy_speaker_tuning"], [20000, 20000])

    def test_a_volume_turned_while_the_speakers_were_listened_to_is_the_one_given_back(self):
        self.turned = [9830, 9830]
        with self.base():
            self.assertEqual(self.volumes[SINK], [65536, 65536])
            self.assertEqual(json.loads(self.state.read_text())["sinks"], {SINK: [9830, 9830]})
        self.assertEqual(self.volumes[SINK], [9830, 9830])

    def test_a_volume_turned_to_zero_meanwhile_is_not_opened_up(self):
        self.turned = [0, 0]
        with self.assertRaisesRegex(speaker_calibrate.DeviceSilenced, "zero"):
            with self.base():
                self.fail("measured on speakers that were turned off")
        self.assertEqual(self.volumes[SINK], [0, 0])
        self.assertFalse(self.state.exists())

    def test_a_check_around_its_measurement_gives_the_volume_back_on_a_control_in_steps(self):
        # Asked for 100%, this output lands half a decibel under it.  The inner
        # measurement took that for a volume of the user's, and wrote it over theirs.
        self.lands = 64290
        with self.base():
            with self.base():
                self.assertEqual(json.loads(self.state.read_text())["sinks"], {SINK: [58982, 40000]})
            self.assertEqual(self.volumes[SINK], [64290, 64290])         # still held for the outer one
        self.assertEqual(self.volumes[SINK], [58982, 40000])
        with self.base():                                                # and nothing is held after it
            self.assertEqual(self.volumes[SINK], [64290, 64290])
        self.assertEqual(self.volumes[SINK], [58982, 40000])

    def test_speakers_pulled_out_say_so_whatever_the_measurement_made_of_the_silence(self):
        with self.assertRaisesRegex(ValueError, "speakers were disconnected") as caught:
            with self.base():
                del self.volumes[SINK]
                raise speaker_calibrate.NoSignal("The microphone did not pick up the level probe.")
        self.assertNotIsInstance(caught.exception, speaker_calibrate.NoSignal)
        self.volumes[SINK] = [58982, 40000]
        with self.assertRaisesRegex(speaker_calibrate.NoSignal, "did not pick up"):
            with self.base():
                raise speaker_calibrate.NoSignal("The microphone did not pick up the level probe.")

    def test_headphones_that_are_in_never_get_the_full_volume(self):
        self.port = "analog-output-headphones"
        with self.assertRaisesRegex(ValueError, "headphones"):
            with self.base():
                self.fail("measured on headphones")
        self.assertEqual((self.volumes[SINK], self.listened), ([58982, 40000], []))

    def test_speakers_already_at_their_base_are_left_to_the_probe_s_own_check(self):
        self.volumes[SINK] = [65536, 65536]
        with self.base():
            pass
        self.assertEqual(self.listened, [])

    def test_a_failed_measurement_gives_the_volume_back(self):
        with self.assertRaisesRegex(ValueError, "too loud"):
            with self.base():
                raise ValueError("Background sound is too loud.")
        self.assertEqual(self.volumes[SINK], [58982, 40000])

    def test_mute_and_zero_are_never_opened_up(self):
        for muted, values in ((True, [58982, 58982]), (False, [0, 0])):
            self.muted, self.volumes[SINK] = muted, list(values)
            with self.assertRaises(speaker_calibrate.DeviceSilenced):
                with self.base():
                    self.fail("measured a silenced output")
            self.assertEqual(self.volumes[SINK], values)

    def test_a_volume_that_cannot_be_set_stops_before_a_sound(self):
        self.obeys = False
        with self.assertRaisesRegex(ValueError, "base volume"):
            with self.base():
                self.fail("measured at an unknown volume")

    def test_turning_the_volume_during_a_measurement_voids_it_and_is_respected(self):
        with self.assertRaisesRegex(ValueError, "changed during"):
            with self.base():
                self.volumes[SINK] = [20000, 20000]
        self.assertEqual(self.volumes[SINK], [20000, 20000])

    def unplugged_during_a_measurement(self):
        with self.assertRaisesRegex(ValueError, "speakers were disconnected"):
            with self.base():
                del self.volumes[SINK]
        self.assertFalse(self.state.exists())
        self.assertEqual(json.loads(self.owed.read_text())["sinks"][SINK]["values"], [58982, 40000])

    def test_speakers_pulled_out_get_their_volume_back_when_they_return(self):
        self.unplugged_during_a_measurement()
        speaker_calibrate.restore_owed_volumes()                 # still out
        self.assertTrue(self.owed.exists())
        self.volumes[SINK] = [65536, 65536]                      # back, as loud as the measurement left them
        speaker_calibrate.restore_owed_volumes()
        self.assertEqual(self.volumes[SINK], [58982, 40000])
        self.assertFalse(self.owed.exists())

    def test_what_is_still_owed_is_left_as_it_is_written(self):
        self.unplugged_during_a_measurement()
        written = self.owed.stat().st_ino
        speaker_calibrate.restore_owed_volumes()
        self.assertEqual(self.owed.stat().st_ino, written)

    def test_a_volume_that_would_not_go_back_is_owed_too(self):
        with self.base():
            self.obeys = None                                   # the sound server stops answering
        self.assertEqual(self.volumes[SINK], [65536, 65536])
        self.assertEqual(json.loads(self.owed.read_text())["sinks"][SINK]["values"], [58982, 40000])
        speaker_calibrate.restore_owed_volumes()                # and still does not
        self.assertEqual(list(json.loads(self.owed.read_text())["sinks"]), [SINK])
        self.obeys = True
        speaker_calibrate.restore_owed_volumes()
        self.assertEqual(self.volumes[SINK], [58982, 40000])
        self.assertFalse(self.owed.exists())

    def test_speakers_that_return_and_were_turned_by_hand_are_left_alone(self):
        self.unplugged_during_a_measurement()
        self.volumes[SINK] = [20000, 20000]
        speaker_calibrate.restore_owed_volumes()
        self.assertEqual(self.volumes[SINK], [20000, 20000])
        self.assertFalse(self.owed.exists())

    def test_what_is_owed_to_speakers_that_never_return_is_forgotten_after_a_week(self):
        self.unplugged_during_a_measurement()
        owed = json.loads(self.owed.read_text())
        owed["sinks"][SINK]["since"] -= 8 * 86400
        self.owed.write_text(json.dumps(owed))
        speaker_calibrate.restore_owed_volumes()
        self.assertFalse(self.owed.exists())

    def test_what_is_owed_survives_a_measurement_on_other_speakers(self):
        # The laptop's own speakers are measured while the USB ones are still out.
        usb = "alsa_output.usb-Generic_USB_Speakers-00.analog-stereo"
        speaker_calibrate.owe_volume("sinks", usb, [20000, 20000])
        with self.base():
            pass
        self.assertEqual(self.volumes[SINK], [58982, 40000])
        self.assertEqual(list(json.loads(self.owed.read_text())["sinks"]), [usb])

    def test_only_what_could_not_be_given_back_is_owed(self):
        self.volumes["omarchy_speaker_tuning"] = [30000, 30000]
        with self.assertRaisesRegex(ValueError, "speakers were disconnected"):
            with self.base():
                del self.volumes[SINK]
        self.assertEqual(self.volumes["omarchy_speaker_tuning"], [30000, 30000])
        self.assertEqual(list(json.loads(self.owed.read_text())["sinks"]), [SINK])

    def test_a_killed_run_is_repaired_and_a_strange_record_is_not_trusted(self):
        self.volumes[SINK] = [65536, 65536]
        for sinks, after in (({SINK: ["-rf"]}, 65536), ({"-rf": [1]}, 65536), ({SINK: [10 ** 9]}, 65536),
                             ({SINK: [30000, 30000]}, 30000)):
            self.state.write_text(json.dumps({"pid": 2 ** 22 + 4321, "sinks": sinks}))
            self.state.chmod(0o600)
            speaker_calibrate.restore_speaker_volume()
            self.assertEqual(self.volumes[SINK], [after, after])
            self.assertFalse(self.state.exists())


class PlaybackLevelTests(unittest.TestCase):
    """The probe tests the volume: what arrives must be what was asked for."""

    def probe(self, arrives_db, filters=None, asked=-20.0, volume=None):
        import numpy as np
        standing = {"volume": {"l": {"value": volume}, "r": {"value": volume}}} if volume else {}
        with (tempfile.TemporaryDirectory() as folder,
              mock.patch.multiple(
                  speaker_calibrate, create=True, np=np, DATA=Path(folder),
                  pactl_json=lambda kind: [dict(standing, name=SINK, index=4,
                                                sample_specification="s32le 2ch 48000Hz")],
                  channel_count=lambda item: 2, linked_smart_filters=lambda sinks: filters or {},
                  stop_recorder=lambda recorder: None,
                  read_pcm16_wave_channels=lambda path, rate: np.array([[0.0, 10 ** (arrives_db / 20)]])),
              mock.patch.object(speaker_calibrate.subprocess, "Popen") as recorder):
            with speaker_calibrate.playback_level_checked(SINK, asked):
                pass
            return recorder

    def test_the_level_asked_for_passes(self):
        recorder = self.probe(-20.2)
        self.assertIn("state.restore-props = false", " ".join(recorder.call_args.args[0]))

    def test_a_remembered_application_volume_is_caught(self):
        # pw-play had been left at 120 percent on a Slimbook: +4.64 dB.
        with self.assertRaisesRegex(ValueError, "4.6 dB too loud"):
            self.probe(-15.36)
        with self.assertRaisesRegex(ValueError, "6.0 dB too quiet"):
            self.probe(-26.0)

    def test_speakers_at_their_own_zero_below_100_percent_pass_on_either_kind_of_monitor(self):
        at_zero = 41350                                          # 12 dB under 100%, where the amplifier adds nothing
        self.probe(-20.1, volume=at_zero)                        # a monitor before the output's volume
        self.probe(-32.1, volume=at_zero)                        # and one that follows it
        with self.assertRaisesRegex(ValueError, "4.6 dB too loud"):
            self.probe(-15.36, volume=at_zero)
        with self.assertRaisesRegex(ValueError, "6.0 dB too quiet"):
            self.probe(-38.0, volume=at_zero)
        with self.assertRaisesRegex(ValueError, "6.0 dB too quiet"):
            self.probe(-26.0, volume=at_zero)

    def test_nothing_to_compare_does_not_block(self):
        self.probe(-200.0)
        self.assertFalse(self.probe(-10.0, filters={"4": "Speaker EQ"}).called)

    def test_sweeps_ignore_remembered_application_volumes(self):
        played = []
        with (mock.patch.object(speaker_calibrate, "run", side_effect=lambda args, **k: played.append(args)),
              mock.patch.object(speaker_calibrate, "pactl_json", return_value=[{"name": SINK}]),
              mock.patch.object(speaker_calibrate, "stop_recorder"),
              mock.patch.object(speaker_calibrate.time, "sleep"),
              mock.patch.object(speaker_calibrate.subprocess, "Popen") as recorder):
            speaker_calibrate.record_while_playing(SINK, MIC, 1, "sweep.wav", "out.wav", 0, 0)
        for command in (played[0], recorder.call_args.args[0]):
            self.assertIn("state.restore-props = false", " ".join(command))
        # A sweep stays on the output it is aimed at: not sent to the default when that
        # output is gone, not moved along with the default, not linked anew elsewhere.
        # The first alone ends every sweep aimed at the default output.
        self.assertEqual(played[0][0], "pw-play")
        for pin in ("node.dont-fallback = true", "node.dont-move = true", "node.dont-reconnect = true"):
            self.assertIn(pin, " ".join(played[0]))
            self.assertNotIn(pin, " ".join(recorder.call_args.args[0]))


class HotMicrophoneTests(unittest.TestCase):
    def test_what_points_at_too_much_gain(self):
        reason = speaker_calibrate.hot_microphone_reason
        for status in ("background-too-loud", "clipping-at-minimum-level", "limited-by-minimum-level"):
            self.assertEqual(reason(search(status), -12.0), status)
        clipped_then_quiet = search("converged", -32.6, [
            {"level_dbfs": -24.0, "clipped_samples": 125}, {"level_dbfs": -32.6, "clipped_samples": 0}])
        self.assertEqual(reason(clipped_then_quiet, -12.0), "clipped-at-a-quiet-level")

    def test_what_does_not(self):
        reason = speaker_calibrate.hot_microphone_reason
        for status in ("converged", "limited-by-maximum-level", "no-signal", "level-independent", "best-tested"):
            self.assertIsNone(reason(search(status, -12.0), -12.0), status)
        # One clipped probe on the way to a normal level is just the search working.
        normal = search("converged", -18.0, [{"level_dbfs": -12.0, "clipped_samples": 9},
                                             {"level_dbfs": -18.0, "clipped_samples": 0}])
        self.assertIsNone(reason(normal, -12.0))


class LevelSearchWithGainTests(GainTestCase):
    def find(self, outcomes, gain=True):
        results = iter(outcomes)
        with mock.patch.object(speaker_calibrate, "load_dsp"), \
             mock.patch.object(speaker_calibrate, "refuse_silenced_devices"), \
             mock.patch.object(speaker_calibrate, "refuse_playing_speakers"), \
             mock.patch.object(speaker_calibrate, "playing_applications", return_value=[]), \
             mock.patch.object(speaker_calibrate, "search_measurement_level",
                               side_effect=lambda *a, **k: dict(next(results)), create=True), \
             mock.patch.object(speaker_calibrate, "level_search_advice",
                               side_effect=lambda found: ([f"failed: {found['status']}"], []), create=True), \
             mock.patch.object(speaker_calibrate, "LEVEL_SEARCH_ABORT_STATUSES",
                               ("no-signal", "background-too-loud", "level-independent"), create=True), \
             mock.patch.object(speaker_calibrate, "linearity_probe_level", return_value=None, create=True), \
             mock.patch.object(speaker_calibrate, "level_linearity", return_value=None, create=True):
            with speaker_calibrate.microphone_gain_managed(MIC) as managed:
                found = speaker_calibrate.find_measurement_level(
                    SINK, MIC, "all", 2, gain=managed if gain else None)
                return found, list(self.pipewire.values)

    def weak(self):
        return search("limited-by-maximum-level", -6.0, [
            {"level_dbfs": -6.0, "peak_dbfs": -29.1, "prominence_db": 20, "clipped_samples": 0}])

    def test_every_search_starts_with_the_microphone_at_its_base_level(self):
        for before in ([56000, 42000], [13000, 13000], [90000, 90000], [65536, 65536]):
            self.pipewire.values = list(before)
            result, during = self.find([self.weak()])
            self.assertEqual(during, [65536, 65536])
            self.assertNotIn("microphone_gain_db", result)
            self.assertEqual(self.pipewire.values, before)       # and back afterwards
            self.assertFalse(speaker_calibrate.MIC_GAIN_STATE.exists())

    def louder_than_usual(self, peak=-10.7):
        return dict(search("limited-by-maximum-level", -6.0, [
            {"level_dbfs": -6.0, "peak_dbfs": peak, "prominence_db": 30, "clipped_samples": 0}]),
            target_peak_dbfs=-6.0)

    def at_the_usual_level(self):
        return dict(search("converged", -12.0, [
            {"level_dbfs": -12.0, "peak_dbfs": -7.0, "prominence_db": 30, "clipped_samples": 0}]),
            target_peak_dbfs=-6.0)

    def test_speakers_that_ended_louder_than_usual_send_a_microphone_with_gain_left_back_for_more(self):
        # The same Slimbook run: +11 dB of 42, the sweep at its loudest, three
        # times the bass distortion measured and no bass lift given.
        self.pipewire.base = 13076
        with mock.patch.object(speaker_calibrate, "raise_microphone_first", return_value=None):
            found, _ = self.find([self.louder_than_usual(), self.at_the_usual_level()])
        self.assertEqual((found["selected_level_dbfs"], found["status"]), (-12.0, "converged"))
        self.assertEqual(found["microphone_gain_db"], 10)       # -10.7 at -6 is -16.7 at -12, and -7 is asked

    def test_a_microphone_with_no_gain_left_keeps_the_louder_speakers(self):
        self.pipewire.base = 35466                              # +16 dB is all it has
        with mock.patch.object(speaker_calibrate, "raise_microphone_first", return_value=None):
            found, _ = self.find([self.louder_than_usual(-29.1), self.louder_than_usual(-13.1)])
        self.assertEqual((found["selected_level_dbfs"], found["status"]), (-6.0, "limited-by-maximum-level"))
        self.assertEqual((found["microphone_gain_db"], found["microphone_gain_at_maximum"]), (16, True))

    def test_a_search_that_failed_or_clipped_is_not_given_more_gain(self):
        self.pipewire.base = 13076
        clipped = dict(self.louder_than_usual(), attempts=[
            {"level_dbfs": -6.0, "peak_dbfs": -10.7, "prominence_db": 30, "clipped_samples": 4}])
        with mock.patch.object(speaker_calibrate, "raise_microphone_first", return_value=None):
            found, _ = self.find([clipped])
            self.assertEqual(found.get("microphone_gain_db", 0), 0)
            with self.assertRaises(ValueError):
                self.find([dict(self.louder_than_usual(), status="level-independent")])

    def test_a_failure_from_base_restores_both_channels(self):
        self.pipewire.values = [23000, 20000]
        with self.assertRaises(speaker_calibrate.NoSignal):
            self.find([search("no-signal")])
        self.assertEqual(self.pipewire.values, [23000, 20000])

    def test_weak_compressed_probe_stops_before_full_sweeps(self):
        weak = dict(self.weak(), linearity={"verdict": "compressed"})
        with (mock.patch.object(speaker_calibrate, "find_measurement_level", return_value=weak),
              mock.patch.object(speaker_calibrate, "record_while_playing") as recorder):
            with self.assertRaisesRegex(ValueError, "compressed"):
                speaker_calibrate._measure_at_found_level(SINK, MIC, 0, 1, None, None, None, None, None)
            recorder.assert_not_called()
        speaker_calibrate.check_probe_quality(dict(weak, linearity={"verdict": "linear"}))

    def test_retry_uses_the_two_clean_levels_seen_on_framework_12(self):
        from calibration_dsp import LevelSearchPolicy, level_linearity
        weak = dict(self.weak(), linearity={"verdict": "compressed"})
        probes = {-12: (-45.94, 13.39), -6: (-40.16, 18.95)}
        def probe(level):
            rms, prominence = probes[level]
            return dict(loud_rms_dbfs=rms, prominence_db=prominence, clipped_samples=0,
                        peak_dbfs=rms+10, background_rms_dbfs=-55)
        with (mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True),
              mock.patch.object(speaker_calibrate, "level_linearity", level_linearity, create=True)):
            speaker_calibrate.confirm_weak_probe(weak, probe)
            self.assertEqual(weak["linearity"]["verdict"], "linear")
            self.assertEqual(weak["initial_linearity"]["verdict"], "compressed")
            speaker_calibrate.check_probe_quality(weak)
            weak["linearity"] = weak.pop("initial_linearity")
            speaker_calibrate.confirm_weak_probe(weak, lambda level: dict(probe(level), clipped_samples=3))
            with self.assertRaisesRegex(ValueError, "compressed"):
                speaker_calibrate.check_probe_quality(weak)

    def test_retry_runs_when_the_chosen_level_was_never_played_exactly(self):
        # Seen on a Slimbook Executive 14: a noisy first probe read as
        # compression, and the search settled 0.36 dB away from its last probe.
        from calibration_dsp import LevelSearchPolicy, level_linearity

        def settled():
            return dict(search("converged", -20.88, [
                {"level_dbfs": -24.0, "peak_dbfs": -9.5, "loud_rms_dbfs": -23.6,
                 "prominence_db": 10.6, "clipped_samples": 0},
                {"level_dbfs": -20.52, "peak_dbfs": -5.6, "loud_rms_dbfs": -28.5,
                 "prominence_db": 19.9, "clipped_samples": 0}]),
                linearity={"verdict": "compressed"}, level_bounds_dbfs=[-36.0, -6.0])

        for slope, verdict in ((1.0, "linear"), (0.3, "compressed")):
            played = []

            def probe(level):
                played.append(round(level, 2))
                rms = -24.0 + slope * (level + 20.52)
                return dict(loud_rms_dbfs=rms, prominence_db=20, clipped_samples=0,
                            peak_dbfs=rms + 10, background_rms_dbfs=-40)
            found = settled()
            with (mock.patch.object(speaker_calibrate, "LevelSearchPolicy", LevelSearchPolicy, create=True),
                  mock.patch.object(speaker_calibrate, "level_linearity", level_linearity, create=True)):
                speaker_calibrate.confirm_weak_probe(found, probe)
            self.assertEqual(played, [-26.52, -20.52])      # never louder than already played
            self.assertEqual(found["linearity"]["verdict"], verdict)

    def test_a_hot_microphone_is_turned_down_until_the_search_settles(self):
        found, during = self.find([search("background-too-loud"), search("converged", -32.0, [
            {"level_dbfs": -24.0, "clipped_samples": 40, "prominence_db": 20.0},
            {"level_dbfs": -32.0, "clipped_samples": 0, "prominence_db": 14.0}]),
            search("limited-by-maximum-level", -6.0)])
        self.assertEqual(found["status"], "limited-by-maximum-level")
        self.assertEqual(found["microphone_gain_db"], -24)
        self.assertEqual(found["microphone_gain_reasons"], ["background-too-loud", "clipped-at-a-quiet-level"])
        self.assertLess(during[0], 65536)
        self.assertEqual(self.pipewire.values, [65536, 65536])          # and back afterwards

    def test_a_search_that_is_fine_touches_nothing(self):
        found, during = self.find([search("converged", -14.0)])
        self.assertNotIn("microphone_gain_db", found)
        self.assertEqual(self.pipewire.calls, [])

    def test_a_room_that_really_is_loud_still_fails_as_one(self):
        # Turned down, the background passes the gate on paper, but the probe
        # barely stands out: it was the room, and the first answer stands.
        quiet_on_paper = search("converged", -6.0, [{"level_dbfs": -6.0, "clipped_samples": 0,
                                                     "prominence_db": 7.0, "peak_dbfs": -20.0}])
        with self.assertRaisesRegex(ValueError, "background-too-loud"):
            self.find([search("background-too-loud"), quiet_on_paper])
        self.assertEqual(self.pipewire.values, [65536, 65536])

    def test_a_room_so_loud_that_the_probe_is_lost_in_it_fails_as_a_loud_room(self):
        # Not as speakers to unmute, and not as a reason to try another microphone.
        with self.assertRaisesRegex(ValueError, "background-too-loud") as caught:
            self.find([search("background-too-loud"), search("no-signal", -6.0)])
        self.assertNotIsInstance(caught.exception, speaker_calibrate.NoSignal)
        self.assertEqual(self.pipewire.values, [65536, 65536])

    def test_silence_is_not_a_reason_to_turn_the_microphone_down(self):
        with self.assertRaises(speaker_calibrate.NoSignal):
            self.find([search("no-signal")])
        self.assertEqual(self.pipewire.calls, [])

    def test_without_a_gain_handle_the_search_is_what_it_was(self):
        with self.assertRaisesRegex(ValueError, "background-too-loud"):
            self.find([search("background-too-loud")], gain=False)
        self.assertEqual(self.pipewire.calls, [])


class ResultTests(unittest.TestCase):
    def attach(self, level_search):
        measurement = {"quality": {"accepted": True, "verdict": "pass", "warnings": [], "guidance": []}}
        advice = (["The level search stopped at the loudest allowed sweep level."],
                  ["Raise the speaker hardware volume or the microphone input gain, then measure again."])
        with mock.patch.object(speaker_calibrate, "level_search_advice", return_value=advice, create=True):
            speaker_calibrate.attach_level_search(measurement, level_search)
        return measurement["quality"]

    def test_it_says_that_it_lowered_the_level_and_does_not_advise_raising_it(self):
        quality = self.attach(dict(search("limited-by-maximum-level", -6.0), microphone_gain_db=-24))
        self.assertEqual(quality["warnings"], [])
        self.assertEqual(len(quality["guidance"]), 1)
        self.assertIn("lowered by 24 dB for this measurement and put back afterwards", quality["guidance"][0])
        self.assertEqual(quality["verdict"], "pass")

    def test_a_signal_that_is_still_weak_keeps_its_advice(self):
        weak = search("limited-by-maximum-level", -6.0, [{"level_dbfs": -6.0, "peak_dbfs": -31.0}])
        quality = self.attach(dict(weak, microphone_gain_db=-12))
        self.assertEqual(len(quality["warnings"]), 1)
        self.assertEqual(len(quality["guidance"]), 2)

    def test_at_its_maximum_the_advice_is_to_move_it_closer(self):
        weak = search("limited-by-maximum-level", -6.0, [{"level_dbfs": -6.0, "peak_dbfs": -17.0}])
        quality = self.attach(dict(weak, microphone_gain_db=16, microphone_gain_at_maximum=True))
        self.assertEqual(len(quality["warnings"]), 1)
        self.assertEqual(len(quality["guidance"]), 1)
        self.assertIn("closer", quality["guidance"][0])

    def test_an_untouched_microphone_gets_no_such_line(self):
        quality = self.attach(search("limited-by-maximum-level", -6.0))
        self.assertFalse(any("lowered" in line for line in quality["guidance"]))


class PanelTests(unittest.TestCase):
    def test_a_failure_is_said_where_the_button_is(self):
        source = (Path(speaker_calibrate.__file__).parent / "Panel.qml").read_text()
        button = source.index('"Calibrate again"')
        said = source.index('text: service.error !== "" ? service.error', button)
        self.assertLess(said - button, 3000)
        self.assertEqual(source.count('visible: service.error !== ""'), 2)   # header text, and the offer

    def test_the_recorder_does_not_talk_into_the_helper_s_messages(self):
        helper = Path(speaker_calibrate.__file__).read_text()
        start = helper.index("def record_while_playing(")
        body = helper[start:helper.index("\ndef ", start)]
        for stream in ("stdout=subprocess.DEVNULL", "stderr=subprocess.DEVNULL"):
            self.assertIn(stream, body)


if __name__ == "__main__":
    unittest.main()
