#!/usr/bin/python3

import copy
import dataclasses
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from scipy import signal
from scipy.ndimage import gaussian_filter1d

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox  # noqa: E402,F401  (keeps every test off this machine's calibrator)

import calibration_dsp  # noqa: E402
from calibration_dsp import (  # noqa: E402
    LEVEL_SEARCH_ABORT_STATUSES,
    LevelSearchPolicy,
    SweepSpec,
    analyse_capture,
    analyse_level_probe,
    build_measurement_signal,
    combine_microphone_measurements,
    combine_position_measurements, estimate_harmonic_residual_db, harmonic_bands, make_sweep,
    level_after_clipping,
    level_search_advice,
    parse_mic_calibration,
    plan_probe_level,
    search_measurement_level,
    snr_uncertainty_db,
)


class CalibrationDspTests(unittest.TestCase):
    def setUp(self):
        self.spec = SweepSpec(
            rate=8_000,
            start_hz=100.0,
            end_hz=3_000.0,
            seconds=0.75,
            level_dbfs=-20.0,
            repeats=3,
            pre_silence=0.15,
            block_gap=0.12,
            response_tail=0.08,
        )

    def synthetic_capture(self, *, clip=False, drift_ratio=None, noise=2e-5,
                          late_reflection=None, lead_seconds=0.25):
        program, schedule = build_measurement_signal(self.spec)
        mono = np.sum(program, axis=1)
        impulse = np.zeros(400)
        impulse[32] = 0.72
        impulse[46] = 0.13
        if late_reflection is not None:
            delay_samples, amplitude = late_reflection
            impulse[32 + delay_samples] = amplitude
        response = signal.fftconvolve(mono, impulse)
        lead = np.zeros(int(lead_seconds * self.spec.rate))
        capture = np.concatenate((lead, response, np.zeros(self.spec.rate // 2)))
        if drift_ratio is not None:
            numerator = int(round(drift_ratio * 10_000))
            capture = signal.resample_poly(capture, numerator, 10_000)
        rng = np.random.default_rng(42)
        capture += rng.normal(0.0, noise, capture.size)
        if clip:
            capture = np.clip(capture * 30.0, -1.0, 1.0)
        return capture, schedule

    @staticmethod
    def ripple_db(result, low_hz, high_hz):
        frequencies = np.asarray(result["frequency_hz"])
        curve = np.asarray(result["channels"][0]["response_db"])
        band = (frequencies >= low_hz) & (frequencies <= high_hz)
        smooth = gaussian_filter1d(curve, sigma=4.0, mode="nearest")
        return float(np.std((curve - smooth)[band]))

    def test_gate_removes_a_late_room_reflection(self):
        # A reflection 30 ms after the direct sound combs the whole-buffer
        # response; a 15-cycle gate is 15 ms long at 1 kHz and excludes it.
        capture, schedule = self.synthetic_capture(late_reflection=(240, 0.45))
        gated = analyse_capture(
            capture, schedule, self.spec, record_lead_seconds=0.25, internal_mic=True
        )
        ungated = analyse_capture(
            capture, schedule, self.spec, record_lead_seconds=0.25, internal_mic=True,
            gate_cycles=None,
        )
        ungated_ripple = self.ripple_db(ungated, 800.0, 2_800.0)
        gated_ripple = self.ripple_db(gated, 800.0, 2_800.0)
        self.assertGreater(ungated_ripple, 2.0)
        self.assertLess(gated_ripple, 1.0)
        self.assertLess(gated_ripple, ungated_ripple / 2.0)
        self.assertEqual(gated["gate"]["cycles"], 15.0)
        self.assertEqual(ungated["gate"]["method"], "none")
        self.assertTrue(gated["quality"]["accepted"], gated["quality"])

    def test_gate_keeps_the_broad_response_of_a_clean_speaker(self):
        capture, schedule = self.synthetic_capture()
        gated = analyse_capture(
            capture, schedule, self.spec, record_lead_seconds=0.25, internal_mic=True
        )
        ungated = analyse_capture(
            capture, schedule, self.spec, record_lead_seconds=0.25, internal_mic=True,
            gate_cycles=None,
        )
        frequencies = np.asarray(gated["frequency_hz"])
        band = (frequencies >= 150.0) & (frequencies <= 2_500.0)
        difference = np.asarray(gated["level_dbfs"]) - np.asarray(ungated["level_dbfs"])
        self.assertLess(float(np.max(np.abs(difference[band]))), 1.0)
        for sweep in gated["channels"][0]["sweeps"]:
            self.assertLess(abs(sweep["direct_sound_ms"]), 2.0)

    def test_noise_floor_lowers_snr_and_widens_uncertainty(self):
        quiet, schedule = self.synthetic_capture(noise=2e-5)
        noisy, _ = self.synthetic_capture(noise=1e-3)
        quiet_result = analyse_capture(
            quiet, schedule, self.spec, record_lead_seconds=0.25, internal_mic=True
        )
        noisy_result = analyse_capture(
            noisy, schedule, self.spec, record_lead_seconds=0.25, internal_mic=True
        )
        self.assertEqual(len(quiet_result["noise_floor_db"]), len(quiet_result["frequency_hz"]))
        quiet_snr = quiet_result["quality"]["metrics"]["snr_mid_db"]
        noisy_snr = noisy_result["quality"]["metrics"]["snr_mid_db"]
        self.assertGreater(quiet_snr, noisy_snr + 20.0)
        quiet_uncertainty = np.mean(quiet_result["channels"][0]["uncertainty_db"])
        noisy_uncertainty = np.mean(noisy_result["channels"][0]["uncertainty_db"])
        self.assertGreater(noisy_uncertainty, 10.0 * quiet_uncertainty)
        self.assertGreater(noisy_uncertainty, 0.1)
        quiet_floor = np.median(quiet_result["noise_floor_db"])
        noisy_floor = np.median(noisy_result["noise_floor_db"])
        # 2e-5 to 1e-3 is 34 dB more noise; the measured floor must follow it.
        self.assertAlmostEqual(noisy_floor - quiet_floor, 34.0, delta=2.0)
        self.assertAlmostEqual(snr_uncertainty_db(np.asarray([20.0]))[0], 0.83, delta=0.02)
        self.assertAlmostEqual(snr_uncertainty_db(np.asarray([0.0]))[0], 6.02, delta=0.02)
        # The test sweep stops at 3 kHz, so only the low and mid bands exist.
        self.assertIn("snr_low_db", noisy_result["quality"]["metrics"])
        self.assertNotIn("snr_high_db", noisy_result["quality"]["metrics"])

    def test_capture_ignores_a_digital_microphone_startup_burst(self):
        # The same burst the level probe skips, at the plugin's real 1 s lead
        # and sweep spacing: full-scale garbage for 180 ms while the microphone
        # node starts, long before the first sweep.  It must not read as a loud
        # room, nor get into the noise floor the response is compared against;
        # with this spacing that floor is read from 0.15 s on.
        self.spec = dataclasses.replace(self.spec, pre_silence=0.5, block_gap=0.65)
        clean, schedule = self.synthetic_capture(lead_seconds=1.0)
        burst = clean.copy()
        startup = int(0.18 * self.spec.rate)
        burst[:startup] = np.random.default_rng(7).choice((-1.0, 1.0), startup)
        clean_result = analyse_capture(
            clean, schedule, self.spec, record_lead_seconds=1.0, internal_mic=True
        )
        burst_result = analyse_capture(
            burst, schedule, self.spec, record_lead_seconds=1.0, internal_mic=True
        )
        clean_metrics = clean_result["quality"]["metrics"]
        burst_metrics = burst_result["quality"]["metrics"]
        self.assertLess(burst_metrics["background_dbfs"], -50.0)
        self.assertAlmostEqual(
            burst_metrics["background_dbfs"], clean_metrics["background_dbfs"], delta=1.0
        )
        self.assertAlmostEqual(burst_metrics["snr_mid_db"], clean_metrics["snr_mid_db"], delta=1.0)
        self.assertFalse(
            [w for w in burst_result["quality"]["warnings"] if "background level" in w],
            burst_result["quality"]["warnings"],
        )
        self.assertTrue(burst_result["quality"]["accepted"], burst_result["quality"])

    def test_signal_alternates_left_and_right_three_times(self):
        program, schedule = build_measurement_signal(self.spec)
        self.assertEqual(len(schedule), 6)
        self.assertEqual([event["output_channel"] for event in schedule], [0, 1, 0, 1, 0, 1])
        self.assertGreater(np.max(np.abs(program[:, 0])), 0.0)
        self.assertGreater(np.max(np.abs(program[:, 1])), 0.0)

    def test_clean_repeated_sweeps_pass_quality_gate(self):
        capture, schedule = self.synthetic_capture()
        result = analyse_capture(
            capture,
            schedule,
            self.spec,
            record_lead_seconds=0.25,
            internal_mic=False,
            calibration={
                "path": "/synthetic/calibration.txt",
                "frequency_hz": [20.0, 1_000.0, 20_000.0],
                "correction_db": [0.0, 0.0, 0.0],
                "sensitivity_dbfs": None,
            },
        )
        self.assertTrue(result["quality"]["accepted"], result["quality"])
        self.assertEqual(len(result["channels"]), 2)
        self.assertEqual(len(result["channels"][0]["sweeps"]), 3)
        self.assertEqual(len(result["validation_curves"]), 6)
        self.assertLess(result["quality"]["metrics"]["worst_repeatability_db"], 0.5)

    def test_microphone_dc_offset_is_not_background_and_does_not_spoil_alignment(self):
        # Some digital microphones deliver a constant offset far above the room
        # noise; at -9 dBFS it read as background and broke sweep alignment.
        capture, schedule = self.synthetic_capture()
        capture += 0.35
        result = analyse_capture(
            capture,
            schedule,
            self.spec,
            record_lead_seconds=0.25,
            internal_mic=True,
        )
        self.assertTrue(result["quality"]["accepted"], result["quality"])
        self.assertLess(result["quality"]["metrics"]["background_dbfs"], -60.0)
        self.assertGreater(result["quality"]["metrics"]["minimum_alignment_correlation"], 0.15)
        self.assertEqual(result["quality"]["metrics"]["clipped_samples"], 0)

    def test_clock_drift_is_estimated_and_corrected(self):
        capture, schedule = self.synthetic_capture(drift_ratio=1.001)
        result = analyse_capture(
            capture,
            schedule,
            self.spec,
            record_lead_seconds=0.25,
            internal_mic=True,
        )
        ppm = result["quality"]["metrics"]["clock_drift_ppm"]
        self.assertGreater(ppm, 600.0)
        self.assertLess(ppm, 1_400.0)

    def test_clipped_capture_is_not_installable(self):
        capture, schedule = self.synthetic_capture(clip=True)
        result = analyse_capture(
            capture,
            schedule,
            self.spec,
            record_lead_seconds=0.25,
            internal_mic=True,
        )
        self.assertFalse(result["quality"]["accepted"])
        self.assertGreater(result["quality"]["metrics"]["clipped_samples"], 0)

    def test_one_clipped_repeat_is_discarded_when_two_clean_repeats_remain(self):
        capture, schedule = self.synthetic_capture()
        event = next(item for item in schedule
                     if item["output_channel"] == 0 and item["repeat"] == 2)
        start = int(0.25 * self.spec.rate) + event["start_frame"] + 80
        capture[start:start + 8] = 1.0
        result = analyse_capture(
            capture,
            schedule,
            self.spec,
            record_lead_seconds=0.25,
            internal_mic=True,
        )
        self.assertTrue(result["quality"]["accepted"], result["quality"])
        self.assertEqual(result["channels"][0]["excluded_repeats"], [2])
        self.assertEqual(result["quality"]["metrics"]["clipped_samples"], 0)

    def test_scalar_builtin_mic_gain_movement_is_warning_not_failure(self):
        capture, schedule = self.synthetic_capture()
        lead = int(0.25 * self.spec.rate)
        block = self.spec.frames + int(self.spec.response_tail * self.spec.rate)
        scales = {0: 1.0, 1: 0.75, 2: 0.55}
        for event in schedule:
            start = lead + event["start_frame"]
            capture[start:start + block] *= scales[event["repeat"]]
        result = analyse_capture(
            capture,
            schedule,
            self.spec,
            record_lead_seconds=0.25,
            internal_mic=True,
        )
        self.assertTrue(result["quality"]["accepted"], result["quality"])
        self.assertGreater(result["quality"]["metrics"]["worst_gain_stability_db"], 4.0)
        self.assertTrue(any(
            "repeat shape" in warning for warning in result["quality"]["warnings"]
        ))

    def test_one_contaminated_repeat_is_discarded(self):
        capture, schedule = self.synthetic_capture()
        event = next(item for item in schedule
                     if item["output_channel"] == 0 and item["repeat"] == 2)
        lead = int(0.25 * self.spec.rate)
        start = lead + event["start_frame"]
        rng = np.random.default_rng(91)
        capture[start:start + self.spec.frames] += rng.normal(
            0.0, 0.15, self.spec.frames
        )
        result = analyse_capture(
            capture,
            schedule,
            self.spec,
            record_lead_seconds=0.25,
            internal_mic=True,
        )
        left = result["channels"][0]
        self.assertTrue(result["quality"]["accepted"], result["quality"])
        self.assertEqual(left["excluded_repeats"], [2])
        self.assertGreaterEqual(left["stable_band_percent"], 90.0)

    def test_common_microphone_calibration_text_is_parsed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mic.txt"
            path.write_text(
                '"Sens Factor = -18.3dBFS"\n20 1.20 0\n1000 -0.15 0\n20000 2.4 0\n'
            )
            result = parse_mic_calibration(path)
        self.assertEqual(result["frequency_hz"], [20.0, 1000.0, 20000.0])
        self.assertEqual(result["correction_db"], [1.2, -0.15, 2.4])
        self.assertEqual(result["sensitivity_dbfs"], -18.3)

    def clean_measurement(self):
        capture, schedule = self.synthetic_capture()
        return analyse_capture(
            capture,
            schedule,
            self.spec,
            record_lead_seconds=0.25,
            internal_mic=True,
        )

    @staticmethod
    def add_response_shape(measurement, shape):
        measurement["level_dbfs"] = (
            np.asarray(measurement["level_dbfs"]) + shape
        ).tolist()
        for channel in measurement["channels"]:
            channel["response_db"] = (
                np.asarray(channel["response_db"]) + shape
            ).tolist()
        for curve in measurement.get("validation_curves", []):
            curve["response_db"] = (
                np.asarray(curve["response_db"]) + shape
            ).tolist()

    def test_harmonic_bands_require_signal_and_clean_repeats(self):
        spec = SweepSpec(level_dbfs=0)
        sweep = make_sweep(spec)
        # sin² adds a second harmonic with half the coefficient.
        nonlinear = sweep + 0.1 * sweep**2
        bands = {}
        estimate_harmonic_residual_db(nonlinear, spec, 1e-5, bands=bands)
        self.assertAlmostEqual(bands["bass"], 20*np.log10(0.05), delta=0.1)
        self.assertAlmostEqual(bands["mid"], bands["bass"], delta=0.1)
        weak = {}
        estimate_harmonic_residual_db(nonlinear * 1e-4, spec, 0.001, bands=weak)
        self.assertEqual(weak, {})
        clean = {"harmonic_bands_db": bands}
        clipped = dict(clean, clipped_samples=2)
        self.assertEqual(harmonic_bands([clean, clipped], repeats=True), {})
        self.assertEqual(harmonic_bands([clean, clean, clipped], repeats=True), bands)

    def test_three_positions_align_gain_and_discount_local_nulls(self):
        center = self.clean_measurement()
        left, right = copy.deepcopy(center), copy.deepcopy(center)
        notch = np.abs(np.log2(np.asarray(center["frequency_hz"]) / 750)) < 0.15
        self.add_response_shape(left, 6 - 15 * notch)
        self.add_response_shape(right, -4)
        right["channels"][1]["harmonic_bands_db"] = {"bass": -21.2}
        left["validation_curves"].pop(0)
        combined = combine_position_measurements([center, left, right])
        np.testing.assert_allclose(combined["level_dbfs"], center["level_dbfs"], atol=0.002)
        self.assertEqual(combined["positions"]["alignment_db"], [0, -6, 4])
        self.assertEqual(combined["channels"][1]["harmonic_bands_db"]["bass"], -21.2)
        self.assertGreater(min(np.asarray(combined["channels"][0]["uncertainty_db"])[notch]), 6)
        self.assertEqual(len(combined["validation_curves"]), 4)
        for curve in combined["validation_curves"]:
            original = next(c for c in center["validation_curves"]
                            if c["output_channel"] == curve["output_channel"]
                            and c["repeat"] == curve["repeat"] + 1)
            np.testing.assert_allclose(curve["response_db"], original["response_db"], atol=0.002)
        with self.assertRaises(ValueError):
            combine_position_measurements([center, left])
        right["quality"]["accepted"] = False
        with self.assertRaises(ValueError):
            combine_position_measurements([center, left, right])

    def test_two_microphones_are_combined_after_independent_analysis(self):
        first = self.clean_measurement()
        second = copy.deepcopy(first)
        frequencies = np.asarray(first["frequency_hz"])
        shape = 6.0 + 2.0 * np.log2(frequencies / 1000.0)
        self.add_response_shape(second, shape)
        combined = combine_microphone_measurements([first, second], [0, 1])
        array = combined["microphone_array"]
        json.dumps(combined)
        self.assertTrue(combined["quality"]["accepted"])
        self.assertEqual(array["used_channels"], [0, 1])
        self.assertFalse(array["raw_waveforms_mixed"])
        self.assertEqual(len(combined["validation_curves"]), 12)
        self.assertEqual(
            {curve["input_channel"] for curve in combined["validation_curves"]},
            {0, 1},
        )
        low = np.argmin(np.abs(frequencies - 250.0))
        middle = np.argmin(np.abs(frequencies - 1000.0))
        high = np.argmin(np.abs(frequencies - 2000.0))
        uncertainty = np.asarray(combined["channels"][0]["uncertainty_db"])
        self.assertGreater(
            max(uncertainty[low], uncertainty[high]), uncertainty[middle] + 1.0
        )

    def test_failed_microphone_is_ignored_when_another_channel_is_reliable(self):
        reliable = self.clean_measurement()
        failed = copy.deepcopy(reliable)
        failed["quality"]["accepted"] = False
        failed["quality"]["verdict"] = "fail"
        failed["quality"]["failures"] = ["Synthetic microphone failure."]
        combined = combine_microphone_measurements([reliable, failed], [0, 1])
        self.assertTrue(combined["quality"]["accepted"])
        self.assertEqual(combined["microphone_array"]["used_channels"], [0])
        self.assertEqual(
            combined["quality"]["metrics"]["microphone_channels_rejected"], 1
        )

    def test_clear_response_outlier_is_rejected_when_three_mics_exist(self):
        first = self.clean_measurement()
        second = copy.deepcopy(first)
        outlier = copy.deepcopy(first)
        frequencies = np.asarray(first["frequency_hz"])
        shape = np.where(frequencies < 700.0, -7.0, 7.0)
        self.add_response_shape(outlier, shape)
        combined = combine_microphone_measurements(
            [first, second, outlier], [0, 1, 2]
        )
        self.assertEqual(combined["microphone_array"]["used_channels"], [0, 1])
        self.assertEqual(
            combined["microphone_array"]["rejected_channels"][0]["input_channel"], 2
        )


class LevelSearchTests(unittest.TestCase):
    rate = 8_000

    def probe_capture(self, amplitude, *, noise=1e-4, channels=1, clip=False,
                      click=0.0, background=0.0):
        """0.3 s of room sound, a 0.5 s tone burst, and 0.4 s of room sound."""
        rng = np.random.default_rng(7)
        frames = int(1.2 * self.rate)
        capture = rng.normal(0.0, noise, (frames, channels))
        if background:
            capture += rng.normal(0.0, background, (frames, channels))
        t = np.arange(int(0.5 * self.rate)) / self.rate
        burst = amplitude * np.sin(2.0 * np.pi * 440.0 * t)
        start = int(0.4 * self.rate)
        capture[start:start + burst.size, 0] += burst
        if click:
            at = int(1.0 * self.rate)
            capture[at:at + 8, 0] += click
        if clip:
            capture = np.clip(capture, -1.0, 1.0)
        return capture

    def test_probe_reports_peak_noise_prominence_and_background(self):
        probe = analyse_level_probe(self.probe_capture(0.3), self.rate)
        self.assertAlmostEqual(probe["peak_dbfs"], 20 * np.log10(0.3), delta=0.2)
        self.assertLess(probe["noise_dbfs"], -70.0)
        self.assertLess(probe["background_rms_dbfs"], -70.0)
        self.assertGreater(probe["prominence_db"], 40.0)
        self.assertGreaterEqual(probe["tonal_blocks"], 8)
        self.assertEqual(probe["clipped_samples"], 0)

    def test_probe_counts_clipping_on_any_channel(self):
        capture = self.probe_capture(1.4, channels=2, clip=True)
        probe = analyse_level_probe(capture, self.rate)
        self.assertGreater(probe["clipped_samples"], 0)
        self.assertAlmostEqual(probe["peak_dbfs"], 0.0, delta=0.1)

    def test_probe_uses_best_channel_for_prominence(self):
        capture = self.probe_capture(0.1, channels=2)
        probe = analyse_level_probe(capture, self.rate)
        self.assertGreater(probe["prominence_db"], 30.0)

    def test_probe_ignores_an_isolated_click_for_the_sweep_peak(self):
        probe = analyse_level_probe(self.probe_capture(0.1, click=0.9), self.rate)
        # The click owns the loudest block, so the second-loudest one, which
        # is the sweep itself, sets the level.
        self.assertAlmostEqual(probe["peak_dbfs"], -20.0, delta=0.3)
        self.assertAlmostEqual(probe["tonal_peak_dbfs"], -20.0, delta=0.3)
        self.assertGreater(probe["transient_peak_dbfs"], -2.0)

    def test_probe_steers_on_a_peak_that_recurs(self):
        """A real sweep's edges tower over its tone; those must set the level."""
        rng = np.random.default_rng(3)
        frames = int(1.2 * self.rate)
        capture = rng.normal(0.0, 1e-4, (frames, 1))
        t = np.arange(int(0.5 * self.rate)) / self.rate
        start = int(0.4 * self.rate)
        capture[start:start + t.size, 0] += 0.05 * np.sin(2.0 * np.pi * 440.0 * t)
        # Two loud bursts in blocks of their own: a peak that recurs, unlike
        # the single click in the test above.
        for edge in (int(0.35 * self.rate), int(0.95 * self.rate)):
            capture[edge:edge + 40, 0] += 0.4
        probe = analyse_level_probe(capture, self.rate)
        self.assertAlmostEqual(probe["peak_dbfs"], 20 * np.log10(0.4), delta=0.5)
        # Steering on the tone alone would have run the measurement 18 dB hot.
        self.assertGreater(probe["peak_dbfs"], 20 * np.log10(0.05) + 10.0)

    def test_probe_measures_room_sound_before_the_probe(self):
        probe = analyse_level_probe(self.probe_capture(0.3, background=0.05), self.rate)
        self.assertAlmostEqual(probe["background_rms_dbfs"], -26.0, delta=1.0)

    def test_probe_ignores_a_digital_microphone_startup_burst(self):
        capture = self.probe_capture(0.3, background=0.001)
        # Some digital microphone nodes emit invalid full-scale samples while
        # they start.  They settle before the deliberately long probe lead.
        startup = int(0.15 * self.rate)
        capture[:startup, 0] = np.tile((-1.0, 1.0), startup // 2)
        probe = analyse_level_probe(capture, self.rate)
        self.assertLess(probe["background_rms_dbfs"], -50.0)
        self.assertAlmostEqual(probe["peak_dbfs"], 20 * np.log10(0.3), delta=0.2)

    def test_probe_hears_a_quiet_tone_over_a_microphone_dc_offset(self):
        # A -40 dBFS tone on a -9 dBFS offset: counted in the RMS, the offset
        # made the probe look like no signal at all.
        capture = self.probe_capture(0.01) + 0.35
        probe = analyse_level_probe(capture, self.rate)
        self.assertGreater(probe["prominence_db"], 30.0)
        self.assertLess(probe["background_rms_dbfs"], -60.0)

    def test_silence_has_no_prominence(self):
        probe = analyse_level_probe(self.probe_capture(0.0), self.rate)
        self.assertLess(probe["prominence_db"], 3.0)

    def test_digital_silence_is_reported_without_numeric_warnings(self):
        with np.errstate(divide="raise", invalid="raise"):
            probe = analyse_level_probe(np.zeros((self.rate, 3)), self.rate)
        self.assertEqual(probe["prominence_db"], 0.0)
        self.assertEqual(probe["clipped_samples"], 0)
        self.assertEqual(probe["tonal_blocks"], 0)

    def test_plan_raises_a_quiet_probe_proportionally(self):
        probe = {"peak_dbfs": -32.0, "noise_dbfs": -80.0, "prominence_db": 40.0, "clipped_samples": 0}
        plan = plan_probe_level(-24.0, probe, (-36.0, -6.0))
        self.assertFalse(plan["done"])
        self.assertEqual(plan["status"], "adjusting")
        # -24 + (-6 - -32) = +2 dBFS, clamped to the upper bound.
        self.assertAlmostEqual(plan["level_dbfs"], -6.0)

    def test_plan_backs_off_after_clipping(self):
        probe = {"peak_dbfs": 0.0, "noise_dbfs": -80.0, "prominence_db": 60.0, "clipped_samples": 12}
        plan = plan_probe_level(-24.0, probe, (-36.0, -6.0))
        self.assertFalse(plan["done"])
        self.assertEqual(plan["status"], "clipped")
        self.assertAlmostEqual(plan["level_dbfs"], -36.0)

    def test_plan_converges_near_target(self):
        probe = {"peak_dbfs": -7.0, "noise_dbfs": -80.0, "prominence_db": 50.0, "clipped_samples": 0}
        plan = plan_probe_level(-14.0, probe, (-36.0, -6.0))
        self.assertTrue(plan["done"])
        self.assertEqual(plan["status"], "converged")
        self.assertAlmostEqual(plan["level_dbfs"], -13.0)

    def test_plan_reports_a_bound_that_stops_it_short(self):
        quiet = {"peak_dbfs": -20.0, "noise_dbfs": -80.0, "prominence_db": 40.0, "clipped_samples": 0}
        plan = plan_probe_level(-6.0, quiet, (-36.0, -6.0))
        self.assertTrue(plan["done"])
        self.assertEqual(plan["status"], "limited-by-maximum-level")
        hot = {"peak_dbfs": -1.0, "noise_dbfs": -80.0, "prominence_db": 60.0, "clipped_samples": 0}
        plan = plan_probe_level(-36.0, hot, (-36.0, -6.0))
        self.assertTrue(plan["done"])
        self.assertEqual(plan["status"], "limited-by-minimum-level")

    def test_plan_steps_up_blindly_when_nothing_is_heard(self):
        silent = {"peak_dbfs": -70.0, "noise_dbfs": -72.0, "prominence_db": 1.0, "clipped_samples": 0}
        plan = plan_probe_level(-24.0, silent, (-36.0, -6.0))
        self.assertFalse(plan["done"])
        self.assertEqual(plan["status"], "not-heard")
        self.assertAlmostEqual(plan["level_dbfs"], -12.0)
        plan = plan_probe_level(-6.0, silent, (-36.0, -6.0))
        self.assertTrue(plan["done"])
        self.assertEqual(plan["status"], "no-signal")

    def test_plan_refuses_a_loud_room_before_anything_else(self):
        loud = {"peak_dbfs": 0.0, "noise_dbfs": -30.0, "prominence_db": 10.0,
                "clipped_samples": 3, "background_rms_dbfs": -25.0}
        plan = plan_probe_level(-24.0, loud, (-36.0, -6.0))
        self.assertTrue(plan["done"])
        self.assertEqual(plan["status"], "background-too-loud")
        self.assertAlmostEqual(plan["level_dbfs"], -24.0)

    def fake_microphone(self, gain_db, *, noise_dbfs=-75.0, background_dbfs=-70.0, agc_peak=None):
        """A linear speaker/microphone path that clips at full scale."""
        def run_probe(level_dbfs):
            peak = min(0.0, level_dbfs + gain_db)
            if agc_peak is not None:
                peak = agc_peak
            return {
                "peak_dbfs": peak,
                "noise_dbfs": noise_dbfs,
                "prominence_db": max(0.0, peak - 3.0 - noise_dbfs),
                "clipped_samples": 5 if level_dbfs + gain_db >= 0.0 else 0,
                "background_rms_dbfs": background_dbfs,
                "background_peak_dbfs": background_dbfs + 10.0,
                "transient_peak_dbfs": -120.0,
                "tonal_blocks": 16,
            }
        return run_probe

    def test_a_level_next_to_the_usual_one_becomes_the_usual_one(self):
        usual = -12.0
        for peak_at_quiet, chosen in ((-18.0, -12.0), (-19.4, -12.0), (-20.5, -12.0), (-17.5, -12.0),
                                      (-16.9, -13.1),     # would play 1.1 dB hotter than proposed
                                      (-21.0, -9.0)):     # too far off: the microphone needs it louder
            probe = {"peak_dbfs": peak_at_quiet, "prominence_db": 20.0, "clipped_samples": 0,
                     "background_rms_dbfs": -60.0}
            plan = plan_probe_level(-24.0, probe, (-36.0, -6.0), usual_level_dbfs=usual)
            self.assertAlmostEqual(plan["level_dbfs"], chosen, places=6, msg=peak_at_quiet)
            self.assertAlmostEqual(plan_probe_level(-24.0, probe, (-36.0, -6.0))["level_dbfs"],
                                   -24.0 + (-6.0 - peak_at_quiet), places=6)

    def test_the_usual_level_is_not_taken_above_a_level_that_clipped(self):
        probe = {"peak_dbfs": -17.0, "prominence_db": 20.0, "clipped_samples": 0, "background_rms_dbfs": -60.0}
        plan = plan_probe_level(-24.0, probe, (-36.0, -14.0), usual_level_dbfs=-12.0)
        self.assertAlmostEqual(plan["level_dbfs"], -14.0)

    def test_two_runs_a_decibel_apart_play_the_same_sweep(self):
        # Microphone gains that came out 1.2 dB apart, as two runs on one laptop do.
        chosen = []
        for gain in (4.2, 5.4):
            search = search_measurement_level(
                self.fake_microphone(gain), start_level_dbfs=-24.0, bounds=(-36.0, -6.0), usual_level_dbfs=-12.0)
            self.assertEqual(search["status"], "converged")
            chosen.append(search["selected_level_dbfs"])
        self.assertEqual(chosen, [-12.0, -12.0])

    def test_search_lands_on_target_in_two_probes(self):
        search = search_measurement_level(
            self.fake_microphone(8.0), start_level_dbfs=-24.0, bounds=(-36.0, -6.0)
        )
        self.assertEqual(search["status"], "converged")
        self.assertTrue(search["confirmed"])
        self.assertEqual(len(search["attempts"]), 2)
        self.assertAlmostEqual(search["selected_level_dbfs"], -14.0)
        self.assertEqual(search["attempts"][0]["status"], "adjusting")
        self.assertEqual(search["attempts"][1]["status"], "converged")

    def test_search_retreats_from_a_hot_microphone(self):
        search = search_measurement_level(
            self.fake_microphone(40.0), start_level_dbfs=-24.0, bounds=(-36.0, -6.0)
        )
        self.assertEqual(search["status"], "clipping-at-minimum-level")
        self.assertAlmostEqual(search["selected_level_dbfs"], -36.0)
        warnings, guidance = level_search_advice(search)
        self.assertTrue(any("quietest" in item for item in warnings))
        self.assertTrue(any("Lower" in item for item in guidance))

    def test_search_stops_at_the_maximum_for_a_quiet_microphone(self):
        search = search_measurement_level(
            self.fake_microphone(-20.0), start_level_dbfs=-24.0, bounds=(-36.0, -6.0)
        )
        self.assertEqual(search["status"], "limited-by-maximum-level")
        self.assertTrue(search["confirmed"])
        self.assertAlmostEqual(search["selected_level_dbfs"], -6.0)
        warnings, guidance = level_search_advice(search)
        self.assertTrue(any("loudest" in item for item in warnings))
        self.assertTrue(any("Raise" in item for item in guidance))

    def test_search_reports_no_signal_from_a_dead_path(self):
        search = search_measurement_level(
            self.fake_microphone(-200.0), start_level_dbfs=-24.0, bounds=(-36.0, -6.0)
        )
        self.assertEqual(search["status"], "no-signal")
        self.assertFalse(search["confirmed"])
        self.assertIn(search["status"], LEVEL_SEARCH_ABORT_STATUSES)
        self.assertEqual([item["status"] for item in search["attempts"]], ["not-heard", "not-heard", "no-signal"])

    def test_search_stops_when_the_peak_ignores_the_level(self):
        # An automatic-gain microphone (or other audio) pins the peak at -1 dBFS
        # no matter how quiet the sweep is; the search must not chase it down.
        search = search_measurement_level(
            self.fake_microphone(8.0, agc_peak=-1.0), start_level_dbfs=-24.0, bounds=(-36.0, -6.0)
        )
        self.assertEqual(search["status"], "level-independent")
        self.assertIn(search["status"], LEVEL_SEARCH_ABORT_STATUSES)
        self.assertEqual(len(search["attempts"]), 2)
        self.assertAlmostEqual(search["selected_level_dbfs"], -29.0)
        warnings, guidance = level_search_advice(search)
        self.assertTrue(any("did not follow" in item for item in warnings))
        self.assertTrue(any("automatic gain control" in item for item in guidance))

    def test_search_stops_when_the_room_is_loud(self):
        search = search_measurement_level(
            self.fake_microphone(8.0, background_dbfs=-22.0), start_level_dbfs=-24.0, bounds=(-36.0, -6.0)
        )
        self.assertEqual(search["status"], "background-too-loud")
        self.assertEqual(len(search["attempts"]), 1)
        warnings, guidance = level_search_advice(search)
        self.assertTrue(any("-22.0 dBFS" in item for item in warnings))
        self.assertTrue(any("Pause other audio" in item for item in guidance))

    def clipping_microphone(self, clip_above_dbfs, *, gain_db=20.0):
        """A path that clips hard above a level the probe cannot see coming."""
        def run_probe(level_dbfs):
            clipped = level_dbfs >= clip_above_dbfs
            peak = 0.0 if clipped else min(0.0, level_dbfs + gain_db)
            return {
                "peak_dbfs": peak,
                "noise_dbfs": -75.0,
                "prominence_db": max(0.0, peak + 72.0),
                "clipped_samples": 40 if clipped else 0,
                "background_rms_dbfs": -70.0,
                "background_peak_dbfs": -60.0,
                "transient_peak_dbfs": peak,
                "tonal_blocks": 16,
            }
        return run_probe

    def test_a_level_that_clipped_becomes_a_ceiling(self):
        search = search_measurement_level(
            self.clipping_microphone(-20.0), start_level_dbfs=-18.0,
            bounds=(-40.0, -6.0), attempts=4,
        )
        clipped = [item["level_dbfs"] for item in search["attempts"]
                   if item["clipped_samples"] > 0]
        self.assertTrue(clipped)
        # Nothing tried after the first clip may return to that level.
        first = clipped[0]
        later = [item["level_dbfs"] for item in search["attempts"][1:]]
        self.assertTrue(all(level <= first - 6.0 + 1e-9 for level in later), search["attempts"])
        self.assertLessEqual(search["selected_level_dbfs"], first - 6.0 + 1e-9)
        self.assertLessEqual(search["level_ceiling_dbfs"], first - 6.0 + 1e-9)

    def test_an_unsettled_search_uses_a_level_it_actually_measured(self):
        # Two probes is never enough to converge from this far away.
        search = search_measurement_level(
            self.fake_microphone(8.0), start_level_dbfs=-36.0,
            bounds=(-36.0, -6.0), attempts=1,
        )
        self.assertEqual(search["status"], "best-tested")
        self.assertFalse(search["confirmed"])
        tested = [item["level_dbfs"] for item in search["attempts"]]
        self.assertIn(search["selected_level_dbfs"], tested)
        warnings, guidance = level_search_advice(search)
        self.assertTrue(any("actually measured" in item for item in warnings))

    def test_retry_level_drops_by_the_overshoot(self):
        # A capture that peaked at full scale with a -6 dBFS target is 6 dB hot.
        self.assertAlmostEqual(level_after_clipping(-18.0, 0.0, -40.0), -24.0)
        # A worse overshoot backs off further.
        self.assertAlmostEqual(level_after_clipping(-18.0, 4.0, -40.0), -28.0)
        # Never below the bound the search was given.
        self.assertAlmostEqual(level_after_clipping(-38.0, 0.0, -40.0), -40.0)

    def test_search_honours_a_custom_policy(self):
        policy = LevelSearchPolicy(target_peak_dbfs=-12.0)
        search = search_measurement_level(
            self.fake_microphone(8.0), start_level_dbfs=-24.0, bounds=(-36.0, -6.0),
            policy=policy,
        )
        self.assertEqual(search["status"], "converged")
        self.assertAlmostEqual(search["selected_level_dbfs"], -20.0)
        self.assertEqual(search["target_peak_dbfs"], -12.0)

    def test_settled_search_has_no_advice(self):
        search = search_measurement_level(
            self.fake_microphone(8.0), start_level_dbfs=-24.0, bounds=(-36.0, -6.0)
        )
        self.assertEqual(level_search_advice(search), ([], []))

class RepeatedDirectSoundTests(unittest.TestCase):
    """A desk reflection as strong as the direct sound must not move the gate between repeats."""

    RATE = 48000

    def impulses(self, strengths, shifts=(0, 0, 0)):
        found = []
        for second, shift in zip(strengths, shifts):
            impulse = np.zeros(8192)
            impulse[2400 + shift] = 1.0
            impulse[2433 + shift] = second              # 0.7 ms later
            found.append(impulse)
        return found

    def test_near_equal_arrivals_give_every_repeat_the_first_one(self):
        impulses = self.impulses((0.98, 1.02, 0.99))
        self.assertEqual([calibration_dsp.locate_direct_sound(item, self.RATE, 2400) for item in impulses],
                         [2400, 2433, 2400])            # chosen one by one, they disagree
        self.assertEqual(calibration_dsp.locate_repeated_direct_sound(impulses, self.RATE, 2400), [2400] * 3)

    def test_a_repeat_that_starts_elsewhere_is_followed(self):
        impulses = self.impulses((1.02, 1.02, 0.98), (0, 33, -5))
        self.assertEqual(calibration_dsp.locate_repeated_direct_sound(impulses, self.RATE, 2400),
                         [2400, 2433, 2395])

    def test_a_weak_ripple_before_the_direct_sound_is_not_taken_for_it(self):
        impulses = self.impulses((3.0, 3.0, 3.0))
        self.assertEqual(calibration_dsp.locate_repeated_direct_sound(impulses, self.RATE, 2400), [2433] * 3)

    def hissing(self, levels, shifts=(0, 7, -5), seed=3):
        generator = np.random.default_rng(seed)
        found = []
        for level, shift in zip(levels, shifts):
            impulse = generator.normal(0.0, level, 8192)
            impulse[2400 + shift] += 1.0
            found.append(impulse)
        return found

    def test_hiss_does_not_move_the_gate(self):
        # Lined up on whole windows, the noise of one repeat fitted the noise
        # of the next better than the one arrival did, and gates landed
        # milliseconds off: in a microphone's own hiss, long before a room's.
        for seed in range(8):
            impulses = self.hissing((0.12, 0.12, 0.12), seed=seed)
            self.assertEqual(calibration_dsp.locate_repeated_direct_sound(impulses, self.RATE, 2400),
                             [2400, 2407, 2395], seed)

    def test_a_first_repeat_drowned_in_noise_is_not_what_the_others_are_lined_up_on(self):
        for seed in range(8):
            impulses = self.hissing((0.45, 0.05, 0.05), seed=seed)
            found = calibration_dsp.locate_repeated_direct_sound(impulses, self.RATE, 2400)
            self.assertEqual(found[1:], [2407, 2395], seed)


if __name__ == "__main__":
    unittest.main()
