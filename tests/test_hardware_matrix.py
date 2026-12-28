#!/usr/bin/env python3
"""The base volume, the gain and the level search on the kinds of machine people have reported.

Each microphone is a small model of the real thing: what its volume control
says, what it really does, and what it hears.  The probes are the real ones,
played, recorded to a file and analysed by the real code.
"""

import dataclasses
import importlib.util
import json
import math
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox  # noqa: E402,F401  (keeps every test off this machine's calibrator)

SPEC = importlib.util.spec_from_file_location("speaker_calibrate_matrix", ROOT / "speaker-calibrate.py")
calibrate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(calibrate)
FULL = 65536


@dataclasses.dataclass
class Machine:
    label: str
    hears_db: float                 # recorded peak for a 0 dBFS sweep, with the microphone at 100%
    adds_db: float = 0.0            # hardware gain at 100%, as PipeWire reports it
    slope: float = 1.0              # what the control really does for each dB it claims
    channels: int = 2
    room_db: float = -75.0          # room sound at the microphone, before its gain
    pop: bool = False               # a burst when the recorder wakes the device
    fixed: bool = False             # the volume cannot be changed
    step: int = 1                   # the control rounds to this many raw units
    left_at: float = 1.0            # where the user had it
    sink: str = "alsa_output.pci-0000_00_1f.3.analog-stereo"
    mic: str = "alsa_input.pci-0000_00_1f.3.analog-stereo"


MACHINES = (
    Machine("Slimbook Executive 14, analog codec with boost", 25, adds_db=42, room_db=-95),
    Machine("Slimbook, input left low by the user", 25, adds_db=42, room_db=-95, left_at=0.3),
    Machine("USB microphone that moves twice what it says", -9, adds_db=16, slope=2, channels=1,
            mic="alsa_input.usb-Usb_Microphone-00.mono-fallback"),
    Machine("strong microphone that moves twice what it says", 20, adds_db=36, slope=2),
    Machine("control that moves half of what it says", 15, adds_db=30, slope=0.5),
    Machine("MacBook10,1 with WirePlumber's software mixer", 2),
    Machine("Apple Silicon J413, raw array behind asahi-audio", -4, channels=3,
            sink="audio_effect.j413-convolver", mic="alsa_input.platform-sound.RawMics"),
    Machine("Dell XPS, SoundWire array, start-up pop", 24, adds_db=20, room_db=-60, pop=True,
            sink="alsa_output.pci-0000_00_1f.3-platform-sof_sdw.HiFi__Speaker__sink",
            mic="alsa_input.pci-0000_00_1f.3-platform-sof_sdw.HiFi__Mic__source"),
    Machine("ThinkPad, digital array", 5, adds_db=20,
            mic="alsa_input.pci-0000_00_1f.3-platform-skl_hda_dsp_generic.HiFi__Mic1__source"),
    Machine("AMD digital array without a hardware volume", -12,
            mic="alsa_input.pci-0000_c1_00.6.HiFi__Mic1__source"),
    Machine("level that cannot be changed", 6, adds_db=20, fixed=True),
    Machine("control with steps of about 1.5 dB", 18, adds_db=30, step=1500),
)


class HardwareMatrixTests(unittest.TestCase):
    def setUp(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory())) / "data"
        data.mkdir(mode=0o700)
        calibrate.load_dsp()
        self.enterContext(mock.patch.multiple(
            calibrate, DATA=data, MIC_GAIN_STATE=data / "microphone-volume-restore.json",
            pactl_json=self.pactl_json, run=self.run_command, record_while_playing=self.record,
            refuse_playing_speakers=lambda names: None, playing_applications=lambda: [],
            measurement_progress=lambda message: None,
            playback_level_checked=lambda sink, level: calibrate.contextlib.nullcontext()))
        self.enterContext(mock.patch.object(calibrate.time, "sleep"))

    def start(self, machine, keys=None):
        self.machine, self.played = machine, []
        # Which recordings somebody types during, and how loud that reads.
        self.keys = dict(keys or {})
        self.volume = [round(FULL * machine.left_at)] * machine.channels
        self.random = np.random.default_rng(7)

    def pactl_json(self, kind):
        if kind != "sources":
            return []
        base = round(FULL * 10 ** (-self.machine.adds_db / 60))
        return [{"name": self.machine.mic, "mute": False, "base_volume": {"value": base},
                 "volume": {f"aux{i}": {"value": value} for i, value in enumerate(self.volume)}}]

    def run_command(self, args, **options):
        if args[:2] == ["pactl", "set-source-volume"] and not self.machine.fixed:
            if args[3].endswith("dB"):
                wanted = [value * 10 ** (float(args[3][:-2]) / 60) for value in self.volume]
            else:
                wanted = [int(value) for value in args[3:]]
            step = self.machine.step
            self.volume = [min(FULL, max(1, round(value / step) * step)) if value != FULL else FULL
                           for value in wanted]
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def record(self, sink, mic, channels, program, recording, lead, tail, *, level_sink=None):
        machine = self.machine
        with wave.open(str(program)) as source:
            sound = np.frombuffer(source.readframes(source.getnframes()), "<i2").reshape(-1, 2) / 32768.0
        self.played.append(round(20 * math.log10(np.abs(sound).max()), 1))
        silent = [np.zeros(int(seconds * calibrate.RATE)) for seconds in (lead, tail)]
        heard = np.concatenate((silent[0], sound.sum(axis=1), silent[1])) * 10 ** (machine.hears_db / 20)
        gain = 10 ** (machine.slope * 60 * math.log10(self.volume[0] / FULL) / 20)
        room = 10 ** ((machine.room_db + machine.adds_db) / 20)
        tracks = []
        for _ in range(channels):
            track = (heard + self.random.normal(0, room, heard.size)) * gain
            track += self.random.normal(0, 10 ** (-88 / 20), heard.size)
            if machine.pop:
                track[:int(0.03 * calibrate.RATE)] += 0.25
            if len(self.played) in self.keys:
                first = silent[0].size + int(0.12 * calibrate.RATE)
                for stroke in range(3):
                    track[first + stroke * int(0.09 * calibrate.RATE)] += 10 ** (self.keys[len(self.played)] / 20)
            tracks.append(np.clip(track, -1, 32767 / 32768))
        with wave.open(str(recording), "wb") as target:
            target.setnchannels(channels)
            target.setsampwidth(2)
            target.setframerate(calibrate.RATE)
            target.writeframes((np.stack(tracks, axis=1) * 32767).astype("<i2").tobytes())

    def test_every_kind_of_machine_finds_a_clean_level_and_gives_the_users_back(self):
        for machine in MACHINES:
            with self.subTest(machine.label):
                self.start(machine)
                before = list(self.volume)
                with calibrate.microphone_gain_managed(machine.mic) as gain:
                    found = calibrate.find_measurement_level(
                        machine.sink, machine.mic, 0 if machine.channels == 1 else "all",
                        machine.channels, gain=gain)
                    at_maximum = gain.raised_db >= gain.headroom_db
                self.assertEqual(self.volume, before)
                self.assertFalse(calibrate.MIC_GAIN_STATE.exists())
                last = found["attempts"][-1]
                self.assertEqual(last["clipped_samples"], 0, found)
                self.assertTrue(found["confirmed"] or found["status"] == "best-tested", found)
                self.assertGreater(last["peak_dbfs"], -22.0, found)
                self.assertNotIn((found["linearity"] or {}).get("verdict"), ("compressed", "expanded"))
                self.assertLessEqual(max(self.played), -6.0 + 0.2)
                self.assertLessEqual(len(self.played), 9, self.played)
                self.assertGreater(found["selected_level_dbfs"], -20.0, found)      # clear of the room
                if not at_maximum:      # the speakers are not asked for what the microphone still has
                    self.assertLessEqual(max(self.played), -12.0 + 4.0, found)

    def found_on(self, machine, keys=None):
        self.start(machine, keys)
        with calibrate.microphone_gain_managed(machine.mic) as gain:
            found = calibrate.find_measurement_level(machine.sink, machine.mic, "all", machine.channels, gain=gain)
        return found, gain

    def test_every_measurement_of_a_machine_plays_the_same_sweep(self):
        # Whatever a probe happens to read: these are five runs with other noise in them.
        runs = []
        for seed in range(5):
            self.start(MACHINES[0])
            self.random = np.random.default_rng(seed)
            with calibrate.microphone_gain_managed(self.machine.mic) as gain:
                found = calibrate.find_measurement_level(self.machine.sink, self.machine.mic, "all", 2, gain=gain)
            runs.append((found["selected_level_dbfs"], found["status"], gain.gain_db))
        self.assertEqual({run[:2] for run in runs}, {(-12.0, "converged")}, runs)
        gains = [run[2] for run in runs]
        self.assertLessEqual(max(gains) - min(gains), 1, gains)

    def test_typing_during_a_probe_does_not_change_what_the_speakers_play(self):
        quiet, at_rest = self.found_on(MACHINES[0])
        for label, keys in (("the first probe", {1: -31.0}), ("the probe that confirms the gain", {2: -11.0}),
                            ("both", {1: -31.0, 2: -11.0})):
            with self.subTest(label):
                found, gain = self.found_on(MACHINES[0], keys)
                self.assertEqual((found["selected_level_dbfs"], found["status"]), (-12.0, "converged"), found)
                self.assertLessEqual(abs(gain.gain_db - at_rest.gain_db), 2, (gain.gain_db, at_rest.gain_db))
                self.assertEqual(found["attempts"][-1]["clipped_samples"], 0)
                # One short probe may have been louder on the way; the sweeps are not.
                self.assertEqual(self.played[-1], -12.0, self.played)
                self.assertLessEqual(len(self.played), 9, self.played)

    def test_a_microphone_too_hot_at_its_own_0_dB_is_turned_down_and_searched_again(self):
        found, gain = self.found_on(Machine("microphone that clips on the quietest probe", 40))
        self.assertLess(found["microphone_gain_db"], 0, found)
        self.assertEqual(found["attempts"][-1]["clipped_samples"], 0, found)
        self.assertEqual(self.volume, [FULL, FULL])

    def test_where_the_user_left_the_input_makes_no_difference(self):
        results = []
        for left_at in (0.25, 0.6, 1.0):
            self.start(dataclasses.replace(MACHINES[0], left_at=left_at))
            with calibrate.microphone_gain_managed(self.machine.mic) as gain:
                found = calibrate.find_measurement_level(self.machine.sink, self.machine.mic, "all", 2, gain=gain)
            results.append((gain.gain_db, found["selected_level_dbfs"]))
        self.assertEqual(len(set(results)), 1, results)


class SpeakerMatrixTests(unittest.TestCase):
    """Outputs whose 100% is above, at, or only near the hardware's own 0 dB."""

    NAME = "alsa_output.pci-0000_00_1f.3-platform-sof_sdw.HiFi__Speaker__sink"

    def during(self, base, start, step=1):
        volume = {"now": [start, start]}

        def run_command(args, **options):
            volume["now"] = [min(FULL, round(int(value) / step) * step) for value in args[3:]]
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        sinks = lambda kind: [{"name": self.NAME, "mute": False, "base_volume": {"value": base},     # noqa: E731
                               "volume": {str(i): {"value": value} for i, value in enumerate(volume["now"])}}]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(calibrate.time, "sleep"), \
             mock.patch.multiple(calibrate, DATA=Path(folder), pactl_json=sinks, run=run_command,
                                 refuse_playing_speakers=lambda names: None,
                                 SPEAKER_VOLUME_STATE=Path(folder) / "speaker-volume-restore.json"):
            with calibrate.speakers_at_base([self.NAME]):
                during = volume["now"][0]
        return during, volume["now"][0]

    def test_the_speakers_start_at_their_own_zero(self):
        twelve, thirty = (round(FULL * 10 ** (-gain / 60)) for gain in (12, 30))
        for label, base, step, expected in (
            ("most laptops", FULL, 1, FULL),
            ("an amplifier that goes to +12 dB", twelve, 1, twelve),
            ("a table that cannot be right", thirty, 1, twelve),
            ("a control in steps", FULL, 500, FULL),
        ):
            with self.subTest(label):
                during, after = self.during(base, 40000, step)
                self.assertLess(abs(60 * math.log10(during / expected)), 1.0)
                self.assertEqual(after, 40000)


if __name__ == "__main__":
    unittest.main()
