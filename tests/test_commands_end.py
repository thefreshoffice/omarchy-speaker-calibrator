#!/usr/bin/python3
"""No command the helper starts may wait without end.

The tracker asks the sound server while it holds the plugin's lock.  A
``pactl`` that hangs there would stop every change in the panel until the
shell was restarted, so each command has a limit, and one that passes it is
taken for one that failed.
"""

import fcntl
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox  # noqa: E402,F401  (keeps every test off this machine's calibrator)

sys.dont_write_bytecode = True
SPEC = importlib.util.spec_from_file_location("speaker_calibrate_limits", ROOT / "speaker-calibrate.py")
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


class RunTests(unittest.TestCase):
    def test_a_command_that_hangs_is_one_that_failed(self):
        started = time.monotonic()
        done = helper.run(["/usr/bin/sleep", "30"], check=False, capture=True, timeout=0.2)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(done.returncode, helper.TIMED_OUT)
        self.assertEqual(done.stdout.strip(), "", "a caller that reads the answer found something else than text")

    def test_where_the_check_was_asked_for_it_is_the_usual_error(self):
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            helper.run(["/usr/bin/sleep", "30"], timeout=0.2)
        self.assertEqual(failure.exception.returncode, helper.TIMED_OUT)

    def test_every_command_has_the_limit_unless_it_names_another(self):
        with mock.patch.object(helper.subprocess, "run") as started:
            helper.run(["/usr/bin/true"])
            helper.run(["/usr/bin/true"], timeout=3.0)
        self.assertEqual([call.kwargs["timeout"] for call in started.call_args_list], [helper.COMMAND_SECONDS, 3.0])
        self.assertGreater(helper.COMMAND_SECONDS, 0)

    def test_a_command_that_ends_in_time_is_left_as_it_was(self):
        done = helper.run(["/usr/bin/printf", "active\n"], capture=True)
        self.assertEqual((done.returncode, done.stdout), (0, "active\n"))
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            helper.run(["/usr/bin/false"])
        self.assertEqual(failure.exception.returncode, 1)


class WaitingForAPersonTests(unittest.TestCase):
    def test_the_terminal_that_installs_packages_is_not_cut_off(self):
        asked = []

        def run(args, **options):
            asked.append(options)
            return subprocess.CompletedProcess(args, 0, "", "")

        support = {"available": False, "command": "omarchy pkg add python-numpy"}
        with mock.patch.object(helper, "measurement_support", return_value=support), \
             mock.patch.object(helper, "run", run):
            self.assertTrue(helper.install_measurement_support()["started"])
        self.assertEqual([options.get("timeout", "the usual limit") for options in asked], [None])


class PlayingTests(unittest.TestCase):
    def recording(self, folder, seconds, rate=48000):
        path = Path(folder) / "sweep.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(rate)
            audio.writeframes(b"\0\0" * int(seconds * rate))
        return path

    def test_what_is_played_gets_its_own_length_and_a_margin(self):
        with tempfile.TemporaryDirectory() as folder:
            program = self.recording(folder, 31.5)
            self.assertAlmostEqual(helper.program_seconds(program), 31.5, places=3)
            limits = []

            def run(args, **options):
                if args[0] == "pw-play":
                    limits.append(options.get("timeout"))
                return subprocess.CompletedProcess(args, 0, "", "")

            recorder = mock.Mock()
            recorder.poll.return_value = 0
            with mock.patch.object(helper, "run", run), \
                 mock.patch.object(helper, "pactl_json", return_value=[{"name": "alsa_output.pci-test.analog-stereo"}]), \
                 mock.patch.object(helper.subprocess, "Popen", return_value=recorder):
                helper.record_while_playing("alsa_output.pci-test.analog-stereo", "alsa_input.pci-test.analog-stereo",
                                            1, program, Path(folder) / "out.wav", 0, 0)
        self.assertEqual(len(limits), 1)
        self.assertAlmostEqual(limits[0], 31.5 + helper.PLAY_MARGIN_SECONDS, places=3)
        self.assertGreater(limits[0], helper.COMMAND_SECONDS, "a check of half a minute would be cut off")

    def test_a_pipe_in_the_place_of_the_recording_is_not_waited_for(self):
        with tempfile.TemporaryDirectory() as folder:
            link = Path(folder) / "link.wav"
            link.symlink_to(self.recording(folder, 2.0).rename(Path(folder) / "real.wav"))
            pipe = Path(folder) / "sweep.wav"
            os.mkfifo(pipe)
            for program in (pipe, link):
                with self.subTest(program.name):
                    started = time.monotonic()
                    self.assertEqual(helper.program_seconds(program), 120.0)
                    self.assertLess(time.monotonic() - started, 1.0)

    def test_a_length_no_recording_has_is_not_believed(self):
        with tempfile.TemporaryDirectory() as folder:
            program = self.recording(folder, 2.0)
            raw = bytearray(program.read_bytes())
            at = raw.index(b"data") + 4
            raw[at:at + 4] = (0xFFFFFFF0).to_bytes(4, "little")     # about twelve hours, by its header
            program.write_bytes(bytes(raw))
            self.assertEqual(helper.program_seconds(program), helper.PROGRAM_SECONDS_LIMIT)

    def test_nothing_is_played_at_an_output_that_could_not_be_looked_at(self):
        sink = "alsa_output.pci-test.analog-stereo"
        for name, listing in (("the sound server does not answer", subprocess.CalledProcessError(124, "pactl")),
                              ("the output is gone", [{"name": "alsa_output.pci-test.hdmi-stereo"}]),
                              ("nothing is there", [])):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                played = []
                recorder = mock.Mock()
                recorder.poll.return_value = 0
                listed = mock.Mock(side_effect=listing) if isinstance(listing, Exception) \
                    else mock.Mock(return_value=listing)
                with mock.patch.object(helper, "run", lambda args, **options: played.append(args)), \
                     mock.patch.object(helper, "pactl_json", listed), \
                     mock.patch.object(helper.subprocess, "Popen", return_value=recorder):
                    with self.assertRaisesRegex(ValueError, "could not be checked"):
                        helper.record_while_playing(sink, "alsa_input.pci-test.analog-stereo", 1,
                                                    self.recording(folder, 1.0), Path(folder) / "out.wav", 0, 0)
                self.assertEqual(played, [], "a sweep went out without a look at where it would be heard")

    def test_a_check_is_looked_at_on_the_speakers_behind_the_filter(self):
        speakers = "alsa_output.pci-test.analog-stereo"
        with tempfile.TemporaryDirectory() as folder:
            played = []
            recorder = mock.Mock()
            recorder.poll.return_value = 0
            # The filter is there, the speakers behind it are not.
            with mock.patch.object(helper, "run", lambda args, **options: played.append(args)), \
                 mock.patch.object(helper, "pactl_json", return_value=[{"name": helper.VIRTUAL_SINK}]), \
                 mock.patch.object(helper.subprocess, "Popen", return_value=recorder):
                with self.assertRaisesRegex(ValueError, "could not be checked"):
                    helper.record_while_playing(helper.VIRTUAL_SINK, "alsa_input.pci-test.analog-stereo", 1,
                                                self.recording(folder, 1.0), Path(folder) / "out.wav", 0, 0,
                                                level_sink=speakers)
            self.assertEqual(played, [])

    def test_a_recording_that_cannot_be_read_still_gets_a_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            broken = Path(folder) / "sweep.wav"
            broken.write_bytes(b"not a recording")
            for program in (broken, Path(folder) / "missing.wav"):
                with self.subTest(program.name):
                    self.assertGreaterEqual(helper.program_seconds(program), 60.0)


class OwedVolumeLockTests(unittest.TestCase):
    def test_a_lock_somebody_keeps_does_not_stop_the_helper(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder) / "data"
            data.mkdir(mode=0o700)
            kept = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
            self.addCleanup(os.close, kept)
            fcntl.flock(kept, fcntl.LOCK_EX)
            with mock.patch.object(helper, "DATA", data), mock.patch.object(helper, "OWED_LOCK_SECONDS", 0.1):
                started = time.monotonic()
                with helper.owed_volumes_locked():
                    waited = time.monotonic() - started
        self.assertGreaterEqual(waited, 0.1, "it did not wait for the holder at all")
        self.assertLess(waited, 2.0)

    def test_a_free_lock_is_taken_at_once(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder) / "data"
            data.mkdir(mode=0o700)
            with mock.patch.object(helper, "DATA", data):
                started = time.monotonic()
                with helper.owed_volumes_locked():
                    other = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
                    self.addCleanup(os.close, other)
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertLess(time.monotonic() - started, 1.0)


class ControlSessionTests(unittest.TestCase):
    def test_a_pw_cli_that_stops_reading_does_not_hold_the_writer(self):
        # It never reads: its pipe fills after about a thousand steps.
        session = helper.ControlSession(["/usr/bin/sleep", "30"])
        self.addCleanup(session.close)
        started = time.monotonic()
        answers = [session.write(71, {"loudness:Volume": -12.0}) for _ in range(3000)]
        self.assertLess(time.monotonic() - started, 10.0)
        self.assertTrue(answers[0], "the first step was not taken")
        self.assertIn(False, answers, "three thousand steps fitted into a pipe nobody reads")

    def test_a_pw_cli_that_reads_takes_every_step(self):
        session = helper.ControlSession(["/usr/bin/cat"])
        self.addCleanup(session.close)
        self.assertTrue(all(session.write(71, {"loudness:Volume": -12.0}) for _ in range(200)))


if __name__ == "__main__":
    unittest.main()
