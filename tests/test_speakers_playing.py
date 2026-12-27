#!/usr/bin/env python3

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox  # noqa: E402,F401  (keeps every test off this machine's calibrator)
sys.dont_write_bytecode = True

SPEC = importlib.util.spec_from_file_location(
    "speaker_calibrate_playing", Path(__file__).resolve().parents[1] / "speaker-calibrate.py"
)
speaker_calibrate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(speaker_calibrate)

SPEAKERS = "alsa_output.pci-0000_00_1f.3.analog-stereo"
SILENCE = [-180.0] * 18


class HeadphonePortTests(unittest.TestCase):
    def check(self, sink, target=SPEAKERS):
        with mock.patch.object(speaker_calibrate, "pactl_json",
                               side_effect=lambda kind: [sink] if kind == "sinks" else []):
            speaker_calibrate.refuse_silenced_devices([target, SPEAKERS], "mic")

    def test_headphones_on_the_speaker_sink_stop_the_first_probe(self):
        sink = {"name": SPEAKERS, "active_port": "analog-output-headphones"}
        with mock.patch.object(speaker_calibrate, "pactl_json", return_value=[sink]), \
             mock.patch.object(speaker_calibrate, "load_dsp", side_effect=AssertionError("probe started")):
            with self.assertRaisesRegex(ValueError, "headphones"):
                speaker_calibrate.find_measurement_level(SPEAKERS, "mic", 0, 1)

    def test_only_the_active_port_of_the_selected_output_counts(self):
        sink = {"name": SPEAKERS, "ports": [{"name": "[Out] Headphones", "type": "Headphones"}]}
        for active in ("analog-output-speaker", "unknown", None):
            self.check(dict(sink, active_port=active))
        self.check(dict(sink, name="other", active_port="[Out] Headphones"))
        with self.assertRaisesRegex(ValueError, "headphones"):
            self.check(dict(sink, active_port="analog-output-headphones-2"))
        with self.assertRaisesRegex(ValueError, "headphones"):
            self.check(dict(sink, active_port="[Out] Headphones"), speaker_calibrate.VIRTUAL_SINK)

    def test_verification_rechecks_the_physical_sink_before_the_full_sweep(self):
        sink = {"name": SPEAKERS, "active_port": "analog-output-headphones"}
        with mock.patch.object(speaker_calibrate, "find_measurement_level",
                               return_value={"selected_level_dbfs": -24, "status": "converged",
                                             "attempts": [{"peak_dbfs": -6.0}]}), \
             mock.patch.object(speaker_calibrate, "parse_mic_calibration", create=True), \
             mock.patch.object(speaker_calibrate, "SweepSpec", create=True), \
             mock.patch.object(speaker_calibrate, "build_measurement_signal", return_value=([], []), create=True), \
             mock.patch.object(speaker_calibrate, "write_pcm16_wave", create=True), \
             mock.patch.object(speaker_calibrate, "pactl_json", return_value=[sink]), \
             mock.patch.object(speaker_calibrate.subprocess, "Popen"), \
             mock.patch.object(speaker_calibrate.time, "sleep"), \
             mock.patch.object(speaker_calibrate, "run", side_effect=AssertionError("playback started")):
            with self.assertRaisesRegex(ValueError, "headphones"):
                speaker_calibrate._measure_at_found_level(
                    speaker_calibrate.VIRTUAL_SINK, "mic", 0, 2, None, SPEAKERS, None, None, None)

    def test_switching_ports_after_preflight_stops_playback_and_closes_the_recorder(self):
        sink = {"name": SPEAKERS, "active_port": "analog-output-speaker"}
        self.check(sink)
        sink["active_port"] = "analog-output-headphones"
        with mock.patch.object(speaker_calibrate, "pactl_json", return_value=[sink]), \
             mock.patch.object(speaker_calibrate.subprocess, "Popen") as recorder, \
             mock.patch.object(speaker_calibrate, "stop_recorder") as stop, \
             mock.patch.object(speaker_calibrate, "run") as play:
            with self.assertRaisesRegex(ValueError, "headphones"):
                speaker_calibrate.record_while_playing(
                    SPEAKERS, "mic", 2, "p.wav", "r.wav", 0, 0)
        play.assert_not_called()
        stop.assert_called_once_with(recorder.return_value)


class SpeakersPlayingTests(unittest.TestCase):
    def refuse(self, levels, sinks=(SPEAKERS,), streams=()):
        with mock.patch.object(speaker_calibrate, "speakers_output_levels", return_value=levels) as listened, \
             mock.patch.object(speaker_calibrate, "playing_applications", return_value=list(streams)):
            speaker_calibrate.refuse_playing_speakers(list(sinks))
        return listened

    def test_exact_silence_passes(self):
        self.refuse(SILENCE)

    def test_quiet_music_is_heard_long_before_a_microphone_would_notice(self):
        with self.assertRaisesRegex(speaker_calibrate.SpeakersPlaying, r"up to -43 dBFS at their output"):
            self.refuse([-43.0, -47.0, -52.0] * 6)

    def test_music_with_pauses_in_it_still_counts(self):
        with self.assertRaises(speaker_calibrate.SpeakersPlaying):
            self.refuse([-180.0] * 12 + [-30.0] * 6)

    def test_one_stray_block_is_not_music(self):
        # A notification's tail, or the monitor's own start, in a second of silence.
        self.refuse([-180.0] * 17 + [-40.0])

    def test_what_cannot_be_heard_does_not_block_a_measurement(self):
        self.refuse(None)
        self.refuse([])

    def test_the_message_says_open_not_playing(self):
        with self.assertRaises(speaker_calibrate.SpeakersPlaying) as caught:
            self.refuse([-30.0] * 18, streams=["cliamp", "Spotify"])
        self.assertIn("Audio streams open right now: cliamp, Spotify.", str(caught.exception))
        self.assertIn("nothing was measured", str(caught.exception))

    def test_each_sink_is_listened_to_once_and_missing_ones_are_skipped(self):
        listened = self.refuse(SILENCE, sinks=(SPEAKERS, None, SPEAKERS, ""))
        listened.assert_called_once_with(SPEAKERS)

    def test_the_level_search_listens_to_the_real_speakers_before_the_first_probe(self):
        order = []
        with mock.patch.object(speaker_calibrate, "refuse_silenced_devices",
                               side_effect=lambda *a: order.append("silenced")), \
             mock.patch.object(speaker_calibrate, "load_dsp"), \
             mock.patch.object(speaker_calibrate, "refuse_playing_speakers",
                               side_effect=speaker_calibrate.SpeakersPlaying("music")) as refused, \
             mock.patch.object(speaker_calibrate, "search_measurement_level", create=True) as searched:
            with self.assertRaises(speaker_calibrate.SpeakersPlaying):
                speaker_calibrate.find_measurement_level(
                    "omarchy_speaker_tuning", "alsa_input.usb-mic", 0, 1, level_sink=SPEAKERS)
        refused.assert_called_once_with([SPEAKERS])          # not the calibrated sink in front of them
        searched.assert_not_called()
        self.assertEqual(order, ["silenced"])

    def test_it_is_an_ordinary_measurement_failure_for_everything_above_it(self):
        self.assertTrue(issubclass(speaker_calibrate.SpeakersPlaying, ValueError))
        self.assertFalse(issubclass(speaker_calibrate.SpeakersPlaying, speaker_calibrate.NoSignal))

    def test_a_name_pipewire_would_not_give_is_never_handed_to_the_recorder(self):
        with mock.patch.object(speaker_calibrate.subprocess, "Popen") as started:
            with self.assertRaises(SystemExit):
                speaker_calibrate.speakers_output_levels('x" } ] context.exec')
        started.assert_not_called()


class SmartFilterTests(unittest.TestCase):
    def devices(self, target=42, group="eq", description="Speaker EQ", fail=False, **props):
        speakers = {"index": 42, "name": SPEAKERS}
        monitor = {"index": 43, "name": "alsa_output.pci-test.hdmi-stereo"}
        effect = {"name": "effect", "description": description,
                  "properties": {"filter.smart": "true", "node.link-group": "eq", **props}}
        stream = {"sink": target, "properties": {"node.link-group": group}}

        def pactl(kind):
            if kind == "sink-inputs" and fail:
                raise OSError
            return {"sinks": [speakers, monitor, effect], "sources": [], "sink-inputs": [stream]}[kind]

        with mock.patch.object(speaker_calibrate, "pactl_json", side_effect=pactl), \
             mock.patch.object(speaker_calibrate, "run") as run:
            run.return_value.stdout = ""
            return speaker_calibrate.devices_payload()["sinks"]

    def test_only_the_output_connected_to_the_smart_filter_gets_a_warning(self):
        speakers, monitor = self.devices()
        self.assertEqual(speakers["smartFilter"], "Speaker EQ")
        self.assertTrue(speakers["available"])
        self.assertFalse(monitor.get("smartFilter"))

    def test_a_placeholder_description_falls_back_to_the_node_name(self):
        self.assertEqual(self.devices(description="(null)", **{"filter.smart": "1"})[0]["smartFilter"], "effect")

    def test_an_unrelated_stream_or_inactive_filter_is_not_evidence(self):
        for options in ({"group": "other"}, {"filter.smart": "false"},
                        {"filter.smart.disabled": "true"}, {"filter.smart.disabled": "1"},
                        {"target": None}, {"fail": True}):
            with self.subTest(options=options):
                self.assertFalse(self.devices(**options)[0].get("smartFilter"))


class PanelKeepsTheFailureTests(unittest.TestCase):
    def setUp(self):
        self.service = (Path(speaker_calibrate.__file__).parent / "Service.qml").read_text()
        start = self.service.index("  function start(operation, arguments) {")
        self.start = self.service[start:self.service.index("\n  }\n", start)]

    def test_what_the_panel_starts_by_itself_leaves_a_failure_on_the_screen(self):
        self.assertIn('readonly property var _ownPhases: ["status", "devices", "cache", "mics", "remember", "registry"]',
                      self.service)
        guarded = self.start.index("if (_ownPhases.indexOf(operation) < 0) {")
        cleared = self.start.index('error = ""')
        self.assertLess(guarded, cleared)
        self.assertEqual(self.start.count('error = ""'), 1)

    def test_something_the_user_starts_still_clears_it(self):
        for operation in ("measure", "install", "verify", "refit", "import"):
            self.assertNotIn(f'"{operation}"', self.service[self.service.index("_ownPhases:"):
                                                             self.service.index("function start(")])


if __name__ == "__main__":
    unittest.main()
