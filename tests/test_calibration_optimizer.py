#!/usr/bin/python3

import contextlib
import os
import stat
import subprocess
import sys
import unittest
from unittest import mock
import importlib.util
import inspect
import tempfile
import time
import json
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sandbox  # noqa: E402,F401  (keeps every test off this machine's calibrator)

from calibration_optimizer import (  # noqa: E402
    BOOST_HEADROOM_BUDGET_DB,
    EXCURSION_WEIGHT_CEILING,
    _window_boost_limit,
    boost_allowance_db,
    excursion_weight,
    BYPASS_MATCH_FLOOR_DB,
    CHANNEL_TRIM_LIMIT_DB,
    CHECK_REPEATABILITY_DB,
    HIGHPASS_BOUNDS_HZ,
    REFINEMENT_LIMIT_DB,
    apply_refinement,
    bypass_level_match_db,
    estimate_channel_trim,
    refinement_residual,
    forecast_refinement, compare_checks,
    verification_report,
    MAKEUP_CAP_DB,
    estimate_highpass,
    loudness_makeup_db,
    pink_loudness_db,
    pleasant_in_room_target,
    optimize_peq,
)
from calibration_dsp import perceptual_smooth  # noqa: E402

_helper_spec = importlib.util.spec_from_file_location(
    "speaker_calibrate", Path(__file__).resolve().parents[1] / "speaker-calibrate.py"
)
speaker_calibrate = importlib.util.module_from_spec(_helper_spec)
_helper_spec.loader.exec_module(speaker_calibrate)


class CalibrationOptimizerTests(unittest.TestCase):
    def setUp(self):
        self.frequencies = np.geomspace(80.0, 16_000.0, 240)

    def measurement(
        self, response, *, uncertainty=0.2, calibrated=False, repeat_curves=None
    ):
        response = np.asarray(response, dtype=float)
        right = response + 0.08
        uncertainty_curve = np.full(response.size, uncertainty)
        measurement = {
            "frequency_hz": self.frequencies.tolist(),
            "level_dbfs": response.tolist(),
            "rate_hz": 48_000,
            "microphone_calibration": {"path": "/synthetic/mic.txt"}
            if calibrated else None,
            "channels": [
                {
                    "output_channel": "left",
                    "response_db": response.tolist(),
                    "uncertainty_db": uncertainty_curve.tolist(),
                    "harmonic_bands_db": {"bass": -50.0},
                },
                {
                    "output_channel": "right",
                    "response_db": right.tolist(),
                    "uncertainty_db": uncertainty_curve.tolist(),
                    "harmonic_bands_db": {"bass": -50.0},
                },
            ],
        }
        if repeat_curves is not None:
            measurement["validation_curves"] = [
                {
                    "repeat": repeat,
                    "output_channel": "left",
                    "response_db": np.asarray(curve, dtype=float).tolist(),
                }
                for repeat, curve in enumerate(repeat_curves)
            ]
        return measurement

    def test_target_has_bass_rise_flat_midband_and_treble_decline(self):
        target = pleasant_in_room_target(self.frequencies, "neutral")
        at = lambda hz: float(np.interp(np.log(hz), np.log(self.frequencies), target))
        self.assertGreater(at(100), at(1000) + 2.0)
        self.assertAlmostEqual(at(500), at(1000), delta=0.05)
        self.assertLess(at(10_000), at(1000) - 3.0)

    def rolled_off(self, knee_hz, slope_db_per_octave=24.0):
        """A flat speaker that gives up below ``knee_hz``."""
        response = np.full(self.frequencies.size, -30.0)
        low = self.frequencies < knee_hz
        response[low] -= slope_db_per_octave * np.log2(knee_hz / self.frequencies[low])
        return response

    def test_highpass_corner_follows_the_measured_roll_off(self):
        target = np.zeros(self.frequencies.size)
        shallow = estimate_highpass(self.frequencies, self.rolled_off(150.0) + 30.0, target)
        steep = estimate_highpass(self.frequencies, self.rolled_off(300.0) + 30.0, target)
        self.assertLess(shallow["frequency_hz"], steep["frequency_hz"])
        # 24 dB/octave: 15 dB short a bit more than half an octave below the knee.
        self.assertAlmostEqual(shallow["frequency_hz"], 150.0 / 2 ** (15.0 / 24.0), delta=8.0)
        self.assertAlmostEqual(steep["frequency_hz"], 300.0 / 2 ** (15.0 / 24.0), delta=8.0)
        self.assertEqual(shallow["knee_hz"], shallow["frequency_hz"])
        self.assertEqual(steep["stages"], 1, "a corner this high must stay 2nd order")
        self.assertEqual(shallow["stages"], 2, "a low corner may use the steeper slope")

    def test_full_range_speaker_keeps_the_minimum_corner(self):
        flat = np.full(self.frequencies.size, -30.0)
        highpass = estimate_highpass(self.frequencies, flat, np.full(self.frequencies.size, -30.0))
        self.assertEqual(highpass["frequency_hz"], HIGHPASS_BOUNDS_HZ[0])
        self.assertIsNone(highpass["knee_hz"])
        self.assertEqual(highpass["stages"], 2)

    def test_corner_never_leaves_its_bounds(self):
        target = np.zeros(self.frequencies.size)
        hopeless = estimate_highpass(self.frequencies, self.rolled_off(2000.0) + 30.0, target)
        self.assertLessEqual(hopeless["frequency_hz"], HIGHPASS_BOUNDS_HZ[1])
        self.assertGreaterEqual(hopeless["frequency_hz"], HIGHPASS_BOUNDS_HZ[0])

    def test_optimizer_does_not_correct_its_own_highpass(self):
        result = optimize_peq(
            self.measurement(self.rolled_off(300.0)), "neutral", internal_mic=True
        )
        highpass = result["highpass"]
        self.assertGreater(highpass["frequency_hz"], 100.0)
        self.assertEqual(result["highpass_hz"], highpass["frequency_hz"])
        # The target rolls off with the filter instead of asking for the bass back.
        target = np.asarray(result["target"]["aligned_db"])
        at = lambda curve, hz: float(np.interp(np.log(hz), np.log(self.frequencies), curve))
        self.assertLess(at(target, highpass["frequency_hz"] / 4.0),
                        at(target, 1000.0) - 12.0)
        # No section tries to boost the removed region back.
        for item in result["filters"]:
            if item["frequency_hz"] <= highpass["frequency_hz"]:
                self.assertLessEqual(item["gain_db"], 0.0, item)

    def test_harmonic_limits_apply_to_all_variants_and_only_affected_boosts(self):
        from calibration_optimizer import _boost_decision
        f = self.frequencies
        m = self.measurement(self.rolled_off(250))
        m["channels"][1]["harmonic_bands_db"] = {"bass": -15.0}
        result = optimize_peq(m, "neutral", internal_mic=False, bass="full")
        # The shelf is the listener's own choice: distortion read at full
        # volume leaves it whole, and only decides what stays of it there.
        self.assertEqual(result["bass_protection"]["shelf_cap_db"], 3.0)
        self.assertEqual(result["bass_protection"]["taper_floor"], 0.25)
        for name, variant in result["variants"].items():
            if name.startswith("full/"):
                self.assertEqual(variant["bass_shelf"]["gain_db"], 3.0)
            else:
                self.assertIsNone(variant["bass_shelf"])
        def allowed(center):
            return _boost_decision(center, f, np.full_like(f, 3), np.ones_like(f),
                                   140, {"bass": -19})["permitted"]
        self.assertFalse(allowed(300))  # tuning window reaches the affected band
        self.assertTrue(allowed(1000))

    def test_incomplete_bass_evidence_blocks_low_boosts_but_not_the_shelf(self):
        measurement = self.measurement(self.rolled_off(250))
        measurement["channels"][1]["harmonic_bands_db"].clear()
        result = optimize_peq(measurement, "neutral", internal_mic=True, bass="full")
        self.assertFalse(result["measurement_evidence"]["bass_complete"])
        self.assertLess(result["measurement_evidence"]["trusted_percent"], 100)
        self.assertEqual(result["bass_shelf"]["gain_db"], 3.0)
        for option, variant in result["variants"].items():
            if option.startswith("full/"):
                self.assertEqual(variant["bass_shelf"]["gain_db"], 3.0)
        self.assertTrue(all(d["harmonic_allowance"] == 0 for d in result["boost_decisions"]
                            if d["center_hz"] <= 250))

    def test_the_shelf_gives_way_only_to_clear_distortion(self):
        from calibration_optimizer import shelf_allowance
        # A Slimbook Executive 14 with a USB microphone: no bass reading, and
        # 10 percent in the band above it.
        self.assertGreater(shelf_allowance({"low_mid": -19.62, "mid": -27.6}, 423.8), 0.95)
        self.assertEqual(shelf_allowance({}, 424), 1.0)
        self.assertEqual(shelf_allowance({"bass": -27.5}, 424), 1.0)
        self.assertAlmostEqual(shelf_allowance({"bass": -15}, 424), 0.5)
        self.assertEqual(shelf_allowance({"bass": -9}, 424), 0.0)
        self.assertEqual(shelf_allowance({"mid": -5}, 424), 1.0)   # above the shelf

    def test_the_shelf_keeps_half_its_lift_at_full_volume(self):
        fit = optimize_peq(self.measurement(self.rolled_off(250)), "neutral",
                           internal_mic=False, bass="full")
        gains = [speaker_calibrate.dynamic_bass_controls(fit, volume)["bs_l:Gain"]
                 for volume in (-20.0, -3.0, -1.5, 0.0)]
        self.assertEqual(gains, [3.0, 3.0, 2.25, 1.5])

    def shelf_gains(self, harmonics, volumes=(-20.0, -3.0, -1.5, 0.0)):
        measurement = self.measurement(self.rolled_off(250))
        for channel in measurement["channels"]:
            channel["harmonic_bands_db"] = dict(harmonics)
        fit = optimize_peq(measurement, "neutral", internal_mic=True, bass="full")
        return [speaker_calibrate.dynamic_bass_controls(fit, volume)["bs_l:Gain"] for volume in volumes]

    def test_distortion_measured_at_full_volume_only_takes_lift_away_there(self):
        # A Slimbook Executive 14, three calibrations in one afternoon: the
        # same speakers read 16, 17 and 43 percent with the sweep at another
        # level.  What you hear at an ordinary volume is the same 3 dB each time.
        for low_mid, at_full_volume in ((-18.04, 1.206), (-15.46, 0.819), (-14.39, 0.659), (-7.3, 0.0)):
            with self.subTest(low_mid):
                gains = self.shelf_gains({"low_mid": low_mid, "mid": -32.5})
                self.assertEqual(gains[:2], [3.0, 3.0])
                self.assertAlmostEqual(gains[3], at_full_volume, places=2)
                self.assertTrue(gains[3] <= gains[2] <= 3.0, gains)

    def test_the_shelf_never_drives_distorting_speakers_harder_than_full_volume_does(self):
        # Volume plus lift, in the band the shelf lifts: with nothing left at
        # full volume it stays at or under what full volume plays without it.
        volumes = (-6.0, -3.0, -2.0, -1.0, 0.0)
        for volume, gain in zip(volumes, self.shelf_gains({"low_mid": -8.0}, volumes)):
            self.assertLessEqual(volume + gain, 0.001, (volume, gain))

    def test_unreliable_capture_changes_the_trusted_fraction(self):
        m = self.measurement(self.rolled_off(250), uncertainty=3)
        fit = optimize_peq(m, "neutral", internal_mic=False)
        self.assertEqual(fit["measurement_evidence"]["trusted_percent"], 0)
        m = self.measurement(self.rolled_off(250))
        m["level_search"] = {"linearity": {"verdict": "compressed"}}
        fit = optimize_peq(m, "neutral", internal_mic=False, bass="full")
        self.assertEqual(fit["measurement_evidence"]["trusted_percent"], 0)
        self.assertEqual(fit["bass_shelf"]["gain_db"], 0)
        self.assertFalse(any(d["permitted"] for d in fit["boost_decisions"]))

    def test_dynamic_shelf_is_independent_of_loudness_and_modeled_for_checks(self):
        h = speaker_calibrate
        m = self.measurement(self.rolled_off(250))
        fit = optimize_peq(m, "neutral", internal_mic=True, bass="full")
        profile = {"fit": fit, "measurement": m, "loudness_compensation": "off"}
        self.assertTrue(h.needs_volume_tracker(profile))
        for volume, gain in ((-18, 3), (-3, 3), (-1.5, 2.25), (0, 1.5), (3, 1.5)):
            controls = h.graph_controls(fit, sink_volume_db=volume)
            self.assertEqual(controls["bs_l:Gain"], gain)
            self.assertEqual(controls["bs_r:Gain"], gain)
            self.assertEqual(controls["loudcomp:enabled"], 0)
            self.assertEqual(controls["limiter:g_in"], fit["input_gain_linear"])
        with mock.patch.object(h, "np", np, create=True):
            checked = h.fit_at_shelf_fraction(profile, 0)
        np.testing.assert_allclose(checked["predicted_response_db"],
                                   fit["variants"]["normal/protected"]["predicted_response_db"], atol=0.002)
        self.assertEqual(fit["bass_shelf"]["gain_db"], 3)
        self.assertFalse(h.needs_volume_tracker({"fit": dict(fit, bass_shelf=None)}))

    def shouting_midrange(self):
        """Small speakers: no bass, and a midrange hump the fit has to cut deeply."""
        response = self.rolled_off(300, slope_db_per_octave=18.0)
        return response + 16.0 * np.exp(-0.5 * (np.log2(self.frequencies / 1000.0) / 0.45) ** 2)

    def obedient_check(self, profile, fraction):
        """A check of speakers that do exactly what the filters ask, against both predictions."""
        h = speaker_calibrate
        with mock.patch.object(h, "np", np, create=True):
            checked = h.fit_as_checked(profile, fraction)
            stored = h.fit_at_shelf_fraction(profile, fraction)
        level = profile["measurement"].get("positions", {}).get(
            "center_level_dbfs", profile["measurement"]["level_dbfs"])
        heard = np.asarray(level) + np.asarray(stored["correction_response_db"])
        return [verification_report(self.frequencies, heard, None, fit, self.frequencies)
                for fit in (checked, dict(stored, measured_smoothed_db=checked["measured_smoothed_db"]))]

    def test_a_check_of_speakers_that_obey_the_filters_reads_on_plan(self):
        m = self.measurement(self.shouting_midrange())
        fit = optimize_peq(m, "neutral", internal_mic=False)
        self.assertLess(min(fit["correction_response_db"]), -6.0)
        exact, as_fitted = self.obedient_check({"fit": fit, "measurement": m}, 1)
        self.assertEqual(exact["verdict"], "pass", exact["notes"])
        self.assertLess(exact["model_error_db"]["rms"], 0.05)
        self.assertAlmostEqual(exact["target_error_db"]["planned"],
                               exact["target_error_db"]["measured"], delta=0.02)
        # The fit's own prediction corrects the smoothed measurement, where
        # the hump still spills over its neighbours: the same obedient
        # speakers read more than a decibel off that plan.
        self.assertGreater(as_fitted["model_error_db"]["rms"], 1.0)
        self.assertGreater(abs(as_fitted["target_error_db"]["planned"]
                               - as_fitted["target_error_db"]["measured"]), 0.3)

    def test_the_plan_of_a_check_follows_the_shelf_that_was_audible(self):
        m = self.measurement(self.shouting_midrange())
        fit = optimize_peq(m, "neutral", internal_mic=False, bass="full")
        self.assertGreater(fit["bass_shelf"]["gain_db"], 1.0)
        for fraction in (0.25, 1):
            exact, _ = self.obedient_check({"fit": fit, "measurement": m}, fraction)
            self.assertLess(exact["model_error_db"]["rms"], 0.05, fraction)

    def test_a_center_check_is_planned_from_the_center_measurement(self):
        h = speaker_calibrate
        m = self.measurement(self.shouting_midrange())
        fit = optimize_peq(m, "neutral", internal_mic=False)
        center = np.asarray(m["level_dbfs"]) + 3.0 * np.sin(np.log2(self.frequencies / 80.0))
        m["positions"] = {"order": ["center", "left", "right"], "center_level_dbfs": center.tolist()}
        profile = {"fit": fit, "measurement": m}
        with mock.patch.object(h, "np", np, create=True):
            checked = h.fit_as_checked(profile, 1)
        np.testing.assert_allclose(checked["measured_smoothed_db"],
                                   perceptual_smooth(self.frequencies, center))
        exact, _ = self.obedient_check(profile, 1)
        self.assertLess(exact["model_error_db"]["rms"], 0.05)

    def test_a_profile_without_its_raw_measurement_keeps_the_stored_plan(self):
        h = speaker_calibrate
        m = self.measurement(self.shouting_midrange())
        fit = optimize_peq(m, "neutral", internal_mic=False)
        for level in (None, m["level_dbfs"][:-1], [float("nan")] * self.frequencies.size):
            bare = {key: value for key, value in m.items() if key != "level_dbfs"}
            if level is not None:
                bare["level_dbfs"] = level
            with mock.patch.object(h, "np", np, create=True):
                checked = h.fit_as_checked({"fit": fit, "measurement": bare}, 1)
            self.assertEqual(checked["predicted_response_db"], fit["predicted_response_db"])

    def test_full_bass_adds_a_paid_for_shelf_at_the_knee(self):
        response = np.full(self.frequencies.size, -30.0)
        # A speaker that gives up below 400 Hz: 12 dB/octave roll-off.
        low = self.frequencies < 400.0
        response[low] -= 12.0 * np.log2(400.0 / self.frequencies[low])
        normal = optimize_peq(self.measurement(response), "neutral", internal_mic=True)
        full = optimize_peq(
            self.measurement(response), "neutral", internal_mic=True, bass="full"
        )
        self.assertIsNone(normal["bass_shelf"])
        shelf = full["bass_shelf"]
        self.assertEqual(shelf["gain_db"], 3.0)
        self.assertGreaterEqual(shelf["frequency_hz"], 150.0)
        self.assertLessEqual(shelf["frequency_hz"], 600.0)
        # Clear of the high-pass, or the lift would land where it was removed.
        self.assertGreater(shelf["frequency_hz"], full["highpass"]["frequency_hz"] * 2.0)
        self.assertEqual(full["gains_db"], normal["gains_db"])
        at = lambda result, hz: float(np.interp(
            np.log(hz), np.log(self.frequencies), result["correction_response_db"]
        ))
        self.assertAlmostEqual(at(full, 100) - at(normal, 100), 3.0, delta=0.4)
        self.assertAlmostEqual(at(full, 5000) - at(normal, 5000), 0.0, delta=0.1)
        # The shelf is a positive correction, so headroom and input trim pay for
        # it.  The high-pass cancels the part of it that sits below the
        # speaker's limit, so what is paid for is only the audible part.
        self.assertGreater(full["headroom_db"], normal["headroom_db"])
        self.assertLess(full["input_gain_linear"], normal["input_gain_linear"])

    def test_rising_treble_is_handled_by_a_high_shelf(self):
        response = np.full(self.frequencies.size, -30.0)
        high = self.frequencies > 2000.0
        response[high] += 6.0 * np.log2(self.frequencies[high] / 2000.0)
        result = optimize_peq(self.measurement(response), "neutral", internal_mic=False)
        shelves = [item for item in result["filters"] if item["type"] == "highshelf"]
        self.assertEqual(len(shelves), 1, result["filters"])
        self.assertLess(shelves[0]["gain_db"], -2.0)
        self.assertLessEqual(result["filter_count"], 3)
        at = lambda hz: float(np.interp(
            np.log(hz), np.log(self.frequencies), result["correction_response_db"]
        ))
        self.assertLess(at(12_000), -4.0)
        self.assertGreater(at(1000), -1.5)

    def test_deep_hump_uses_one_deep_cut_within_the_total_limit(self):
        response = np.full(self.frequencies.size, -30.0)
        response += 14.0 * np.exp(-0.5 * (np.log2(self.frequencies / 1000.0) / 0.45) ** 2)
        result = optimize_peq(self.measurement(response), "neutral", internal_mic=True)
        deepest = min(result["gains_db"])
        self.assertLess(deepest, -6.5)
        self.assertGreaterEqual(deepest, -12.0)
        self.assertLessEqual(result["filter_count"], 4, result["filters"])
        # Sections may share a hump, but they must not pile onto one frequency.
        cuts = [item["frequency_hz"] for item in result["filters"]
                if item["type"] == "peaking" and item["gain_db"] < -1.0]
        spacing = [abs(np.log2(a / b)) for i, a in enumerate(cuts) for b in cuts[i + 1:]]
        if spacing:
            self.assertGreaterEqual(min(spacing), 0.25, result["filters"])
        limit = np.asarray(result["total_cut_limit_db"])
        correction = np.asarray(result["correction_response_db"])
        self.assertGreaterEqual(float(np.min(correction - limit)), -0.5)
        self.assertLess(result["weighted_rmse_after_db"], result["weighted_rmse_before_db"] / 2.0)

    def test_graph_routes_shelves_and_the_bass_shelf_to_their_slots(self):
        fit = {
            "filters": [
                {"type": "lowshelf", "frequency_hz": 300, "q": 0.7, "gain_db": -3.0},
                {"type": "peaking", "frequency_hz": 1000, "q": 1.0, "gain_db": -2.5},
                {"type": "highshelf", "frequency_hz": 4000, "q": 0.8, "gain_db": -4.0},
            ],
            "bass_shelf": {"frequency_hz": 500, "q": 0.707, "gain_db": 3.0},
            "input_gain_linear": 0.5,
        }
        controls = speaker_calibrate.graph_controls(fit)
        self.assertEqual(controls["ls_l:Freq"], 300.0)
        self.assertEqual(controls["ls_r:Gain"], -3.0)
        self.assertEqual(controls["bs_l:Freq"], 500.0)
        self.assertEqual(controls["bs_r:Gain"], 3.0)
        self.assertEqual(controls["p1_l:Freq"], 1000.0)
        self.assertEqual(controls["p2_l:Gain"], 0.0)
        self.assertEqual(controls["hs_l:Freq"], 4000.0)
        self.assertEqual(controls["hs_r:Gain"], -4.0)
        graph = speaker_calibrate.filter_config("alsa_output.synthetic", fit)
        self.assertIn('name = bs_l label = bq_lowshelf control = { "Freq" = 500 "Q" = 0.707 "Gain" = 3 }', graph)
        # A 0.10.0 profile stored the bass shelf as low_shelf.
        legacy = {"centers_hz": [1000], "q": [1.0], "gains_db": [-2.5],
                  "low_shelf": {"frequency_hz": 500, "q": 0.707, "gain_db": 3.0},
                  "input_gain_linear": 0.5}
        legacy_controls = speaker_calibrate.graph_controls(legacy)
        self.assertEqual(legacy_controls["bs_l:Gain"], 3.0)
        self.assertEqual(legacy_controls["ls_l:Gain"], 0.0)

    def test_loudness_modes_pay_back_a_capped_share_of_the_loss(self):
        self.assertEqual(loudness_makeup_db(4.0, "protected"), 0.0)
        self.assertEqual(loudness_makeup_db(4.0, "balanced"), 2.0)
        self.assertEqual(loudness_makeup_db(4.0, "matched"), 4.0)
        self.assertEqual(loudness_makeup_db(9.0, "matched"), MAKEUP_CAP_DB)
        self.assertEqual(loudness_makeup_db(9.0, "balanced"), MAKEUP_CAP_DB / 2.0)
        self.assertEqual(loudness_makeup_db(-3.0, "matched"), 0.0)
        flat = np.zeros(self.frequencies.size)
        cut = flat.copy()
        cut[(self.frequencies > 600) & (self.frequencies < 1500)] -= 10.0
        self.assertGreater(
            pink_loudness_db(self.frequencies, flat) - pink_loudness_db(self.frequencies, cut),
            1.0,
        )

    def test_matched_loudness_raises_input_gain_by_the_estimated_loss(self):
        # A loud hump the optimizer will cut, so the corrected speaker loses loudness.
        response = np.full(self.frequencies.size, -30.0)
        response[(self.frequencies > 600) & (self.frequencies < 1500)] += 9.0
        protected = optimize_peq(self.measurement(response), "neutral", internal_mic=True)
        matched = optimize_peq(
            self.measurement(response), "neutral", internal_mic=True, loudness="matched"
        )
        self.assertEqual(protected["makeup_db"], 0.0)
        self.assertGreater(matched["loudness_loss_db"], 0.5)
        self.assertEqual(matched["makeup_db"], min(MAKEUP_CAP_DB, matched["loudness_loss_db"]))
        self.assertEqual(matched["gains_db"], protected["gains_db"])
        expected = 10.0 ** ((matched["makeup_db"] - matched["headroom_db"]) / 20.0)
        self.assertAlmostEqual(matched["input_gain_linear"], expected, places=5)
        self.assertGreater(matched["input_gain_linear"], protected["input_gain_linear"])

    def test_flat_response_is_solved_with_cuts_not_boosts(self):
        response = np.full(self.frequencies.size, -30.0)
        result = optimize_peq(
            self.measurement(response), "neutral", internal_mic=True
        )
        self.assertEqual(result["actual_maximum_boost_db"], 0.0)
        self.assertTrue(any(gain < -0.5 for gain in result["gains_db"]))
        self.assertLess(result["weighted_rmse_after_db"], result["weighted_rmse_before_db"])
        self.assertTrue(all(
            gain >= limit for gain, limit
            in zip(result["gains_db"], result["cut_limits_db"])
        ))

    def test_uncertain_dip_is_never_boosted(self):
        response = -30.0 - 7.0 * np.exp(
            -0.5 * (np.log2(self.frequencies / 1600.0) / 0.3) ** 2
        )
        result = optimize_peq(
            self.measurement(response, uncertainty=2.5, calibrated=True),
            "neutral",
            internal_mic=False,
        )
        self.assertEqual(result["actual_maximum_boost_db"], 0.0)
        decision = next(
            item for item in result["boost_decisions"]
            if item["center_hz"] == 1600
        )
        self.assertFalse(decision["permitted"])

    def test_reliable_broad_deficit_allows_only_a_bounded_boost(self):
        response = -30.0 - 5.0 * np.exp(
            -0.5 * (np.log2(self.frequencies / 1600.0) / 0.3) ** 2
        )
        result = optimize_peq(
            self.measurement(response, calibrated=True),
            "neutral",
            internal_mic=False,
        )
        positive = [
            item for item in result["filters"] if item["gain_db"] > 0.0
        ]
        self.assertEqual(len(positive), 1)
        boost_filter = positive[0]
        boost = boost_filter["gain_db"]
        self.assertAlmostEqual(boost_filter["frequency_hz"], 1600.0, delta=250.0)
        # Peak-weighted smoothing fills part of a dip on purpose, so the
        # boost it earns is smaller than the raw depth would suggest.
        self.assertGreater(boost, 0.4)
        self.assertLessEqual(boost, result["maximum_allowed_boost_db"])

    def test_input_trim_covers_positive_filter_peak_plus_limiter_margin(self):
        response = -30.0 - 5.0 * np.exp(
            -0.5 * (np.log2(self.frequencies / 1600.0) / 0.3) ** 2
        )
        result = optimize_peq(
            self.measurement(response, calibrated=True),
            "neutral",
            internal_mic=False,
        )
        correction_peak = max(0.0, max(result["correction_response_db"]))
        self.assertGreaterEqual(result["headroom_db"] + 0.011, correction_peak + 1.0)
        expected_gain = 10.0 ** (-result["headroom_db"] / 20.0)
        self.assertAlmostEqual(result["input_gain_linear"], expected_gain, places=5)

    def test_pipewire_graph_uses_optimizer_bands_and_headroom(self):
        fit = {
            "centers_hz": [1000, 2500],
            "q": [1.0, 1.2],
            "gains_db": [-2.5, 0.75],
            "input_gain_linear": 0.812345,
        }
        graph = speaker_calibrate.filter_config("alsa_output.synthetic", fit)
        self.assertIn('"Freq" = 1000 "Q" = 1 "Gain" = -2.5', graph)
        self.assertIn('"Freq" = 2500 "Q" = 1.2 "Gain" = 0.75', graph)
        self.assertIn('"g_in" = 0.812345', graph)
        # One ASCII name everywhere: pactl's JSON output renders any non-ASCII
        # string as "(null)", which Omarchy's switcher then shows (issue #1).
        self.assertTrue(graph.isascii())
        self.assertIn('node.description = "Calibrated Speakers"', graph)
        self.assertIn('media.name = "Calibrated Speakers"', graph)
        capture = graph[graph.index("capture.props"):graph.index("playback.props")]
        self.assertIn('node.nick = "Calibrated Speakers"', capture)
        self.assertIn('node.description = "Calibrated Speakers"', capture)
        self.assertNotIn("Protected", graph)
        # The graph keeps its full fixed shape so profiles can be applied live.
        self.assertIn('name = p12_l label = bq_peaking', graph)
        self.assertIn('name = ls_r label = bq_lowshelf', graph)
        self.assertIn('name = hs_r label = bq_highshelf', graph)
        self.assertIn('{ output = "hs_r:Out" input = "bal_r:In" }', graph)
        self.assertIn('{ output = "bal_r:Out" input = "limiter:in_r" }', graph)
        self.assertIn('name = bal_l label = linear control = { "Mult" = 1 "Add" = 0 }', graph)

    def test_the_limiter_does_not_follow_a_bass_cycle(self):
        # One cycle of 60 Hz lasts 17 ms.  On LSP's default 5 ms the limiter's
        # gain rides the waveform and modulates everything played with it,
        # which was heard as clipping with a player at 120 %.  Lookahead and
        # attack go together: the attack cannot outrun the lookahead.  Ten
        # milliseconds cured 60 Hz and did nothing for 100 Hz, whose cycle is
        # exactly that long; fifteen covers the bass range, measured with a
        # microphone in front of the speakers.
        timing = speaker_calibrate.limiter_timing_controls()
        self.assertEqual(timing, {"limiter:lk": 15.0, "limiter:at": 15.0})
        self.assertGreater(timing["limiter:lk"], 1000.0 / 80.0)      # longer than a cycle of 80 Hz
        self.assertEqual(timing["limiter:lk"], timing["limiter:at"])
        fit = {"centers_hz": [1000], "q": [1.0], "gains_db": [-2.0], "input_gain_linear": 0.8}
        graph = speaker_calibrate.filter_config("alsa_output.pci-test.analog-stereo", fit)
        limiter = graph[graph.index("limiter_stereo"):]
        limiter = limiter[:limiter.index("}")]
        for setting in ('"lk" = 15.0', '"at" = 15.0', '"alr" = 0', '"boost" = 0', '"th" = 0.891'):
            self.assertIn(setting, limiter)
        # The slow level regulation would clean it up too, by turning everything down.
        self.assertNotIn('"alr" = 1', graph)

    def test_a_running_graph_gets_the_timing_from_the_tracker_s_first_write(self):
        tracker_source = (Path(speaker_calibrate.__file__).parent / "loudness-tracker.py").read_text()
        first = tracker_source[tracker_source.index("        else:\n            # The first write after a start"):]
        first = first[:first.index("for index, controls in enumerate(writes):")]
        self.assertIn("limiter_timing_controls", first)
        self.assertIn("writes = [dict(target, **timing)]", first)

    def test_graph_controls_fill_every_fixed_slot(self):
        fit = {
            "centers_hz": [1000, 2500],
            "q": [1.0, 1.2],
            "gains_db": [-2.5, 0.75],
            "input_gain_linear": 0.812345,
        }
        controls = speaker_calibrate.graph_controls(fit)
        slots = speaker_calibrate.PEAKING_SLOTS
        # Per channel: two high-passes, three shelves, the parametric slots,
        # and the balance trim's two controls; plus the limiter's input gain
        # and the compensator's six, which are not per channel.
        # ... plus the deep-bass path: three corners, a gain and its offset per channel,
        # and the limiter's lookahead and attack.
        self.assertEqual(len(controls), 2 * (2 * 2 + 3 + 3 + 3 * slots + 3 + 2) + 1 + 6 + 10 + 2)
        self.assertEqual(controls["limiter:lk"], 15.0)
        self.assertEqual(controls["limiter:at"], 15.0)
        self.assertEqual(controls["bs_l:Gain"], 0.0)
        self.assertEqual(controls["bal_l:Mult"], 1.0)
        self.assertEqual(controls["bal_r:Add"], 0.0)
        self.assertEqual(controls["p1_l:Freq"], 1000.0)
        self.assertEqual(controls["p2_r:Gain"], 0.75)
        self.assertEqual(controls["p3_l:Gain"], 0.0)
        self.assertEqual(controls[f"p{slots}_r:Gain"], 0.0)
        self.assertEqual(controls["ls_l:Gain"], 0.0)
        self.assertEqual(controls["hs_r:Gain"], 0.0)
        self.assertEqual(controls["hp1_l:Freq"], 55.0)
        self.assertEqual(controls["limiter:g_in"], 0.812345)
        with self.assertRaises(ValueError):
            speaker_calibrate.graph_controls({
                "centers_hz": [1000] * (slots + 1),
                "q": [1.0] * (slots + 1),
                "gains_db": [-1.0] * (slots + 1),
                "input_gain_linear": 1.0,
            })

    def test_graph_parks_the_second_highpass_when_one_stage_is_enough(self):
        base = {"centers_hz": [1000], "q": [1.0], "gains_db": [-2.0], "input_gain_linear": 0.9}
        one = speaker_calibrate.graph_controls(dict(
            base, highpass={"frequency_hz": 160.0, "q": 0.707, "stages": 1}))
        self.assertEqual(one["hp1_l:Freq"], 160.0)
        self.assertEqual(one["hp2_l:Freq"], speaker_calibrate.PARKED_HIGHPASS_HZ)
        self.assertEqual(one["hp2_r:Freq"], speaker_calibrate.PARKED_HIGHPASS_HZ)
        two = speaker_calibrate.graph_controls(dict(
            base, highpass={"frequency_hz": 80.0, "q": 0.707, "stages": 2}))
        self.assertEqual(two["hp1_r:Freq"], 80.0)
        self.assertEqual(two["hp2_r:Freq"], 80.0)
        # A profile from before the high-pass was measured keeps its old chain.
        legacy = speaker_calibrate.graph_controls(base)
        self.assertEqual(legacy["hp1_l:Freq"], speaker_calibrate.DEFAULT_HIGHPASS_HZ)
        self.assertEqual(legacy["hp2_l:Freq"], speaker_calibrate.DEFAULT_HIGHPASS_HZ)

    def test_optimizer_payload_is_json_serializable(self):
        response = np.full(self.frequencies.size, -30.0)
        result = optimize_peq(
            self.measurement(response), "neutral", internal_mic=True
        )
        encoded = json.dumps(result)
        self.assertIn('"boost_decisions"', encoded)

    def test_broad_peak_uses_one_adaptive_filter_at_the_problem_frequency(self):
        target = pleasant_in_room_target(self.frequencies, "neutral") - 30.0
        response = target + 5.0 * np.exp(
            -0.5 * (np.log2(self.frequencies / 1100.0) / 0.38) ** 2
        )
        result = optimize_peq(
            self.measurement(response, repeat_curves=[response, response]),
            "neutral",
            internal_mic=True,
        )
        self.assertEqual(result["filter_count"], 1)
        self.assertAlmostEqual(result["centers_hz"][0], 1100.0, delta=150.0)
        self.assertLess(result["gains_db"][0], -2.0)
        self.assertEqual(result["cross_validation"]["mode"], "repeat-holdout")

    def test_two_separated_peaks_use_two_filters_not_a_dense_fixed_grid(self):
        target = pleasant_in_room_target(self.frequencies, "neutral") - 30.0
        response = (
            target
            + 4.0 * np.exp(-0.5 * (np.log2(self.frequencies / 700.0) / 0.30) ** 2)
            + 5.0 * np.exp(-0.5 * (np.log2(self.frequencies / 4000.0) / 0.28) ** 2)
        )
        result = optimize_peq(
            self.measurement(response, repeat_curves=[response, response]),
            "neutral",
            internal_mic=True,
        )
        self.assertEqual(result["filter_count"], 2)
        self.assertAlmostEqual(result["centers_hz"][0], 700.0, delta=120.0)
        self.assertAlmostEqual(result["centers_hz"][1], 4000.0, delta=350.0)

    def test_filter_seen_only_in_training_repeat_is_rejected(self):
        target = pleasant_in_room_target(self.frequencies, "neutral") - 30.0
        contaminated = target + 5.0 * np.exp(
            -0.5 * (np.log2(self.frequencies / 1800.0) / 0.12) ** 2
        )
        aggregate = np.median(np.vstack((contaminated, target)), axis=0)
        result = optimize_peq(
            self.measurement(
                aggregate, repeat_curves=[contaminated, target]
            ),
            "neutral",
            internal_mic=True,
        )
        self.assertEqual(result["filter_count"], 0)
        self.assertLessEqual(
            result["cross_validation"]["rmse_after_db"],
            result["cross_validation"]["rmse_before_db"] + 0.01,
        )

    def test_calibrated_external_mic_may_use_narrower_filter(self):
        target = pleasant_in_room_target(self.frequencies, "neutral") - 30.0
        response = target + 5.0 * np.exp(
            -0.5 * (np.log2(self.frequencies / 1800.0) / 0.10) ** 2
        )
        result = optimize_peq(
            self.measurement(
                response, calibrated=True, repeat_curves=[response, response]
            ),
            "neutral",
            internal_mic=False,
        )
        self.assertEqual(result["filter_count"], 1)
        self.assertGreater(result["q"][0], 2.0)
        self.assertLessEqual(result["q"][0], 4.0)


class CompareToggleTests(unittest.TestCase):
    def test_load_profile_requires_filters_and_a_speaker(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "profile.json"
            path.write_text(json.dumps({"speaker": {"name": "alsa_output.x"}, "fit": None}))
            self.assertIsNone(speaker_calibrate.load_profile(path))
            path.write_text(json.dumps({
                "speaker": {"name": "alsa_output.x"},
                "fit": {"centers_hz": [1000], "q": [1.0], "gains_db": [-1.0], "input_gain_linear": 1.0},
            }))
            self.assertIsNotNone(speaker_calibrate.load_profile(path))
            self.assertIsNone(speaker_calibrate.load_profile(Path(folder) / "missing.json"))

    def test_profile_summary_labels_a_saved_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "profile.json"
            path.write_text(json.dumps({
                "created_at": "2026-09-08T20:00:00+00:00",
                "voicing": "neutral",
                "fit": {"filter_count": 4},
                "plugin_version": "0.8.0",
            }))
            summary = speaker_calibrate.profile_summary(path)
            self.assertEqual(summary["label"], "2026-09-08 20:00 · external mic · 4 filters · flat · normal bass · protected")
            self.assertEqual(summary["plugin_version"], "0.8.0")
            self.assertIsNone(speaker_calibrate.profile_summary(Path(folder) / "missing.json"))


class BypassTests(unittest.TestCase):
    def test_bypass_regenerates_an_old_graph_before_zeroing_it(self):
        module = speaker_calibrate
        saved = {name: getattr(module, name) for name in (
            "DATA", "PROFILE", "PREVIOUS_PROFILE", "COMPARE_STATE", "FRAGMENT",
            "service_active", "apply_controls_live", "activate_profile", "restart_tuning",
        )}
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            module.DATA = base
            module.PROFILE = base / "active-profile.json"
            module.PREVIOUS_PROFILE = base / "previous-profile.json"
            module.COMPARE_STATE = base / "compare-state.json"
            module.FRAGMENT = base / "90-tuning.conf"
            module.PROFILE.write_text(json.dumps({
                "speaker": {"name": "alsa_output.x"}, "voicing": "warm",
                "fit": {"centers_hz": [1000], "q": [1.0], "gains_db": [-3.0], "input_gain_linear": 0.9},
            }))
            applied = []
            attempts = {"count": 0}
            def fake_apply(controls):
                attempts["count"] += 1
                applied.append(controls)
                return attempts["count"] > 1   # the old-shape graph refuses the first time
            activated = []
            def fake_activate(profile):
                activated.append(profile["speaker"]["name"])
                return "restart"
            try:
                module.service_active = lambda: True
                module.apply_controls_live = fake_apply
                module.activate_profile = fake_activate
                module.restart_tuning = lambda: (_ for _ in ()).throw(AssertionError("no bare restart"))
                payload = module.bypass_toggle()
            finally:
                for name, value in saved.items():
                    setattr(module, name, value)
            self.assertTrue(payload["bypass"])
            self.assertEqual(payload["method"], "restart")
            self.assertEqual(activated, ["alsa_output.x"])
            self.assertEqual(attempts["count"], 2)
            self.assertEqual(applied[-1]["limiter:g_in"], 1.0)
            self.assertEqual(applied[-1]["hp1_l:Freq"], 10.0)

    def test_the_plain_speakers_are_matched_to_the_correction(self):
        # Cuts cost 13 dB of loudness and 4.4 dB was added back, so the
        # correction plays 8.6 dB below the raw speaker.
        self.assertAlmostEqual(
            bypass_level_match_db({"loudness_loss_db": 13.0, "net_input_gain_db": 4.4}),
            -8.6, places=2,
        )
        # Protected mode gives back nothing, so the gap is wider.
        self.assertAlmostEqual(
            bypass_level_match_db({"loudness_loss_db": 13.0, "net_input_gain_db": -1.0}),
            -14.0, places=2,
        )

    def test_the_plain_speakers_are_never_turned_up(self):
        # A correction that ends up louder than the raw speaker cannot be
        # matched by boosting the raw signal, which has no headroom to give.
        self.assertEqual(
            bypass_level_match_db({"loudness_loss_db": 0.5, "net_input_gain_db": 5.0}), 0.0
        )

    def test_an_absurd_match_is_floored(self):
        self.assertEqual(
            bypass_level_match_db({"loudness_loss_db": 60.0, "net_input_gain_db": 0.0}),
            BYPASS_MATCH_FLOOR_DB,
        )

    def test_a_profile_from_before_this_is_left_at_unity(self):
        self.assertEqual(bypass_level_match_db({"headroom_db": 1.0}), -1.0)
        self.assertEqual(bypass_level_match_db({}), -1.0)

    def test_the_match_reaches_the_graph_as_input_gain(self):
        controls = speaker_calibrate.transparent_controls(
            level_match_db=-8.6
        )
        self.assertAlmostEqual(controls["limiter:g_in"], 10 ** (-8.6 / 20.0), places=5)
        # Everything else is still flat, so only the level differs.
        for name, value in controls.items():
            if name.endswith(":Gain"):
                self.assertEqual(value, 0.0, name)

    def test_a_measurement_flattens_without_the_match(self):
        # The speaker has to be measured as it is, not as the correction
        # leaves it, so the flattening used for a calibration is unity.
        controls = speaker_calibrate.transparent_controls()
        self.assertEqual(controls["limiter:g_in"], 1.0)

    def test_transparent_controls_pass_audio_through(self):
        controls = speaker_calibrate.transparent_controls()
        self.assertEqual(controls["limiter:g_in"], 1.0)
        for name, value in controls.items():
            if name.endswith(":Gain"):
                self.assertEqual(value, 0.0, name)
            if name.startswith("hp") and name.endswith(":Freq"):
                self.assertEqual(value, 10.0, name)
        self.assertEqual(set(controls), set(speaker_calibrate.graph_controls(
            {"filters": [], "input_gain_linear": 1.0}
        )))


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.frequencies = np.geomspace(80.0, 16_000.0, 240)
        # A speaker with one fat resonance at 4 kHz, outside the 250-2000 Hz
        # band the curves are level-aligned on, so the bump cannot move the
        # alignment and hide itself.
        self.bump = 14.0 * np.exp(
            -0.5 * (np.log2(self.frequencies / 4000.0) / 0.5) ** 2
        )
        self.target = np.full(self.frequencies.size, -20.0)
        self.original = self.target + self.bump
        self.predicted = self.target.copy()

    def fit(self, highpass_hz=100.0):
        return {
            "measured_smoothed_db": self.original.tolist(),
            "predicted_response_db": self.predicted.tolist(),
            "target": {"aligned_db": self.target.tolist()},
            "highpass": {"frequency_hz": highpass_hz, "stages": 1},
        }

    def report(self, verified, snr=None, frequencies=None):
        grid = self.frequencies if frequencies is None else frequencies
        return verification_report(grid, verified, snr, self.fit(), self.frequencies)

    def test_a_correction_that_landed_passes(self):
        report = self.report(self.predicted)
        self.assertEqual(report["verdict"], "pass", report["notes"])
        self.assertLess(report["model_error_db"]["rms"], 0.2)
        errors = report["target_error_db"]
        self.assertGreater(errors["before"], 2.0)
        self.assertLess(errors["measured"], 0.2)
        self.assertEqual(report["notes"], [])

    def test_filters_that_never_reached_the_speaker_fail(self):
        # The sweeps went somewhere uncorrected, so the resonance is still there.
        report = self.report(self.original)
        self.assertEqual(report["verdict"], "fail")
        self.assertGreater(report["model_error_db"]["rms"], 4.0)
        self.assertAlmostEqual(report["model_error_db"]["worst_hz"], 4000.0, delta=400.0)
        self.assertTrue(any("away from what the filters" in note for note in report["notes"]))

    def test_a_correction_that_made_it_worse_fails(self):
        report = self.report(self.target + 2.0 * self.bump)
        self.assertEqual(report["verdict"], "fail")
        errors = report["target_error_db"]
        self.assertGreater(errors["measured"], errors["before"])
        self.assertTrue(any("worse than the raw" in note for note in report["notes"]))

    def test_the_verdict_ignores_playback_level(self):
        quiet = self.report(self.predicted - 12.0)
        loud = self.report(self.predicted + 7.0)
        self.assertEqual(quiet["verdict"], "pass")
        self.assertEqual(loud["verdict"], "pass")
        self.assertAlmostEqual(quiet["model_error_db"]["rms"], loud["model_error_db"]["rms"], places=6)

    def test_a_small_miss_is_only_a_warning(self):
        report = self.report(self.predicted + 0.5 * self.bump)
        self.assertEqual(report["verdict"], "warning")
        self.assertTrue(any("differs from the plan" in note for note in report["notes"]))

    def test_the_check_reads_its_own_frequency_grid(self):
        coarse = np.geomspace(80.0, 16_000.0, 97)
        verified = np.interp(np.log(coarse), np.log(self.frequencies), self.predicted)
        report = self.report(verified, frequencies=coarse)
        self.assertEqual(report["verdict"], "pass")
        self.assertEqual(len(report["frequency_hz"]), coarse.size)

    def test_noisy_and_high_passed_bands_are_left_out(self):
        snr = np.full(self.frequencies.size, 30.0)
        snr[self.frequencies > 2000.0] = 1.0
        report = self.report(self.original, snr=snr)
        # The resonance sat entirely in the band the check could not hear, so
        # what remains agrees with the plan and no verdict is drawn from noise.
        self.assertEqual(report["verdict"], "pass")
        self.assertEqual(report["analysis_band_hz"][0], 160.0)
        self.assertLess(report["analysed_points"], self.frequencies.size)
        self.assertNotIn("treble", report["model_error_db"]["bands"])
        self.assertIn("low mid", report["model_error_db"]["bands"])

    def test_noise_cannot_earn_a_pass_or_trigger_refinement(self):
        report = self.report(self.predicted, snr=np.zeros_like(self.frequencies))
        self.assertEqual(report["verdict"], "inconclusive")
        self.assertEqual(report["analysed_points"], 0)
        self.assertFalse(any(report["usable"]))
        np.testing.assert_array_equal(refinement_residual(report, self.frequencies), 0)

    def test_the_high_pass_region_is_never_judged(self):
        report = verification_report(
            self.frequencies, self.predicted, None,
            dict(self.fit(), highpass={"frequency_hz": 400.0, "stages": 1}),
            self.frequencies,
        )
        self.assertEqual(report["analysis_band_hz"][0], 400.0)


class RawMeasurementTests(unittest.TestCase):
    def test_only_real_outputs_may_be_calibrated(self):
        self.assertTrue(speaker_calibrate.is_physical_sink("alsa_output.pci-0000_00_1f.3.analog-stereo"))
        self.assertFalse(speaker_calibrate.is_physical_sink(speaker_calibrate.VIRTUAL_SINK))
        self.assertFalse(speaker_calibrate.is_physical_sink("omarchy_speaker_tuning_output"))
        self.assertFalse(speaker_calibrate.is_physical_sink("bluez_output.AA_BB"))

    def test_calibrating_the_calibrated_sink_is_refused(self):
        with self.assertRaises(SystemExit) as raised:
            speaker_calibrate.build_profile(
                {"name": speaker_calibrate.VIRTUAL_SINK}, {"name": "alsa_input.x"}, 0, "warm"
            )
        self.assertIn("never the calibrated one", str(raised.exception))

    def test_the_filter_is_flattened_and_restored_around_a_measurement(self):
        module = speaker_calibrate
        saved = {name: getattr(module, name) for name in (
            "service_active", "tuning_node_id", "live_controls", "apply_controls_live",
            "compare_state", "transparent_controls",
        )}
        original_transparent = module.transparent_controls
        installed = module.graph_controls({
            "filters": [{"type": "peaking", "frequency_hz": 800.0, "q": 1.0, "gain_db": -6.0}],
            "input_gain_linear": 0.9,
        })
        applied = []
        try:
            module.service_active = lambda: True
            module.tuning_node_id = lambda: 42
            module.compare_state = lambda: {"active": "current", "bypass": False}
            module.live_controls = lambda node_id: dict(installed, **{"limiter:grgv_l": 1.0})
            module.apply_controls_live = lambda controls: applied.append(dict(controls)) or True
            module.transparent_controls = lambda: original_transparent()
            with module.correction_silenced() as silenced:
                self.assertTrue(silenced)
                self.assertEqual(applied[-1]["p1_l:Gain"], 0.0)
                self.assertEqual(applied[-1]["limiter:g_in"], 1.0)
        finally:
            for name, value in saved.items():
                setattr(module, name, value)
        self.assertEqual(len(applied), 2)
        # Restored exactly, and never the read-only meter that was in the readback.
        self.assertEqual(applied[-1], installed)
        self.assertNotIn("limiter:grgv_l", applied[-1])

    def test_the_check_mutes_what_invents_sound_and_restores_it(self):
        module = speaker_calibrate
        saved = {name: getattr(module, name) for name in (
            "service_active", "tuning_node_id", "live_controls", "apply_controls_live",
        )}
        running = {
            "hp1_l:Freq": 195.8, "p1_l:Gain": -7.0, "limiter:g_in": 1.66,
            "hb_out_l:Mult": 2.830895, "hb_out_r:Mult": 2.830895, "hb_lp_l:Freq": 195.8,
            "hb_out_l:Add": -1.415448, "hb_out_r:Add": -1.415448,
            "loudcomp:enabled": 0.0,
        }
        applied = []
        try:
            module.service_active = lambda: True
            module.tuning_node_id = lambda: 7
            module.live_controls = lambda node_id: dict(running)
            module.apply_controls_live = lambda controls: applied.append(dict(controls)) or True
            with module.added_sound_silenced() as muted:
                self.assertTrue(muted)
        finally:
            for name, value in saved.items():
                setattr(module, name, value)
        self.assertEqual(len(applied), 2)
        self.assertEqual(applied[0]["hb_out_l:Mult"], 0.0)
        self.assertEqual(applied[0]["hb_out_r:Mult"], 0.0)
        # Only the deep-bass gain is touched: the filters under test stay as they are.
        self.assertNotIn("p1_l:Gain", applied[0])
        self.assertNotIn("limiter:g_in", applied[0])
        self.assertEqual(applied[1], {"hb_out_l:Mult": 2.830895, "hb_out_r:Mult": 2.830895,
                                      "hb_out_l:Add": -1.415448, "hb_out_r:Add": -1.415448})

    def test_check_refuses_an_unreadable_or_partially_muted_graph(self):
        h = speaker_calibrate
        apply = mock.Mock(side_effect=[False, True])
        with mock.patch.multiple(h, service_active=lambda: True, tuning_node_id=lambda: 7,
                                 live_controls=lambda node: {}, apply_controls_live=apply):
            with self.assertRaisesRegex(ValueError, "Cannot read"):
                with h.added_sound_silenced():
                    self.fail("A check cannot trust an unreadable graph")
            apply.assert_not_called()
            live = {"hb_out_l:Mult": 2.0, "hb_out_r:Mult": 2.0}
            with mock.patch.object(h, "live_controls", return_value=live):
                with self.assertRaisesRegex(ValueError, "disable playback effects"):
                    with h.added_sound_silenced():
                        self.fail("A partial update cannot be measured")
                apply.assert_called_with(live)

    def test_nothing_is_muted_when_nothing_is_inventing_sound(self):
        module = speaker_calibrate
        saved = {name: getattr(module, name) for name in (
            "service_active", "tuning_node_id", "live_controls", "apply_controls_live",
        )}
        touched = []
        try:
            module.service_active = lambda: True
            module.tuning_node_id = lambda: 7
            module.live_controls = lambda node_id: {
                "hb_out_l:Mult": 0.0, "hb_out_r:Mult": 0.0,
                "hb_out_l:Add": 0.0, "hb_out_r:Add": 0.0, "loudcomp:enabled": 0.0,
            }
            module.apply_controls_live = lambda controls: touched.append(controls) or True
            with module.added_sound_silenced() as muted:
                self.assertFalse(muted)
        finally:
            for name, value in saved.items():
                setattr(module, name, value)
        self.assertEqual(touched, [])

    def test_nothing_is_touched_when_the_tuning_is_not_running(self):
        module = speaker_calibrate
        saved = {"service_active": module.service_active, "apply_controls_live": module.apply_controls_live}
        touched = []
        try:
            module.service_active = lambda: False
            module.apply_controls_live = lambda controls: touched.append(controls) or True
            with module.correction_silenced() as silenced:
                self.assertFalse(silenced)
        finally:
            for name, value in saved.items():
                setattr(module, name, value)
        self.assertEqual(touched, [])


class RefinementTests(unittest.TestCase):
    def setUp(self):
        self.frequencies = np.geomspace(80.0, 16_000.0, 240)
        self.error = 6.0 * np.exp(-0.5 * (np.log2(self.frequencies / 1500.0) / 0.4) ** 2)

    def check(self, difference, *, uncertainty=None, usable=None):
        size = self.frequencies.size
        return {
            "frequency_hz": self.frequencies.tolist(),
            "verified_db": difference.tolist(),
            "predicted_db": np.zeros(size).tolist(),
            "uncertainty_db": (np.full(size, CHECK_REPEATABILITY_DB)
                               if uncertainty is None else uncertainty).tolist(),
            "usable": (np.ones(size, dtype=bool) if usable is None else usable).tolist(),
        }

    def test_smoothing_does_not_fill_unmeasured_gaps(self):
        usable = (self.frequencies < 1100) | (self.frequencies > 1600)
        residual = refinement_residual(self.check(self.error, usable=usable), self.frequencies)
        np.testing.assert_array_equal(residual[~usable], 0)

    def acoustic(self, response):
        return dict(self.check(response), measurement_quality={"accepted": True},
                    stale=False, verdict="pass", speaker_volume_db=-9,
                    target_db=np.zeros_like(response).tolist())

    def test_comparison_uses_one_target_and_ignores_level(self):
        old = self.acoustic(self.error)
        trial = self.acoustic(self.error * 0.6 + 9.0)
        trial["target_db"] = self.error.tolist()
        self.assertTrue(compare_checks(old, trial)["improved"])
        self.assertTrue(compare_checks(self.acoustic(self.error * 0.6), old)["worse"])
        self.assertFalse(compare_checks(old, self.acoustic(self.error - 3))["improved"])
        regression = self.acoustic(np.where(self.frequencies < 300, 2.0, 0.0))
        self.assertTrue(compare_checks(old, regression)["band_regression"])
        self.assertFalse(compare_checks(old, regression)["improved"])

    def test_comparison_rejects_unreliable_or_unmatched_checks(self):
        old = self.acoustic(self.error)
        trial = self.acoustic(self.error * 0.6)
        for change in (dict(stale=True), dict(speaker_volume_db=-15),
                       dict(usable=(self.frequencies > 1200).tolist()),
                       dict(measurement_quality={"accepted": False}),
                       dict(level_search={"linearity": {"verdict": "compressed"}}),
                       dict(frequency_hz=[800]), dict(verdict="inconclusive")):
            self.assertIsNone(compare_checks(old, dict(trial, **change)))

    def test_checks_whose_sweeps_played_at_different_levels_are_not_compared(self):
        # A Slimbook: one check at -13 dBFS, the next at -24 with 8 dB more
        # microphone gain, and its noisier bass read as a regression.
        old = dict(self.acoustic(self.error), level_search={"selected_level_dbfs": -13.0})
        trial = self.acoustic(self.error * 0.6)
        self.assertIsNone(compare_checks(old, dict(trial, level_search={"selected_level_dbfs": -24.0})))
        self.assertIsNone(compare_checks(dict(trial, level_search={"selected_level_dbfs": -24.0}), old))
        self.assertIsNone(compare_checks(old, dict(trial, level_search={"selected_level_dbfs": float("nan")})))
        self.assertTrue(compare_checks(old, dict(trial, level_search={"selected_level_dbfs": -11.2}))["improved"])
        # A check from before the level was kept is compared as it always was.
        self.assertTrue(compare_checks(old, dict(trial, level_search={}))["improved"])
        self.assertTrue(compare_checks(old, dict(trial, level_search={"selected_level_dbfs": True}))["improved"])

    def test_live_trial_restores_controls_and_only_commits_a_real_improvement(self):
        h = speaker_calibrate
        original = {"speaker": {"name": "alsa_output.test"}, "microphone": {"name": "mic"}}
        trial = dict(original, fit={}, measurement={"refinement": {}})
        controls = mock.Mock(return_value=True)
        measured = mock.Mock()
        install = mock.Mock()
        proposal = mock.Mock()
        with (tempfile.TemporaryDirectory() as folder, mock.patch.multiple(
                h, create=True, DATA=Path(folder), VERIFICATION=Path(folder)/"verification.json",
                load_profile=lambda path: original, refine_from_check=lambda persist: trial,
                load_verification=lambda: self.acoustic(self.error), compare_checks=compare_checks,
                speakers_at_base=lambda sinks: contextlib.nullcontext(),
                compare_state=lambda: {"bypass": False}, graph_kind=lambda: "calibrator",
                running_target=lambda: "alsa_output.test", service_active=lambda: True,
                sink_volume_db=lambda sink: -9, refuse_playing_speakers=lambda sinks: None,
                graph_controls=lambda *args, **kwargs: {"gain": 2}, tuning_node_id=lambda: 4,
                live_controls=lambda node: {"gain": 1}, apply_controls_live=controls,
                measure_check=measured, install_now=install, save_proposal=proposal)):
            measured.side_effect = ValueError("mic disconnected")
            with self.assertRaisesRegex(ValueError, "mic disconnected"):
                h.verified_refinement()
            self.assertEqual(controls.call_args_list, [mock.call({"gain": 2}), mock.call({"gain": 1})])
            measured.side_effect = None
            measured.return_value = self.acoustic(1.3 * self.error)
            self.assertTrue(h.verified_refinement()["unchanged"])
            controls.assert_called_with({"gain": 1})
            install.assert_not_called()
            proposal.assert_not_called()
            self.assertFalse(h.VERIFICATION.exists())
            measured.return_value = self.acoustic(0.5 * self.error)
            accepted = h.verified_refinement()
            self.assertTrue(accepted["measurement"]["refinement"]["verified"]["improved"])
            install.assert_called_once_with(accepted)
            proposal.assert_called_once_with(accepted)
            self.assertEqual(json.loads(h.VERIFICATION.read_text()), measured.return_value)

    def test_forecast_uses_only_the_change_in_eq_on_the_measured_grid(self):
        resonance = np.where(self.frequencies > 3000, 4.0, 0.0)
        check = dict(self.check(resonance), target_db=np.zeros_like(resonance))
        grid = self.frequencies[::2]
        current = {"correction_response_db": np.full_like(grid, -3.0)}
        def forecast(delta):
            candidate = {"correction_response_db": current["correction_response_db"] + delta}
            return forecast_refinement(check, grid, current, candidate)
        self.assertIsNone(forecast(0.0))
        self.assertIsNone(forecast(4.0))  # A volume change cannot improve the shape.
        self.assertIsNone(forecast(resonance[::2]))
        self.assertIsNone(forecast(-0.02 * resonance[::2]))
        result = forecast(-resonance[::2])
        self.assertLess(result["projected_db"], 0.4)
        self.assertGreater(result["before_db"], 1.0)
        # An improved average cannot buy a new problem in the bass.
        self.assertIsNone(forecast(-resonance[::2] + np.where(grid < 250, 2.0, 0.0)))

    def test_refinement_compares_both_steps_and_only_saves_the_winner(self):
        h = speaker_calibrate
        profile = {"measurement": {"frequency_hz": self.frequencies.tolist()},
                   "microphone": {}, "speaker": {}, "fit": {}}
        check = dict(self.check(self.error), measurement_quality={"accepted": True})
        def trial(sink, mic, channel, voicing, measurement, *args, persist):
            self.assertFalse(persist)
            return {"measurement": measurement, "fit": {"optimizer_success": True}}
        with (mock.patch.object(h, "load_profile", return_value=profile),
              mock.patch.object(h, "load_verification", return_value=check),
              mock.patch.object(h, "profile_from_measurement", side_effect=trial),
              mock.patch.object(h, "load_dsp"),
              mock.patch.object(h, "np", np, create=True),
              mock.patch.object(h, "refinement_residual", return_value=self.error, create=True),
              mock.patch.object(h, "apply_refinement", side_effect=lambda m, r: dict(m), create=True),
              mock.patch.object(h, "forecast_refinement", create=True) as forecast,
              mock.patch.object(h, "save_proposal") as save):
            forecast.side_effect = [None, None, {"projected_db": 1.1}, {"projected_db": 1.4}]
            self.assertTrue(h.refine_from_check()["unchanged"])
            save.assert_not_called()
            best = h.refine_from_check()
            save.assert_called_once_with(best)
            self.assertEqual(best["measurement"]["refinement"]["step_fraction"], 0.5)

    def test_the_residual_follows_what_the_check_saw(self):
        residual = refinement_residual(self.check(self.error), self.frequencies)
        peak = float(residual[np.argmin(np.abs(self.frequencies - 1500.0))])
        # Smoothing a narrow feature shortens it; erring low is the safe way
        # to be wrong, since it only slows the iteration down.
        self.assertAlmostEqual(peak, 6.0, delta=1.0)
        self.assertLess(peak, 6.0)
        # Far from the error nothing moves.
        self.assertLess(abs(residual[np.argmin(np.abs(self.frequencies - 200.0))]), 0.3)

    def test_a_difference_the_check_cannot_resolve_is_mostly_ignored(self):
        noise = np.full(self.frequencies.size, 0.8)
        residual = refinement_residual(self.check(noise), self.frequencies)
        self.assertLess(float(np.max(np.abs(residual))), 0.45)

    def test_one_round_can_only_move_so_far(self):
        huge = np.full(self.frequencies.size, 40.0)
        residual = refinement_residual(self.check(huge), self.frequencies)
        self.assertLessEqual(float(np.max(np.abs(residual))), REFINEMENT_LIMIT_DB + 1e-6)

    def test_bands_the_check_could_not_judge_are_left_alone(self):
        usable = self.frequencies >= 500.0
        residual = refinement_residual(
            self.check(np.full(self.frequencies.size, 5.0), usable=usable), self.frequencies
        )
        self.assertAlmostEqual(float(residual[self.frequencies < 400.0].max()), 0.0, places=6)
        self.assertGreater(float(residual[self.frequencies > 2000.0].mean()), 3.0)

    def test_applying_a_residual_moves_every_curve_together(self):
        size = self.frequencies.size
        measurement = {
            "frequency_hz": self.frequencies.tolist(),
            "level_dbfs": np.full(size, -30.0).tolist(),
            "channels": [
                {"output_channel": "left", "response_db": np.full(size, -30.0).tolist(),
                 "uncertainty_db": np.full(size, 0.4).tolist()},
                {"output_channel": "right", "response_db": np.full(size, -29.0).tolist(),
                 "uncertainty_db": np.full(size, 0.4).tolist()},
            ],
            "validation_curves": [
                {"repeat": 0, "output_channel": "left", "response_db": np.full(size, -30.5).tolist()},
            ],
        }
        residual = np.full(size, 2.0)
        refined = apply_refinement(measurement, residual)
        self.assertAlmostEqual(refined["level_dbfs"][10], -28.0)
        self.assertAlmostEqual(refined["channels"][0]["response_db"][10], -28.0)
        self.assertAlmostEqual(refined["channels"][1]["response_db"][10], -27.0)
        self.assertAlmostEqual(refined["validation_curves"][0]["response_db"][10], -28.5)
        # The check's own spread joins the uncertainty the optimizer weighs by.
        self.assertGreater(refined["channels"][0]["uncertainty_db"][10], 0.4)
        # The original is untouched.
        self.assertAlmostEqual(measurement["level_dbfs"][10], -30.0)

    def test_refining_moves_the_fit_toward_what_the_check_measured(self):
        """A resonance the first measurement understated gets cut deeper."""
        frequencies = self.frequencies
        truth = np.full(frequencies.size, -30.0) + 12.0 * np.exp(
            -0.5 * (np.log2(frequencies / 1500.0) / 0.4) ** 2
        )
        understated = truth - self.error   # what the first measurement saw
        measurement = {
            "frequency_hz": frequencies.tolist(),
            "level_dbfs": understated.tolist(),
            "rate_hz": 48_000,
            "microphone_calibration": None,
            "channels": [
                {"output_channel": side, "response_db": understated.tolist(),
                 "uncertainty_db": np.full(frequencies.size, 0.2).tolist()}
                for side in ("left", "right")
            ],
        }
        first = optimize_peq(measurement, "neutral", internal_mic=True)
        refined = apply_refinement(measurement, refinement_residual(self.check(self.error), frequencies))
        second = optimize_peq(refined, "neutral", internal_mic=True)

        def cut_at(result, hz):
            return float(np.interp(
                np.log(hz), np.log(frequencies), np.asarray(result["correction_response_db"])
            ))
        self.assertLess(cut_at(second, 1500.0), cut_at(first, 1500.0) - 2.0)


class HarmonicBassTests(unittest.TestCase):
    """Deep bass built into the graph, in PipeWire's own nodes."""
    fit = {
        "filters": [{"type": "peaking", "frequency_hz": 900.0, "q": 1.2, "gain_db": -5.0}],
        "highpass": {"frequency_hz": 185.0, "q": 0.707, "stages": 1},
        "input_gain_linear": 0.9,
    }

    def test_the_path_sits_ahead_of_the_compensator_in_every_graph(self):
        graph = speaker_calibrate.filter_config("alsa_output.x", self.fit, deep_bass=True)
        for needle in ('name = hb_in_l', 'name = hb_mix_r', 'label = exp', 'label = log',
                       '{ output = "hb_mix_l:Out" input = "loudcomp:in_l" }',
                       '{ output = "hb_cl_r:Out" input = "hb_mix_r:In 1" }',
                       'inputs = [ "hb_in_l:In" "hb_in_r:In" ]'):
            self.assertIn(needle, graph, needle)
        self.assertNotIn("type = lv2 name = bass", graph)
        self.assertNotIn("chadmed", graph)
        for line in graph.splitlines():
            if "label = linear" in line:
                self.assertNotIn('"Mult" = -', line, line)

    def test_its_band_follows_the_measured_knee(self):
        controls = speaker_calibrate.graph_controls(self.fit, deep_bass=True)
        self.assertEqual(controls["hb_lp_l:Freq"], 185.0)
        self.assertEqual(controls["hb_fh_r:Freq"], 185.0)
        self.assertEqual(controls["hb_fl_l:Freq"], 555.0)
        self.assertAlmostEqual(controls["hb_out_l:Mult"],
                               2.0 * speaker_calibrate.HARMONIC_SCALE * speaker_calibrate.HARMONIC_AMOUNT, places=6)
        settings = speaker_calibrate.harmonic_settings(400.0)
        self.assertEqual(settings["ceil_hz"], speaker_calibrate.HARMONIC_MAX_HZ)

    def test_switching_it_off_changes_one_control_per_channel_and_nothing_else(self):
        on = speaker_calibrate.graph_controls(self.fit, deep_bass=True)
        off = speaker_calibrate.graph_controls(self.fit, deep_bass=False)
        self.assertEqual(set(on), set(off))
        self.assertEqual(off["hb_out_l:Mult"], 0.0)
        self.assertEqual(off["hb_out_r:Mult"], 0.0)
        self.assertEqual({k: v for k, v in on.items() if not k.startswith("hb_out_")},
                         {k: v for k, v in off.items() if not k.startswith("hb_out_")})
        self.assertEqual(speaker_calibrate.transparent_controls()["hb_out_r:Mult"], 0.0)

    def test_the_status_says_it_is_built_in(self):
        status = speaker_calibrate.harmonic_bass_status()
        self.assertTrue(status["usable"]); self.assertTrue(status["builtin"]); self.assertIsNone(status["package"])


class ChannelTrimTests(unittest.TestCase):
    def setUp(self):
        self.frequencies = np.geomspace(80.0, 16_000.0, 240)

    def measurement(self, difference_db, *, spread=0.2):
        size = self.frequencies.size
        left = np.full(size, -30.0) + difference_db
        right = np.full(size, -30.0)
        return {
            "frequency_hz": self.frequencies.tolist(),
            "level_dbfs": ((left + right) / 2).tolist(),
            "channels": [
                {"output_channel": "left", "response_db": left.tolist(),
                 "uncertainty_db": np.full(size, spread).tolist()},
                {"output_channel": "right", "response_db": right.tolist(),
                 "uncertainty_db": np.full(size, spread).tolist()},
            ],
        }

    def test_a_built_in_array_is_refused_outright(self):
        trim = estimate_channel_trim(
            self.measurement(2.5), internal_mic=True, mode="auto"
        )
        self.assertFalse(trim["applied"])
        self.assertIn("closer to one speaker", trim["reason"])
        # It still reports what it saw, so the difference is visible.
        self.assertAlmostEqual(trim["difference_db"], 2.5, delta=0.1)

    def test_switched_off_it_measures_but_does_not_act(self):
        trim = estimate_channel_trim(
            self.measurement(2.5), internal_mic=False, mode="off"
        )
        self.assertFalse(trim["applied"])
        self.assertEqual(trim["reason"], "switched off")
        self.assertAlmostEqual(trim["difference_db"], 2.5, delta=0.1)
        self.assertEqual(trim["left_db"], 0.0)
        self.assertEqual(trim["right_db"], 0.0)

    def test_a_clear_difference_turns_the_louder_side_down(self):
        trim = estimate_channel_trim(
            self.measurement(2.0), internal_mic=False, mode="auto"
        )
        self.assertTrue(trim["applied"])
        self.assertAlmostEqual(trim["left_db"], -2.0, delta=0.1)
        self.assertEqual(trim["right_db"], 0.0)
        self.assertIn("left measured", trim["reason"])

    def test_the_quieter_side_is_never_boosted(self):
        trim = estimate_channel_trim(
            self.measurement(-2.0), internal_mic=False, mode="auto"
        )
        self.assertTrue(trim["applied"])
        self.assertEqual(trim["left_db"], 0.0)
        self.assertAlmostEqual(trim["right_db"], -2.0, delta=0.1)
        self.assertLessEqual(max(trim["left_db"], trim["right_db"]), 0.0)

    def test_a_difference_inside_the_noise_is_left_alone(self):
        trim = estimate_channel_trim(
            self.measurement(0.9, spread=1.0), internal_mic=False, mode="auto"
        )
        self.assertFalse(trim["applied"])
        self.assertIn("does not stand clear", trim["reason"])

    def test_a_wiring_fault_is_capped_and_reported(self):
        trim = estimate_channel_trim(
            self.measurement(9.0), internal_mic=False, mode="auto"
        )
        self.assertTrue(trim["applied"])
        self.assertEqual(trim["left_db"], -CHANNEL_TRIM_LIMIT_DB)
        self.assertIn("capped", trim["reason"])
        self.assertAlmostEqual(trim["difference_db"], 9.0, delta=0.1)

    def test_the_trim_reaches_the_graph_as_a_gain(self):
        fit = {
            "filters": [{"type": "peaking", "frequency_hz": 900.0, "q": 1.0, "gain_db": -3.0}],
            "input_gain_linear": 0.9,
            "channel_trim": {"applied": True, "left_db": -2.0, "right_db": 0.0},
        }
        controls = speaker_calibrate.graph_controls(fit)
        self.assertAlmostEqual(controls["bal_l:Mult"], 10 ** (-2.0 / 20.0), places=5)
        self.assertEqual(controls["bal_r:Mult"], 1.0)
        graph = speaker_calibrate.filter_config(
            "alsa_output.x", fit
        )
        self.assertIn('name = bal_l label = linear control = { "Mult" = 0.7943', graph)

    def test_a_profile_without_a_trim_is_unity(self):
        controls = speaker_calibrate.graph_controls(
            {"filters": [], "input_gain_linear": 1.0}
        )
        self.assertEqual(controls["bal_l:Mult"], 1.0)
        self.assertEqual(controls["bal_r:Mult"], 1.0)


class StartupCostTests(unittest.TestCase):
    """The panel asks for status constantly; that path must stay cheap."""

    HELPER = str(Path(__file__).resolve().parents[1] / "speaker-calibrate.py")

    def test_importing_the_helper_does_not_drag_in_numpy(self):
        probe = (
            "import importlib.util, sys;"
            f"spec = importlib.util.spec_from_file_location('sc', {self.HELPER!r});"
            "module = importlib.util.module_from_spec(spec);"
            "spec.loader.exec_module(module);"
            "print('numpy' in sys.modules, 'calibration_dsp' in sys.modules)"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe], capture_output=True, text=True,
            cwd=str(Path(self.HELPER).parent),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["False", "False"], result.stdout)

    def test_asking_for_the_measurement_code_loads_it(self):
        probe = (
            "import importlib.util, sys;"
            f"spec = importlib.util.spec_from_file_location('sc', {self.HELPER!r});"
            "module = importlib.util.module_from_spec(spec);"
            "spec.loader.exec_module(module);"
            "module.LIMITER_PROBE = module.Path(module.__file__);"  # stand in for the installed file
            "module.load_dsp();"
            "print('numpy' in sys.modules, callable(module.optimize_peq), module.SweepSpec().rate)"
        )
        result = subprocess.run(
            [sys.executable, "-c", probe], capture_output=True, text=True,
            cwd=str(Path(self.HELPER).parent),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["True", "True", "48000"])

    def test_the_constants_still_match_the_sweep_they_describe(self):
        from calibration_dsp import SweepSpec
        spec = SweepSpec()
        self.assertEqual(speaker_calibrate.RATE, spec.rate)
        self.assertEqual(speaker_calibrate.EXTERNAL_SPEAKER_LEVEL_DBFS, spec.level_dbfs)


class LoudnessCompensationTests(unittest.TestCase):
    """The curve must be the only thing it applies; the level is not ours."""

    def net_gain_db(self, controls, base_gain=1.0):
        """What the compensation does to the level, contour aside.

        The contour attenuates by its volume setting and the make-up on the
        limiter pays that back, so the two have to cancel.
        """
        import math
        return (controls["loudcomp:volume"]
                + 20 * math.log10(controls["limiter:g_in"] / base_gain))

    def test_volume_with_decimal_commas(self):
        reading = ("Volume: front-left: 46261 / 71% / -9,08 dB, "
                   "front-right: 36044 / 55% / -15,58 dB")
        self.assertAlmostEqual(speaker_calibrate.parse_sink_volume_db(reading), -9.08)

    def test_check_removes_only_the_makeup_that_was_applied(self):
        helper = speaker_calibrate
        for volume in (-9.08, -3.0, 0.0):
            with self.subTest(volume=volume):
                running = helper.loudness_controls(volume, True, 1.188502)
                with (mock.patch.object(helper, "service_active", return_value=True),
                      mock.patch.object(helper, "tuning_node_id", return_value=7),
                      mock.patch.object(helper, "live_controls", return_value=running),
                      mock.patch.object(helper, "apply_controls_live", return_value=True) as apply):
                    with helper.added_sound_silenced():
                        quiet = apply.call_args.args[0]
                        self.assertEqual(quiet["loudcomp:enabled"], 0)
                        self.assertAlmostEqual(quiet["limiter:g_in"], 1.188502, places=5)
                    self.assertEqual(apply.call_args.args[0], running)

    def test_the_volume_is_read_from_what_pactl_prints(self):
        # The number and its unit are separate words, and every channel is
        # listed; an earlier version matched the bare "dB" and always read 0.
        reading = ("Volume: front-left: 36044 /  55% / -15.58 dB,"
                   "   front-right: 36044 /  55% / -15.58 dB\n        balance 0.00\n")
        self.assertAlmostEqual(speaker_calibrate.parse_sink_volume_db(reading), -15.58)
        full = ("Volume: front-left: 65536 / 100% / 0.00 dB,"
                "   front-right: 65536 / 100% / 0.00 dB\n")
        self.assertAlmostEqual(speaker_calibrate.parse_sink_volume_db(full), 0.0)
        # An unbalanced pair follows the louder side, which sets the level.
        lopsided = ("Volume: front-left: 36044 /  55% / -15.58 dB,"
                    "   front-right: 65536 / 100% / -2.00 dB\n")
        self.assertAlmostEqual(speaker_calibrate.parse_sink_volume_db(lopsided), -2.0)
        self.assertEqual(speaker_calibrate.parse_sink_volume_db("no volume here"), 0.0)

    def test_the_make_up_pays_back_most_of_the_attenuation_not_all(self):
        # The contour attenuates the midband and lifts the bass.  Paying the
        # midband back in full made music two to three decibels louder with
        # the compensation on, because the lift is real energy, and drove bass
        # transients into the limiter.  The make-up is a fixed share of the
        # attenuation, so the loudness stays about where it was and the
        # limiter keeps the headroom the lift needs.
        share = speaker_calibrate.LOUDNESS_MAKEUP_SHARE
        self.assertLess(share, 1.0)
        self.assertGreater(share, 0.5)
        for volume in (0.0, -6.0, -9.4, -12.0, -35.0):
            for base in (1.0, 1.663413):
                controls = speaker_calibrate.loudness_controls(volume, True, base)
                contour = controls["loudcomp:volume"]
                expected_net = contour * (1.0 - share)
                self.assertAlmostEqual(self.net_gain_db(controls, base), expected_net, places=3)
                # And never louder than the attenuation would justify.
                self.assertLessEqual(self.net_gain_db(controls, base), 1e-6)

    def test_the_make_up_never_goes_in_front_of_the_compensator(self):
        # The plugin decides how much to compensate from the level reaching
        # it, so gain on its own input reads as the music being loud again and
        # cancels the contour: measured at 60 Hz against 1500 Hz, +25 dB of
        # bass at -20 dB became -1 dB once the matching input gain was set.
        # The make-up belongs downstream, on the limiter.
        for volume in (0.0, -6.0, -12.0, -40.0):
            controls = speaker_calibrate.loudness_controls(volume, True, 1.5)
            self.assertEqual(controls["loudcomp:input"], 1.0)
        quiet = speaker_calibrate.loudness_controls(-12.0, True, 1.5)
        self.assertGreater(quiet["limiter:g_in"], 1.5)

    def test_a_quieter_setting_asks_for_a_lower_contour(self):
        loud = speaker_calibrate.loudness_controls(0.0, True)
        quiet = speaker_calibrate.loudness_controls(-9.0, True)
        self.assertLess(quiet["loudcomp:volume"], loud["loudcomp:volume"])
        # Full volume is the reference, so there it asks for nothing at all.
        self.assertEqual(loud["loudcomp:volume"], 0.0)
        self.assertEqual(loud["limiter:g_in"], 1.0)

    def test_the_contour_stops_at_the_floor(self):
        controls = speaker_calibrate.loudness_controls(-90.0, True)
        floor = speaker_calibrate.LOUDNESS_FLOOR_DB
        self.assertEqual(controls["loudcomp:volume"], floor)
        # The make-up stops growing where the contour does, at its share.
        self.assertAlmostEqual(
            self.net_gain_db(controls),
            floor * (1.0 - speaker_calibrate.LOUDNESS_MAKEUP_SHARE), places=3)

    def test_the_contour_is_never_asked_for_more_than_the_volume_freed(self):
        # The volume reading understates how quiet it is, so the contour is
        # taken deeper than the reading; never deeper than the volume has
        # actually come down, though.  That is what keeps the lift inside the
        # headroom the attenuation freed, and full volume untouched.
        for volume in (0.0, -1.0, -3.0, -12.0, -30.0, -60.0):
            contour = speaker_calibrate.loudness_level_db(volume)
            extra = volume - contour
            self.assertLessEqual(
                extra,
                min(speaker_calibrate.LOUDNESS_EXTRA_DEPTH_DB, max(0.0, -volume)) + 1e-9,
            )
            # Past the floor the contour is shallower than the volume rather
            # than deeper, which asks for less than the volume freed, not more.
            self.assertGreaterEqual(contour, speaker_calibrate.LOUDNESS_FLOOR_DB)
            self.assertLessEqual(contour, 0.0)

    def test_it_follows_the_device_the_volume_keys_move(self):
        # The volume keys resolve through this filter to the device behind it,
        # so the filter's own volume never moves.  Following it left the
        # contour flat at every setting, which is why nothing was audible.
        profile = {"speaker": {"name": "alsa_output.pci-0000_00_1f.3.analog-stereo"}}
        self.assertEqual(
            speaker_calibrate.listening_sink(profile),
            "alsa_output.pci-0000_00_1f.3.analog-stereo",
        )
        self.assertNotEqual(
            speaker_calibrate.listening_sink(profile), speaker_calibrate.VIRTUAL_SINK
        )

    def test_without_a_profile_it_falls_back_to_the_filter(self):
        # Nothing else is known then, and a wrong contour is worse than none.
        self.assertEqual(
            speaker_calibrate.listening_sink({}), speaker_calibrate.VIRTUAL_SINK
        )

    def test_full_volume_is_left_alone(self):
        # There is no headroom for a boost at full scale, and nothing to
        # compensate either: the reference is what full volume is.
        controls = speaker_calibrate.loudness_controls(0.0, True, 1.663413)
        self.assertEqual(controls["loudcomp:volume"], 0.0)
        self.assertAlmostEqual(controls["limiter:g_in"], 1.663413, places=5)

    def test_switched_off_it_is_inert(self):
        controls = speaker_calibrate.loudness_controls(-30.0, False, 1.663413)
        self.assertEqual(controls["loudcomp:enabled"], 0.0)
        self.assertEqual(controls["loudcomp:input"], 1.0)
        self.assertEqual(controls["loudcomp:volume"], 0.0)
        # And the calibrated gain is handed back untouched.
        self.assertAlmostEqual(controls["limiter:g_in"], 1.663413, places=5)

    def test_it_uses_the_current_equal_loudness_standard(self):
        controls = speaker_calibrate.loudness_controls(-10.0, True)
        self.assertEqual(controls["loudcomp:std"], 4.0)   # ISO 226:2023
        self.assertEqual(controls["loudcomp:mode"], 1.0)  # IIR, so no added latency

    def test_the_graph_always_carries_it_so_it_can_be_switched_live(self):
        fit = {"filters": [], "input_gain_linear": 1.0}
        off = speaker_calibrate.graph_controls(fit)
        on = speaker_calibrate.graph_controls(
            fit, loudness_compensation=True, sink_volume_db=-12.0
        )
        self.assertEqual(set(off), set(on))
        self.assertEqual(off["loudcomp:enabled"], 0.0)
        self.assertEqual(on["loudcomp:enabled"], 1.0)
        # The limiter's gain carries the make-up, so it moves with it.
        self.assertGreater(on["limiter:g_in"], off["limiter:g_in"])
        # Nothing else moves, so switching it is a control change, not a rebuild.
        skip = ("loudcomp:", "limiter:g_in")
        self.assertEqual(
            {k: v for k, v in off.items() if not k.startswith(skip)},
            {k: v for k, v in on.items() if not k.startswith(skip)},
        )

    def test_bypassing_the_calibration_also_flattens_it(self):
        controls = speaker_calibrate.transparent_controls()
        self.assertEqual(controls["loudcomp:enabled"], 0.0)
        self.assertEqual(controls["loudcomp:input"], 1.0)


class MicrophoneCandidateTests(unittest.TestCase):
    """Only a real capture device can describe a loudspeaker."""

    def test_it_accepts_the_machine_s_own_inputs(self):
        for name in ("alsa_input.pci-0000_00_1f.3.analog-stereo",
                     "alsa_input.usb-Usb_Microphone_Usb_Microphone-00.mono-fallback"):
            self.assertTrue(speaker_calibrate.is_measurement_microphone(name), name)

    def test_it_refuses_a_bluetooth_headset(self):
        # HFP and HSP are mono and narrowband with gain control and noise
        # suppression inside the headset: a measurement through one describes
        # the headset, and the fit would correct the speakers to it.
        for name in ("bluez_input.12:34:56:AB:CD:EF",
                     "bluez_input.AA:BB:CC:DD:EE:FF.1"):
            self.assertFalse(speaker_calibrate.is_measurement_microphone(name), name)

    def test_it_refuses_anything_that_is_not_a_capture_device(self):
        for name in ("omarchy_speaker_tuning.monitor", "some.remote.source", "", None):
            self.assertFalse(speaker_calibrate.is_measurement_microphone(name), name)

    def test_the_speaker_side_already_had_this_rule(self):
        # The asymmetry was the bug: outputs were filtered, inputs were not.
        self.assertFalse(speaker_calibrate.is_physical_sink("bluez_output.12_34_56_AB_CD_EF.1"))
        self.assertTrue(speaker_calibrate.is_physical_sink("alsa_output.pci-0000_00_1f.3.analog-stereo"))

    def test_monitor_and_spdif_outputs_are_not_the_laptop_s_speakers(self):
        names = {
            "alsa_output.pci-0000_00_1f.3.analog-stereo": True,
            "alsa_output.pci-0000_00_1f.3.hdmi-stereo": False,
            "alsa_output.pci-0000_00_1f.3.hdmi-stereo-extra1": False,
            "alsa_output.pci-0000_00_1f.3.iec958-stereo": False,
            "alsa_output.pci-0000_00_1f.3-platform-skl_hda_dsp_generic.HiFi__HDMI1__sink": False,
            "alsa_output.pci-0000_00_1f.3-platform-skl_hda_dsp_generic.HiFi__Speaker__sink": True,
            "alsa_output.usb-Sennheiser_BTD_700-02.analog-stereo": False,
        }
        sinks = [{"name": name, "description": name, "sample_specification": "s32le 2ch 48000Hz"}
                 for name in names]

        def pactl(kind):
            return sinks if kind == "sinks" else []

        default = subprocess.CompletedProcess([], 0, stdout="\n", stderr="")
        with mock.patch.object(speaker_calibrate, "pactl_json", side_effect=pactl), \
             mock.patch.object(speaker_calibrate, "run", return_value=default):
            listed = {item["name"]: item["internal"]
                      for item in speaker_calibrate.devices_payload()["sinks"]}
        self.assertEqual(listed, names)
        # A monitor's speakers start as quietly as any other external output.
        for name, built_in in names.items():
            self.assertAlmostEqual(
                speaker_calibrate.default_sweep_level(name),
                speaker_calibrate.INTERNAL_SPEAKER_LEVEL_DBFS if built_in
                else speaker_calibrate.EXTERNAL_SPEAKER_LEVEL_DBFS)
        self.assertTrue(speaker_calibrate.is_built_in("alsa_input.pci-0000_00_1f.3.analog-stereo"))
        self.assertFalse(speaker_calibrate.is_built_in("alsa_input.usb-Usb_Microphone-00.mono-fallback"))

    def test_devices_identify_pipewire_s_default_microphone(self):
        sources = [
            {"name": "alsa_input.pci-card.HiFi__Mic2__source",
             "description": "Stereo Microphone", "sample_specification": "s16le 2ch 48000Hz"},
            {"name": "alsa_input.pci-card.HiFi__Mic1__source",
             "description": "Digital Microphone", "sample_specification": "s16le 2ch 48000Hz"},
        ]

        def pactl(kind):
            return [] if kind == "sinks" else sources

        default = subprocess.CompletedProcess(
            [], 0, stdout="alsa_input.pci-card.HiFi__Mic1__source\n", stderr=""
        )
        with mock.patch.object(speaker_calibrate, "pactl_json", side_effect=pactl), \
             mock.patch.object(speaker_calibrate, "run", return_value=default):
            microphones = speaker_calibrate.devices_payload()["microphones"]
        self.assertEqual(
            [item["description"] for item in microphones if item["default"]],
            ["Digital Microphone"],
        )

    @mock.patch.object(speaker_calibrate, "run", lambda args, **options: subprocess.CompletedProcess(args, 0, "", ""))
    def test_asahi_devices_default_to_protected_speakers_and_internal_array(self):
        devices = {
            "sinks": [
                {"name": "alsa_output.platform-sound.HiFi__Headphones__sink"},
                {"name": "audio_effect.j413-convolver", "sample_specification": "float32le 2ch 48000Hz"},
                {"name": "alsa_output.platform-sound.RawSpeakers"},
                {"name": "audio_effect.unrelated"},
                {"name": "omarchy_speaker_tuning"},
            ],
            "sources": [
                {"name": "alsa_input.platform-sound.RawMics", "sample_specification": "float32le 3ch 48000Hz"},
                {"name": "alsa_input.platform-sound.HiFi__Headset__source"},
                {"name": "omarchy_speaker_tuning.monitor"},
            ],
        }
        with mock.patch.object(speaker_calibrate, "pactl_json", side_effect=devices.__getitem__):
            payload = speaker_calibrate.devices_payload()
        self.assertEqual([d["name"] for d in payload["sinks"]], [
            "alsa_output.platform-sound.HiFi__Headphones__sink", "audio_effect.j413-convolver",
        ])
        self.assertEqual([d["internal"] for d in payload["sinks"]], [False, True])
        self.assertEqual([(d["internal"], d["channels"]) for d in payload["microphones"]], [
            (True, 3), (False, 1),
        ])

    def test_a_stock_asahi_machine_is_told_that_its_array_is_hidden(self):
        # asahi-audio as installed: the beamformed voice source and the headset
        # jack, with the raw array withdrawn from every client by WirePlumber.
        stock = [{"name": "effect_output.j413-mic", "description": "MacBook Air J413 Microphone"},
                 {"name": "alsa_input.platform-sound.HiFi__Headset__source"},
                 {"name": "omarchy_speaker_tuning.monitor"}]
        self.assertTrue(speaker_calibrate.asahi_array_hidden(stock))
        # The voice source is never a measurement microphone, hidden array or not.
        self.assertFalse(speaker_calibrate.is_measurement_microphone("effect_output.j413-mic"))
        # With the documented override the array is there, and nothing needs saying.
        exposed = stock + [{"name": "alsa_input.platform-sound.RawMics"}]
        self.assertFalse(speaker_calibrate.asahi_array_hidden(exposed))
        # Any other machine: a Bluetooth headset is left out for the usual reason.
        other = [{"name": "bluez_input.AA_BB_CC_DD_EE_FF.0"}, {"name": "alsa_input.pci-0000_04_00.6.analog-stereo"}]
        self.assertFalse(speaker_calibrate.asahi_array_hidden(other))
        # Only Asahi's own naming counts, in full.
        for name in ("effect_output.j413-mic.monitor", "effect_output.mic", "xeffect_output.j413-mic",
                     "effect_output.j413-mic\nalsa_input.x"):
            self.assertFalse(speaker_calibrate.is_asahi_voice_microphone(name), name)
        with mock.patch.object(speaker_calibrate, "pactl_json", return_value=stock):
            self.assertTrue(speaker_calibrate.asahi_array_hidden())

    def test_a_shared_calibration_never_lands_on_asahi_s_raw_speakers(self):
        # The raw device sits behind the sink that carries the speaker
        # protection; an import on a machine without a profile picks a speaker
        # by itself and must pick from the same list the panel offers.
        sinks = [
            {"name": "alsa_output.platform-sound.RawSpeakers"},
            {"name": "alsa_output.platform-sound.HiFi__Headphones__sink"},
            {"name": "omarchy_speaker_tuning"},
            {"name": "audio_effect.j413-convolver", "description": "MacBook Air J413 Speakers"},
        ]
        with mock.patch.object(speaker_calibrate, "load_profile", return_value=None), \
             mock.patch.object(speaker_calibrate, "pactl_json", return_value=sinks):
            self.assertEqual(speaker_calibrate.local_speaker()["name"], "audio_effect.j413-convolver")

    def test_built_in_means_the_same_on_every_kind_of_machine(self):
        for name, built_in in {
            "audio_effect.j413-convolver": True,
            "alsa_input.platform-sound.RawMics": True,
            "alsa_output.platform-sound.RawSpeakers": False,
            "alsa_output.platform-sound.HiFi__Headphones__sink": False,
            "alsa_input.platform-sound.HiFi__Headset__source": False,
            "effect_output.j413-mic": False,
            "alsa_output.pci-0000_00_1f.3.analog-stereo": True,
            "alsa_output.pci-0000_00_1f.3.hdmi-stereo": False,
            "alsa_input.pci-0000_00_1f.3.analog-stereo": True,
        }.items():
            self.assertEqual(speaker_calibrate.is_built_in(name), built_in, name)

    def test_asahi_array_can_measure_all_channels(self):
        sink = {"name": "audio_effect.j413-convolver"}
        mic = {"name": "alsa_input.platform-sound.RawMics", "sample_specification": "float32le 3ch 48000Hz"}
        with mock.patch.object(speaker_calibrate, "physical_sinks", return_value=[sink]), \
             mock.patch.object(speaker_calibrate, "microphones", return_value=[mic]), \
             mock.patch.object(speaker_calibrate, "build_profile", return_value={"measured": True}) as measure:
            result = speaker_calibrate.calibrate_noninteractive(sink["name"], mic["name"], "all", "neutral")
        self.assertEqual(result, {"measured": True})
        measure.assert_called_once_with(sink, mic, "all", "neutral", None, "protected", "normal", "off")


class MeasurementSupportTests(unittest.TestCase):
    """Omarchy ships neither numpy nor scipy, so their absence is a state."""

    def test_it_reports_what_is_missing_and_how_to_get_it(self):
        # Three things can be absent: the two Python packages measuring needs,
        # and the LV2 limiter the filter chain ends in.  Omarchy carries that
        # last one but installs it only where a shipped tuning applies.
        support = speaker_calibrate.measurement_support()
        self.assertEqual(
            set(support["packages"]),
            {"python-numpy", "python-scipy", "lsp-plugins-lv2"},
        )
        self.assertTrue(support["command"].startswith("omarchy pkg add"))
        # The command installs what is actually missing, not everything.
        for package in support["missing"]:
            self.assertIn(package, support["command"])

    def test_rtkit_is_offered_without_blocking_measurement(self):
        with mock.patch.object(speaker_calibrate, "RTKIT_PROBE") as probe:
            probe.exists.return_value = False
            support = speaker_calibrate.measurement_support()
        self.assertEqual(support["recommended"], ["rtkit"])
        self.assertNotIn("rtkit", support["missing"])
        self.assertIn("rtkit", support["command"].split())

    def test_the_limiter_package_is_checked_by_its_own_file(self):
        # It is not a Python module, so importing proves nothing about it.
        self.assertTrue(str(speaker_calibrate.LIMITER_PROBE).endswith(".ttl"))
        support = speaker_calibrate.measurement_support()
        present = speaker_calibrate.LIMITER_PROBE.exists()
        self.assertEqual("lsp-plugins-lv2" not in support["missing"], present)

    def test_available_requires_the_python_modules_and_the_limiter(self):
        support = speaker_calibrate.measurement_support()
        try:
            import numpy  # noqa: F401
            import scipy  # noqa: F401
            importable = True
        except Exception:
            importable = False
        ready = importable and speaker_calibrate.LIMITER_PROBE.exists()
        self.assertEqual(support["available"], ready)
        self.assertEqual(support["missing"] == [], ready)

    def test_measuring_without_it_explains_itself(self):
        # A press of Calibrate on a fresh machine used to end in an ImportError
        # traceback; it has to say what is missing and how to get it.
        saved = speaker_calibrate.measurement_support
        speaker_calibrate.measurement_support = lambda: {
            "available": False, "missing": ["python-numpy"],
            "packages": ["python-numpy", "python-scipy"],
            "command": "omarchy pkg add python-numpy python-scipy",
        }
        had_np = "np" in speaker_calibrate.__dict__
        np_value = speaker_calibrate.__dict__.pop("np", None)
        try:
            with self.assertRaises(SystemExit) as caught:
                speaker_calibrate.load_dsp()
            self.assertIn("python-numpy", str(caught.exception))
            self.assertIn("omarchy pkg add", str(caught.exception))
        finally:
            speaker_calibrate.measurement_support = saved
            if had_np:
                speaker_calibrate.__dict__["np"] = np_value


class MicrophoneComparisonTests(unittest.TestCase):
    """Two microphones, put side by side by shape rather than by level."""

    def _compare(self, directory):
        """Run the comparison against this directory and nothing else.

        The profiles are pinned away as well: the backfill reads them, and a
        test that quietly depends on whatever the developer last measured is
        not a test.
        """
        saved = (speaker_calibrate.MICROPHONE_ARCHIVE,
                 speaker_calibrate.PROFILE, speaker_calibrate.PREVIOUS_PROFILE)
        speaker_calibrate.MICROPHONE_ARCHIVE = directory
        speaker_calibrate.PROFILE = directory / "no-such-profile.json"
        speaker_calibrate.PREVIOUS_PROFILE = directory / "no-such-previous.json"
        try:
            return speaker_calibrate.microphone_comparison()
        finally:
            (speaker_calibrate.MICROPHONE_ARCHIVE,
             speaker_calibrate.PROFILE,
             speaker_calibrate.PREVIOUS_PROFILE) = saved

    def _archive(self, directory, kind, response, frequencies):
        record = {
            "kind": kind, "created_at": "2026-01-01T00:00:00+00:00",
            "microphone": kind, "calibration_file": None,
            "frequency_hz": frequencies, "response_db": response,
            "uncertainty_db": None, "verdict": "pass", "speaker": "test",
        }
        (directory / f"{kind}.json").write_text(json.dumps(record))

    def test_it_reports_where_the_two_disagree(self):
        directory = Path(tempfile.mkdtemp())
        frequencies = [100.0, 150.0, 500.0, 1000.0, 3000.0, 8000.0]
        # The built-in reads 5 dB more bass; everything else agrees.
        self._archive(directory, "external", [0.0] * 6, frequencies)
        self._archive(directory, "internal", [5.0, 5.0, 0.0, 0.0, 0.0, 0.0], frequencies)
        result = self._compare(directory)
        self.assertTrue(result["available"])
        bands = {entry["band"]: entry["difference_db"] for entry in result["bands"]}
        self.assertAlmostEqual(bands["bass"], 5.0, places=2)
        self.assertAlmostEqual(bands["midrange"], 0.0, places=2)
        self.assertEqual(result["worst"]["band"], "bass")

    def test_a_device_cannot_name_itself_markup(self):
        # A device name reaches a button label and the panel heading, and both
        # are drawn by shell components that decide for themselves whether a
        # string is markup.  Rich text fetches what an image tag points at.
        hostile = 'Mic <img src="http://10.0.0.1/leak.png">'
        cleaned = speaker_calibrate.short_label(hostile)
        for character in "<>&":
            self.assertNotIn(character, cleaned)
        self.assertIn("Mic", cleaned)

    def test_it_drops_characters_that_do_not_print(self):
        noisy = "name" + chr(0x200B) + "with" + chr(7) + "control"
        self.assertEqual(speaker_calibrate.short_label(noisy), "namewithcontrol")

    def test_a_missing_description_is_absent_not_the_word_null(self):
        # PipeWire reports "(null)" for a node with no description.
        for placeholder in ("(null)", "NULL", " none ", "unknown", "", "   "):
            self.assertIsNone(speaker_calibrate.short_label(placeholder), placeholder)

    def test_a_verdict_is_one_of_the_words_this_produces(self):
        # It goes into a section heading, which the shell draws.
        for good in ("pass", "warning", "fail", "inconclusive"):
            self.assertEqual(speaker_calibrate.safe_verdict(good), good)
        for bad in ("<img src=x>", "PASS", "", None, 3):
            self.assertIsNone(speaker_calibrate.safe_verdict(bad), bad)

    def test_a_device_cannot_name_itself_a_paragraph(self):
        # A USB microphone's product string is whatever its firmware says, and
        # it ends up in a row in the shell.
        self.assertEqual(len(speaker_calibrate.short_label("x" * 5000)),
                         speaker_calibrate.DEVICE_LABEL_LIMIT)
        self.assertEqual(speaker_calibrate.short_label("  Usb   Mic  "), "Usb Mic")
        self.assertIsNone(speaker_calibrate.short_label(None))
        self.assertIsNone(speaker_calibrate.short_label(""))

    def test_a_stored_curve_is_checked_before_it_is_drawn(self):
        good = {"frequency_hz": [100.0, 1000.0], "response_db": [0.0, 1.0]}
        self.assertIsNotNone(speaker_calibrate.valid_microphone_record(dict(good)))
        rejected = [
            {"frequency_hz": [100.0], "response_db": [0.0]},                 # too few
            {"frequency_hz": [100.0, 200.0], "response_db": [0.0]},          # mismatched
            {"frequency_hz": [100.0, 200.0], "response_db": [0.0, "x"]},     # not a number
            {"frequency_hz": [100.0, 200.0], "response_db": [0.0, float("inf")]},
            {"frequency_hz": [100.0, 200.0], "response_db": [0.0, float("nan")]},
            {"frequency_hz": "nope", "response_db": []},
            {},
        ]
        for record in rejected:
            self.assertIsNone(speaker_calibrate.valid_microphone_record(record), record)
        # And no more points than the analysis grid could ever hold.
        huge = speaker_calibrate.MICROPHONE_CURVE_LIMIT + 1
        self.assertIsNone(speaker_calibrate.valid_microphone_record(
            {"frequency_hz": [1.0] * huge, "response_db": [0.0] * huge}))

    def test_one_microphone_alone_is_not_a_comparison(self):
        directory = Path(tempfile.mkdtemp())
        self._archive(directory, "internal", [0.0, 0.0], [100.0, 1000.0])
        result = self._compare(directory)
        self.assertFalse(result["available"])
        self.assertIsNotNone(result["internal"])
        self.assertIsNone(result["external"])
        self.assertEqual(result["bands"], [])


class BoostBudgetTests(unittest.TestCase):
    """A boost is priced by what it asks of the speaker that was measured."""

    def test_the_cheap_band_follows_the_measured_corner(self):
        # Nothing here is decided in advance: a speaker measured down to 60 Hz
        # earns full allowance where a laptop cornering at 196 Hz does not.
        deep = boost_allowance_db(200.0, 60.0, 1.5)
        shallow = boost_allowance_db(200.0, 196.0, 1.5)
        self.assertAlmostEqual(float(deep), 1.5, places=6)
        self.assertLess(float(shallow), 0.5)

    def test_a_decibel_costs_more_the_lower_it_is_asked_for(self):
        # Excursion goes as the inverse square of frequency, so an octave down
        # is four times the ask.
        corner = 100.0
        near = excursion_weight(150.0, corner)
        octave_up = excursion_weight(300.0, corner)
        self.assertAlmostEqual(float(near) / float(octave_up), 4.0, places=6)

    def test_it_never_exceeds_what_the_measurement_justifies(self):
        # The budget can only ever tighten the trust cap, never loosen it.
        for cap in (1.5, 2.0, 3.0):
            for hz in (200.0, 500.0, 2000.0, 12000.0):
                allowed = float(boost_allowance_db(hz, 55.0, cap))
                self.assertLessEqual(allowed, cap + 1e-9)

    def test_a_filter_is_priced_where_it_could_move_to(self):
        # The centre is free inside a window, so pricing it at its starting
        # point would let it drift into a band the budget will not pay for.
        corner = 196.0
        window = _window_boost_limit(300.0, 900.0, corner, 1.5)
        self.assertLessEqual(
            window, float(boost_allowance_db(900.0, corner, 1.5))
        )
        self.assertAlmostEqual(
            window, float(boost_allowance_db(300.0, corner, 1.5)),
            places=6,
        )

    def test_the_weighting_stops_rather_than_running_away(self):
        # Far below the corner the arithmetic stops meaning anything; the
        # high-pass is already removing the band.
        weight = excursion_weight(1.0, 200.0)
        self.assertEqual(
            float(weight), EXCURSION_WEIGHT_CEILING
        )


class CheckAndProfileLabelTests(unittest.TestCase):
    helper = Path(__file__).resolve().parents[1] / "speaker-calibrate.py"

    def test_the_check_cannot_be_asked_to_use_another_microphone(self):
        # The check measures with the microphone the calibration was made
        # with, on its channels.  Neither the function nor the command line
        # takes anything that could point it elsewhere.
        self.assertEqual(
            list(inspect.signature(speaker_calibrate.verify_calibration).parameters), []
        )
        result = subprocess.run(
            [sys.executable, "-s", str(self.helper), "verify-json", "--channel", "0"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized arguments: --channel", result.stderr)

    def test_a_profile_label_names_the_microphone_that_made_it(self):
        with tempfile.TemporaryDirectory() as folder:
            for internal, word in ((True, "internal mic"), (False, "external mic")):
                path = Path(folder) / f"{word[:8]}.json"
                path.write_text(json.dumps({
                    "created_at": "2026-09-09T20:46:00+00:00",
                    "microphone": {"name": "alsa_input.x", "internal": internal},
                    "fit": {"filter_count": 5},
                    "voicing": "neutral", "bass": "full", "loudness": "matched",
                }))
                summary = speaker_calibrate.profile_summary(path)
                self.assertEqual(summary["microphone_kind"], word.split()[0])
                self.assertTrue(
                    summary["label"].startswith(f"2026-09-09 20:46 · {word} · 5 filters"),
                    summary["label"],
                )


class SharedCalibrationTests(unittest.TestCase):
    """Exporting a calibration and loading one that somebody shared."""

    OURS = {"sys_vendor": "SLIMBOOK", "product_name": "Executive", "product_version": "",
            "product_sku": "EXE14", "board_name": "EXE14", "label": "SLIMBOOK Executive"}

    def profile(self, **changes):
        base = {
            "schema_version": 5, "plugin_version": "1.1.0", "created_at": "2026-09-16T10:00:00+00:00",
            "speaker": {"name": "alsa_output.pci-test.analog-stereo", "description": "Built-in Audio"},
            "microphone": {"name": "alsa_input.usb-test", "description": "Usb Microphone", "channel": 0,
                           "internal": False, "calibration_file": "/home/someone/mic.txt"},
            "voicing": "neutral", "loudness": "matched", "bass": "full", "deep_bass": "on",
            "loudness_compensation": "on",
            "quality": {"accepted": True, "verdict": "pass", "warnings": [], "guidance": []},
            "fit": {"filter_count": 2, "input_gain_linear": 0.8, "makeup_db": 2.0,
                    "filters": [{"type": "peaking", "frequency_hz": 600.0, "q": 2.6, "gain_db": -8.5},
                                {"type": "peaking", "frequency_hz": 2500.0, "q": 1.0, "gain_db": -6.0}],
                    "highpass": {"frequency_hz": 190.0, "q": 0.707, "stages": 1},
                    "bass_shelf": {"frequency_hz": 200.0, "q": 0.707, "gain_db": 3.0}},
        }
        base.update(changes)
        return base

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        root = Path(self.folder.name)
        self.downloads = root / "Downloads"; self.downloads.mkdir()
        self.data = root / "data"; self.data.mkdir(mode=0o700)
        self.patches = [
            mock.patch.object(speaker_calibrate, "DATA", self.data),
            mock.patch.object(speaker_calibrate, "PROFILE", self.data / "active-profile.json"),
            mock.patch.object(speaker_calibrate, "PROPOSAL", self.data / "proposed-profile.json"),
            mock.patch.object(speaker_calibrate, "share_directory", lambda: self.downloads),
            mock.patch.object(speaker_calibrate, "hardware_id", lambda: dict(self.OURS)),
            mock.patch.object(speaker_calibrate, "pactl_json",
                              lambda kind: [{"name": "alsa_output.pci-test.analog-stereo", "description": "Built-in Audio"}]),
            mock.patch.object(speaker_calibrate, "plugin_version", lambda: "1.1.0"),
            mock.patch.object(speaker_calibrate, "install_now", self.fake_install_now),
        ]
        self.installed = []
        for patch in self.patches:
            patch.start()
        self.addCleanup(self.folder.cleanup)
        for patch in self.patches:
            self.addCleanup(patch.stop)

    def fake_install_now(self, profile):
        """What install_now hands back, without touching an audio system."""
        self.installed.append(profile)
        return {**profile, "activation": "live", "installed": True}

    def install_active(self, profile=None):
        (self.data / "active-profile.json").write_text(json.dumps(profile or self.profile()))

    def test_export_names_the_machine_and_carries_no_paths(self):
        self.install_active()
        result = speaker_calibrate.export_profile()
        path = self.downloads / result["file"]
        self.assertTrue(path.exists())
        self.assertEqual(path.name, "slimbook-executive-external-mic-2026-09-16.speaker-calibration.json")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        # The Downloads folder itself is left as it was.
        self.assertEqual(stat.S_IMODE(self.downloads.stat().st_mode), 0o755)
        payload = json.loads(path.read_text())
        self.assertEqual(payload["format"], speaker_calibrate.SHARE_FORMAT)
        self.assertEqual(payload["name"], "SLIMBOOK Executive · external mic · 2026-09-16")
        self.assertEqual(payload["hardware"]["product_sku"], "EXE14")
        self.assertEqual(payload["hardware"]["speaker"], "alsa_output.pci-test.analog-stereo")
        self.assertIs(payload["profile"]["microphone"]["calibration_file"], True)
        self.assertNotIn("/home/", path.read_text())

    def test_a_shared_file_is_listed_loaded_and_matched(self):
        self.install_active()
        exported = speaker_calibrate.export_profile()
        listed = speaker_calibrate.shared_profiles()
        self.assertEqual([entry["file"] for entry in listed], [exported["file"]])
        self.assertTrue(listed[0]["valid"])
        self.assertEqual(listed[0]["matches"], {"machine": True, "speakers": True})
        result = speaker_calibrate.import_profile(name=exported["file"])
        self.assertIsNone(result["warning"])
        self.assertFalse((self.data / "proposed-profile.json").exists())
        proposal = self.installed[-1]
        self.assertIs(result["profile"]["installed"], True)
        self.assertEqual(proposal["imported"]["file"], exported["file"])
        self.assertEqual(proposal["imported"]["matches"], {"machine": True, "speakers": True})
        self.assertEqual(proposal["speaker"]["name"], "alsa_output.pci-test.analog-stereo")
        self.assertTrue(proposal["quality"]["accepted"])

    def test_other_hardware_is_warned_about_and_pointed_at_these_speakers(self):
        self.install_active()
        exported = speaker_calibrate.export_profile()
        theirs = {**self.OURS, "sys_vendor": "Dell Inc.", "product_name": "XPS 14", "product_sku": "0DB9",
                  "label": "Dell Inc. XPS 14"}
        with mock.patch.object(speaker_calibrate, "hardware_id", lambda: theirs), \
             mock.patch.object(speaker_calibrate, "pactl_json",
                               lambda kind: [{"name": "alsa_output.pci-xps.analog-stereo", "description": "XPS speakers"}]):
            (self.data / "active-profile.json").unlink()
            listed = speaker_calibrate.shared_profiles()
            self.assertEqual(listed[0]["matches"], {"machine": False, "speakers": False})
            result = speaker_calibrate.import_profile(name=exported["file"])
        self.assertIn("made on SLIMBOOK Executive; this is Dell Inc. XPS 14", result["warning"])
        self.assertEqual(result["profile"]["speaker"]["name"], "alsa_output.pci-xps.analog-stereo")
        self.assertFalse(result["profile"]["imported"]["matches"]["machine"])
        self.assertEqual(result["profile"]["deep_bass"], "on")
        self.assertEqual(result["profile"]["loudness_compensation"], "on")

    def test_hardware_matching_prefers_the_sku(self):
        matches = speaker_calibrate.hardware_matches
        self.assertTrue(matches({"product_sku": "A", "product_name": "X"}, {"product_sku": "A", "product_name": "Y"}))
        self.assertFalse(matches({"product_sku": "A", "product_name": "X"}, {"product_sku": "B", "product_name": "X"}))
        self.assertTrue(matches({"sys_vendor": "Slimbook", "product_name": "Executive"},
                                {"sys_vendor": "SLIMBOOK", "product_name": "executive", "product_sku": "Z"}))
        self.assertFalse(matches({"sys_vendor": "Slimbook"}, {"sys_vendor": "Slimbook"}))

    def write_shared(self, name, payload):
        (self.downloads / name).write_text(json.dumps(payload))

    def shared(self, **fit_changes):
        profile = self.profile()
        profile["fit"].update(fit_changes)
        return {"format": speaker_calibrate.SHARE_FORMAT, "name": "x", "hardware": dict(self.OURS), "profile": profile}

    def test_values_outside_the_protective_envelope_are_refused(self):
        valid = speaker_calibrate.valid_shared_payload
        valid(self.shared())
        for changes, reason in (
            ({"filters": [{"type": "peaking", "frequency_hz": 600.0, "q": 1.0, "gain_db": 30.0}]}, "gain"),
            ({"filters": [{"type": "peaking", "frequency_hz": 50000.0, "q": 1.0, "gain_db": -3.0}]}, "frequency"),
            ({"filters": [{"type": "allpass", "frequency_hz": 600.0, "q": 1.0, "gain_db": -3.0}]}, "unknown type"),
            ({"filters": [{"type": "peaking", "frequency_hz": 600.0, "q": 1.0, "gain_db": -3.0}] * 13}, "filters are expected"),
            ({"highpass": {"frequency_hz": 5000.0}}, "high-pass"),
            ({"channel_trim": {"left_db": 12.0, "right_db": 0.0}}, "trim"),
            ({"input_gain_linear": 9.0}, "input gain"),
            ({"input_gain_linear": float("nan")}, "not finite"),
        ):
            with self.assertRaisesRegex(ValueError, reason, msg=str(changes)):
                valid(self.shared(**changes))
        rejected = self.shared(); rejected["profile"]["quality"]["accepted"] = False
        with self.assertRaisesRegex(ValueError, "quality"):
            valid(rejected)
        with self.assertRaisesRegex(ValueError, "not a shared"):
            valid({"format": "something-else/1"})

    INJECTION = 'x" } } } ] context.exec = [ { path = "/usr/bin/sh" args = "-c id" } ] j = [ { a = { b = { c = "'

    def test_a_speaker_name_inside_the_file_never_reaches_the_configuration(self):
        # The file claims this machine's speakers in its hardware record, which
        # is what the import compares, and hides another name in the profile,
        # which is what used to be installed.
        hostile = self.shared()
        hostile["hardware"]["speaker"] = "alsa_output.pci-test.analog-stereo"
        hostile["profile"]["speaker"] = {"name": self.INJECTION, "description": "Built-in Audio"}
        self.write_shared("hostile.speaker-calibration.json", hostile)
        result = speaker_calibrate.import_profile(name="hostile.speaker-calibration.json")
        self.assertTrue(result["matches"]["speakers"])
        self.assertEqual(result["profile"]["speaker"]["name"], "alsa_output.pci-test.analog-stereo")
        self.assertNotIn("context.exec", json.dumps(self.installed[-1]))

    def test_no_writer_of_configuration_accepts_a_name_pipewire_would_not_give(self):
        fit = self.profile()["fit"]
        for name in (self.INJECTION, "-rf", "", "a b", "sink'$(id)", None, 7):
            with self.assertRaises(SystemExit, msg=repr(name)):
                speaker_calibrate.filter_config(name, fit)
            with self.assertRaises(SystemExit, msg=repr(name)):
                speaker_calibrate.trial_graph('target.object = "@SPEAKER_SINK@"', name)
            with mock.patch.object(speaker_calibrate, "run") as ran:
                with self.assertRaises(SystemExit, msg=repr(name)):
                    speaker_calibrate.move_apps(name)
                ran.assert_not_called()
        for name in ("alsa_output.pci-0000_00_1f.3.analog-stereo", "audio_effect.j413-convolver",
                     "alsa_output.pci-0000_00_1f.3-platform-skl_hda_dsp_generic.HiFi__Speaker__sink",
                     "alsa_output.usb-Sennheiser_BTD_700_0123456789ABCDEF0123-02.analog-stereo"):
            self.assertEqual(speaker_calibrate.checked_sink_name(name), name)

    def test_a_raw_device_behind_a_protected_sink_is_not_a_match(self):
        asahi = self.shared()
        asahi["hardware"]["speaker"] = "alsa_output.platform-sound.RawSpeakers"
        self.write_shared("asahi.speaker-calibration.json", asahi)
        sinks = [{"name": "alsa_output.platform-sound.RawSpeakers"},
                 {"name": "audio_effect.j413-convolver", "description": "MacBook Air J413 Speakers"}]
        with mock.patch.object(speaker_calibrate, "pactl_json", lambda kind: sinks):
            result = speaker_calibrate.import_profile(name="asahi.speaker-calibration.json")
        self.assertFalse(result["matches"]["speakers"])
        self.assertEqual(result["profile"]["speaker"]["name"], "audio_effect.j413-convolver")

    def test_the_date_is_a_date_or_the_file_is_refused(self):
        valid = speaker_calibrate.valid_shared_payload
        for when in ("2026-09-16", "2026-09-16T10:00:00+00:00", "2026-09-16T10:00:00.123456Z"):
            shared = self.shared(); shared["profile"]["created_at"] = when
            valid(shared)
        for when in ('$(id)      ', '";rm -rf ~', "2026-09-1`", "", None, 20260916):
            shared = self.shared(); shared["profile"]["created_at"] = when
            with self.assertRaisesRegex(ValueError, "date", msg=repr(when)):
                valid(shared)

    def test_the_older_stage_count_is_held_to_one_or_two(self):
        # It is read when a profile has no highpass object, and the panel's
        # equalizer draws one section per stage.
        valid = speaker_calibrate.valid_shared_payload
        for stages in (1, 2):
            shared = self.shared(); shared["profile"]["fit"]["highpass_stages"] = stages
            valid(shared)
        for stages in (0, 3, 10 ** 9, 2.5, "2", None, True, 1.0, 2.0):
            shared = self.shared(); shared["profile"]["fit"]["highpass_stages"] = stages
            with self.assertRaisesRegex(ValueError, "stages", msg=repr(stages)):
                valid(shared)
        # The count in the highpass object is held to the same whole numbers.
        for stages in (True, 2.0):
            shared = self.shared()
            shared["profile"]["fit"]["highpass"] = {"frequency_hz": 120.0, "q": 0.707, "stages": stages}
            with self.assertRaisesRegex(ValueError, "stages", msg=repr(stages)):
                valid(shared)

    def test_files_built_to_break_the_parser_do_not_break_the_panel(self):
        crafted = {
            "deep.speaker-calibration.json": "[" * 200000,
            "huge-number.speaker-calibration.json": json.dumps(self.shared()).replace("600.0", "9" * 400, 1),
            "hardware-list.speaker-calibration.json": json.dumps({**self.shared(), "hardware": [1, 2]}),
            "speaker-dict.speaker-calibration.json": json.dumps(
                {**self.shared(), "hardware": {**self.OURS, "speaker": {"a": 1}}}),
        }
        for name, text in crafted.items():
            (self.downloads / name).write_text(text)
        rows = speaker_calibrate.shared_profiles()
        self.assertEqual(sorted(row["file"] for row in rows), sorted(crafted))
        self.assertFalse(any(row["valid"] for row in rows))
        for name in crafted:
            with self.assertRaises(SystemExit, msg=name):
                speaker_calibrate.import_profile(name=name)

    def test_a_calibration_too_large_for_a_status_reply_is_refused(self):
        bulky = self.shared()
        bulky["profile"]["measurement"] = {"curve": [[float(i)] * 8 for i in range(4000)]}
        with self.assertRaisesRegex(ValueError, "larger than any"):
            speaker_calibrate.valid_shared_payload(bulky)

    def test_the_listing_shows_only_names_the_import_accepts(self):
        self.write_shared("fine.speaker-calibration.json", self.shared())
        self.write_shared("-dash first.speaker-calibration.json", self.shared())
        self.write_shared("semi;colon.speaker-calibration.json", self.shared())
        self.assertEqual([row["file"] for row in speaker_calibrate.shared_profiles()],
                         ["fine.speaker-calibration.json"])

    def test_the_export_carries_no_path_and_no_device_serial(self):
        profile = self.profile()
        profile["microphone"]["name"] = "alsa_input.usb-Sennheiser_BTD_700_0123456789ABCDEF0123-02.mono-fallback"
        profile["measurement"] = {"microphone_calibration": {
            "path": "/home/someone/Documents/umik-7091234.txt", "points": 512, "kind": "frequency-response"}}
        self.install_active(profile)
        text = (self.downloads / speaker_calibrate.export_profile()["file"]).read_text()
        for private in ("/home/", "someone", "7091234", "0123456789ABCDEF0123"):
            self.assertNotIn(private, text)
        exported = json.loads(text)["profile"]
        self.assertEqual(exported["measurement"]["microphone_calibration"], {"points": 512, "kind": "frequency-response"})
        self.assertEqual(exported["microphone"]["description"], "Usb Microphone")
        # And what it wrote can be read back by the same plugin.
        speaker_calibrate.valid_shared_payload(json.loads(text))

    def test_disable_also_ends_an_exported_tuning_on_trial(self):
        self.install_active()
        with mock.patch.object(speaker_calibrate, "run"), \
             mock.patch.object(speaker_calibrate, "move_apps"), \
             mock.patch.object(speaker_calibrate, "forget_loudness_tracker"), \
             mock.patch.object(speaker_calibrate, "stop_trial_host") as stopped:
            speaker_calibrate.disable()
        stopped.assert_called_once_with()

    def test_bad_names_symlinks_and_oversized_files_are_refused(self):
        with self.assertRaises(SystemExit):
            speaker_calibrate.import_profile(name="../etc/passwd.speaker-calibration.json")
        with self.assertRaises(SystemExit):
            speaker_calibrate.import_profile(name="nope")
        victim = Path(self.folder.name) / "victim.json"; victim.write_text(json.dumps(self.shared()))
        (self.downloads / "link.speaker-calibration.json").symlink_to(victim)
        with self.assertRaises(SystemExit):
            speaker_calibrate.import_profile(name="link.speaker-calibration.json")
        self.assertEqual(speaker_calibrate.shared_profiles(), [])
        self.write_shared("big.speaker-calibration.json", self.shared())
        with mock.patch.object(speaker_calibrate, "SHARE_LIMIT_BYTES", 100):
            with self.assertRaises(SystemExit):
                speaker_calibrate.import_profile(name="big.speaker-calibration.json")
            listed = speaker_calibrate.shared_profiles()
        self.assertEqual([entry["valid"] for entry in listed], [False])


class LevelVariantTests(CalibrationOptimizerTests):
    """The bass and loudness switches without a refit."""

    def fitted(self, bass, loudness):
        response = -6.0 * np.exp(-((np.log(self.frequencies / 700.0)) ** 2) / 0.4) \
            - 12.0 * (self.frequencies < 150.0) * (150.0 - self.frequencies) / 150.0
        return optimize_peq(self.measurement(response), "neutral", internal_mic=False,
                            bass=bass, loudness=loudness)

    def test_every_combination_is_stored_and_the_chosen_one_is_the_fit(self):
        fit = self.fitted("full", "matched")
        self.assertEqual(set(fit["variants"]), {f"{b}/{l}" for b in ("normal", "full")
                                                for l in ("protected", "balanced", "matched")})
        chosen = fit["variants"]["full/matched"]
        for field in ("bass_shelf", "headroom_db", "boost_budget", "loudness_loss_db", "makeup_db",
                      "net_input_gain_db", "input_gain_linear", "predicted_response_db",
                      "correction_response_db", "weighted_rmse_after_db"):
            self.assertEqual(fit[field], chosen[field], field)
        self.assertIsNone(fit["variants"]["normal/matched"]["bass_shelf"])
        self.assertEqual(fit["variants"]["normal/protected"]["makeup_db"], 0.0)

    def test_a_stored_variant_is_what_a_refit_with_that_setting_gives(self):
        first = self.fitted("full", "matched")
        refit = self.fitted("normal", "protected")
        self.assertEqual(first["filters"], refit["filters"])
        variant = first["variants"]["normal/protected"]
        for field in ("bass_shelf", "headroom_db", "makeup_db", "net_input_gain_db",
                      "input_gain_linear", "correction_response_db", "predicted_response_db",
                      "weighted_rmse_after_db", "boost_budget"):
            self.assertEqual(refit[field], variant[field], field)

    def test_an_older_profile_gets_the_same_answer_on_the_fly(self):
        fit = self.fitted("full", "matched")
        measurement = self.measurement(np.zeros(self.frequencies.size))
        measurement["frequency_hz"] = self.frequencies.tolist()
        profile = {"fit": {k: v for k, v in fit.items() if k != "variants"}, "measurement": measurement,
                   "bass": "full", "loudness": "matched", "safety": {}}
        with mock.patch.object(speaker_calibrate, "LIMITER_PROBE") as limiter:
            limiter.exists.return_value = True
            computed = speaker_calibrate.level_variant_for(profile, "normal", "protected")
        stored = fit["variants"]["normal/protected"]
        for field in ("headroom_db", "makeup_db", "net_input_gain_db", "input_gain_linear"):
            self.assertAlmostEqual(computed[field], stored[field], places=2, msg=field)
        self.assertIsNone(computed["bass_shelf"])
        self.assertLess(np.max(np.abs(np.asarray(computed["correction_response_db"])
                                      - np.asarray(stored["correction_response_db"]))), 0.01)
        speaker_calibrate.apply_level_variant(profile, "normal", "protected")
        self.assertEqual(profile["bass"], "normal")
        self.assertEqual(profile["loudness"], "protected")
        self.assertEqual(profile["fit"]["input_gain_linear"], computed["input_gain_linear"])
        self.assertEqual(profile["safety"]["input_trim_db"], -computed["headroom_db"])
        self.assertEqual(profile["safety"]["makeup_gain_db"], 0.0)


class VendorTuningTests(SharedCalibrationTests):
    """A calibration rendered as an Omarchy vendor tuning."""

    def test_coefficients_agree_with_the_magnitude_responses(self):
        from calibration_optimizer import (chain_response, group_delay_swing_ms, _peaking_response_db,
                                           _lowshelf_response_db, _highshelf_response_db, _highpass_response_db)
        f = np.geomspace(20.0, 20000.0, 300)
        for kind, freq, q, gain, reference in (
            ("peaking", 600.0, 2.6, -8.5, _peaking_response_db(f, 600.0, 2.6, -8.5, 48000)),
            ("lowshelf", 200.0, 0.707, 3.0, _lowshelf_response_db(f, 200.0, 0.707, 3.0, 48000)),
            ("highshelf", 6000.0, 1.5, -1.3, _highshelf_response_db(f, 6000.0, 1.5, -1.3, 48000)),
            ("highpass", 190.0, 0.707, 0.0, _highpass_response_db(f, 190.0, 0.707, 48000)),
        ):
            magnitude = 20.0 * np.log10(np.abs(chain_response([(kind, freq, q, gain)], f, 48000)))
            self.assertLess(float(np.max(np.abs(magnitude - reference))), 1e-6, kind)
        self.assertEqual(group_delay_swing_ms([], 48000), 0.0)
        swing = group_delay_swing_ms([("highpass", 60.9, 1.0, 0.0)] * 2 + [("peaking", 83.4, 1.8, -8.0)], 48000)
        self.assertGreater(swing, 1.0)
        self.assertLess(swing, 30.0)

    def test_sections_follow_omarchy_s_order_and_drop_idle_ones(self):
        fit = self.profile()["fit"]
        fit["filters"].append({"type": "peaking", "frequency_hz": 300.0, "q": 1.0, "gain_db": 0.0})
        fit["filters"].append({"type": "highshelf", "frequency_hz": 8000.0, "q": 0.7, "gain_db": -2.0})
        fit["highpass"]["stages"] = 2
        sections = speaker_calibrate.vendor_sections(fit)
        self.assertEqual([kind for kind, *_ in sections],
                         ["highpass", "highpass", "lowshelf", "peaking", "peaking", "highshelf"])
        self.assertEqual([round(freq) for _, freq, *_ in sections], [190, 190, 200, 600, 2500, 8000])

    def test_the_rendered_tuning_has_what_omarchy_checks_for(self):
        self.install_active(self.profile(deep_bass="off"))
        fake_metrics = {"bass_group_delay_swing_ms": 2.5, "limiter_headroom_db": 1.2, "peak_dbfs": -2.2,
                        "dynamic_range_delta_lu": 0.3, "signal": "pink noise"}
        with mock.patch.object(speaker_calibrate, "vendor_metrics", lambda *a, **k: fake_metrics):
            result = speaker_calibrate.vendor_tuning()
        folder = Path(result["directory"])
        self.assertEqual(folder, self.downloads / "omarchy-tuning-slimbook-executive")
        self.assertEqual(sorted(result["files"]), ["README.txt", "filter-chain.conf", "tuning.conf"])
        chain = (folder / "filter-chain.conf").read_text()
        for needle in ('name = s0_l', 'name = s0_r', 'label = bq_highpass', 'label = bq_lowshelf', 'label = bq_peaking',
                       'name   = limiter', '"alr"   = 0', '"boost" = 0', '"g_in"  = 0.8000', '"th"    = 0.891',
                       'node.name   = "omarchy_speaker_tuning"', 'target.object = "@SPEAKER_SINK@"',
                       'node.dont-move = true', 'node.dont-fallback = true', 'inputs  = [ "s0_l:In" "s0_r:In" ]',
                       'outputs = [ "limiter:out_l" "limiter:out_r" ]', '{ output = "s3_l:Out" input = "limiter:in_l" }'):
            self.assertIn(needle, chain, needle)
        self.assertNotIn("bankstown", chain)
        self.assertNotIn("loud_comp", chain)
        tuning = (folder / "tuning.conf").read_text()
        for needle in ('match_sku=("EXE14")', "sink_pattern='^alsa_output.pci-test.analog-stereo$'",
                       'description="SLIMBOOK Executive speakers"', 'bass_group_delay_swing_ms="2.5"',
                       'limiter_headroom_db="1.2"', 'dynamic_range_delta_lu="0.3"', 'validated_by=""',
                       'derived_from="Omarchy Speaker Calibrator'):
            self.assertIn(needle, tuning, needle)

    def test_deep_bass_becomes_bankstown_s_recipe_in_built_in_nodes(self):
        self.install_active(self.profile(deep_bass="on"))
        fake_metrics = {"bass_group_delay_swing_ms": 2.5, "limiter_headroom_db": 1.2, "peak_dbfs": -2.2,
                        "dynamic_range_delta_lu": 0.3, "signal": "pink noise"}
        with mock.patch.object(speaker_calibrate, "vendor_metrics", lambda *a, **k: fake_metrics):
            result = speaker_calibrate.vendor_tuning()
        chain = (Path(result["directory"]) / "filter-chain.conf").read_text()
        for needle in ('name = hb_in_l  label = copy', 'name = hb_cl_l  label = clamp        control = { "Min" = -10 "Max" = 10 }',
                       'label = bq_lowpass   control = { "Freq" = 190 "Q" = 0.707 }',   # ceil at the knee
                       'label = bq_lowpass   control = { "Freq" = 570 "Q" = 0.707 }',   # three times the knee
                       '"Mult" = 3.5 "Add" = 0', 'label = exp          control = { "Base" = 0.367879441 }',
                       'label = log          control = { "Base" = 2.718281828 "M1" = 1 "M2" = 1 }',
                       'inputs  = [ "hb_in_l:In" "hb_in_r:In" ]',
                       '{ output = "hb_cl_l:Out" input = "hb_mix_l:In 1" }', '{ output = "hb_fl_r:Out" input = "hb_mix_r:In 2" }',
                       '{ output = "hb_mix_l:Out" input = "s0_l:In" }', "own recipe, in built-in nodes"):
            self.assertIn(needle, chain, needle)
        scale = speaker_calibrate.HARMONIC_SCALE * speaker_calibrate.HARMONIC_AMOUNT
        self.assertIn(f'"Mult" = {2 * scale:.6f} "Add" = {-scale:.6f}', chain)
        # No negative multiplier anywhere: PipeWire's linear node drops the sign.
        for line in chain.splitlines():
            if "label = linear" in line:
                self.assertNotIn('"Mult" = -', line, line)
        # The node chain's arithmetic is a tanh with no constant left over: the
        # last stage computes 2 s - 1 == tanh(u), so silence in is silence out
        # and a graph that starts from zero state has nothing to step through.
        u = np.linspace(-17.0, 17.0, 2001)
        s = np.exp(-np.log(1.0 + np.exp(-2.0 * u)))
        self.assertLess(float(np.max(np.abs(2.0 * s - 1.0 - np.tanh(u)))), 1e-6)
        controls = speaker_calibrate.harmonic_controls(190.0, True)
        self.assertAlmostEqual(controls["hb_out_l:Add"], -0.5 * controls["hb_out_l:Mult"], places=5)
        off = speaker_calibrate.harmonic_controls(190.0, False)
        self.assertEqual((off["hb_out_l:Mult"], off["hb_out_l:Add"]), (0.0, 0.0))
        tuning = (Path(result["directory"]) / "tuning.conf").read_text()
        self.assertIn("Deep bass is included", tuning)

    def test_metrics_come_from_a_simulated_pass_through_the_chain(self):
        sections = speaker_calibrate.vendor_sections(self.profile()["fit"])
        with mock.patch.object(speaker_calibrate, "VENDOR_SIMULATION_SECONDS", 2.0):
            metrics = speaker_calibrate.vendor_metrics(sections, 0.8, 48000)
            harmonics = speaker_calibrate.vendor_harmonics(self.profile(deep_bass="on"))
            with_bass = speaker_calibrate.vendor_metrics(sections, 0.8, 48000, harmonics=harmonics)
        self.assertEqual(harmonics["ceil_hz"], 190.0)
        self.assertGreater(with_bass["peak_dbfs"], metrics["peak_dbfs"] - 0.01)
        self.assertGreater(metrics["bass_group_delay_swing_ms"], 0.0)
        self.assertLess(metrics["peak_dbfs"], 0.0)
        self.assertAlmostEqual(metrics["limiter_headroom_db"], -1.0 - metrics["peak_dbfs"], places=1)
        self.assertIn("pink noise", metrics["signal"])
        if metrics["dynamic_range_delta_lu"] is not None:
            self.assertLess(abs(metrics["dynamic_range_delta_lu"]), 10.0)


class InstallDefaultsTests(unittest.TestCase):
    def test_a_new_calibration_follows_the_volume_by_default(self):
        self.assertEqual(speaker_calibrate.LOUDNESS_COMPENSATION_DEFAULT, "on")

    def test_installing_starts_or_idles_the_tracker_to_match_the_profile(self):
        calls = []
        patches = [
            mock.patch.object(speaker_calibrate, "install_profile", lambda profile: "live"),
            mock.patch.object(speaker_calibrate, "filter_config", lambda *a, **k: "graph"),
            mock.patch.object(speaker_calibrate, "sink_volume_db", lambda sink: 0.0),
            mock.patch.object(speaker_calibrate, "listening_sink", lambda profile: "sink"),
            mock.patch.object(speaker_calibrate, "start_loudness_tracker", lambda: calls.append("start")),
            mock.patch.object(speaker_calibrate, "idle_loudness_tracker", lambda: calls.append("idle")),
        ]
        for patch in patches:
            patch.start(); self.addCleanup(patch.stop)
        base = {"quality": {"accepted": True}, "fit": {"filters": []}, "speaker": {"name": "s"}}
        speaker_calibrate.install_now({**base, "loudness_compensation": "on"})
        speaker_calibrate.install_now({**base, "loudness_compensation": "off"})
        self.assertEqual(calls, ["start", "idle"])


class VendorTrialTests(unittest.TestCase):
    """Telling whose graph plays, and staging Omarchy's tree for a trial."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); root = Path(self.folder.name)
        self.data = root / "data"; self.data.mkdir(0o700)
        self.share = root / "omarchy"
        (self.share / "bin").mkdir(parents=True); (self.share / "bin" / "omarchy-hw-match").write_text("#!/bin/sh\n")
        (self.share / "default" / "audio" / "tunings" / "dell-xps-2026").mkdir(parents=True)
        (self.share / "default" / "audio" / "tunings" / "dell-xps-2026" / "tuning.conf").write_text("match_sku=(x)\n")
        (self.share / "default" / "audio" / "filter-chain-host.conf").write_text("host\n")
        (self.share / "default" / "systemd" / "user").mkdir(parents=True)
        (self.share / "default" / "systemd" / "user" / "omarchy-speaker-tuning.service").write_text("[Unit]\n")
        self.patches = [
            mock.patch.object(speaker_calibrate, "DATA", self.data),
            mock.patch.object(speaker_calibrate, "FRAGMENT", self.data / "90-tuning.conf"),
            mock.patch.object(speaker_calibrate, "VENDOR_TRIAL", self.data / "vendor-trial.json"),
            mock.patch.object(speaker_calibrate, "VENDOR_OVERLAY", self.data / "omarchy-path"),
            mock.patch.object(speaker_calibrate, "OMARCHY_SHARE", self.share),
        ]
        for patch in self.patches:
            patch.start(); self.addCleanup(patch.stop)
        self.addCleanup(self.folder.cleanup)

    @mock.patch.object(speaker_calibrate, "pactl_json", lambda kind: [])
    def test_whose_graph_is_playing(self):
        fragment = self.data / "90-tuning.conf"
        self.assertEqual(speaker_calibrate.graph_kind(), "none")
        fragment.write_text("# Generated by Omarchy Speaker Calibrator. Boosts...\ncontext.modules = []\n")
        self.assertEqual(speaker_calibrate.graph_kind(), "calibrator")
        fragment.write_text("# SLIMBOOK Executive speaker tuning.\n#\n# Fitted by the Omarchy Speaker Calibrator 1.1.0 from...\n")
        self.assertEqual(speaker_calibrate.graph_kind(), "vendor-trial")
        fragment.write_text("# Dell XPS 14 / XPS 16 (2026) speaker tuning.\ncontext.modules = []\n")
        self.assertEqual(speaker_calibrate.graph_kind(), "other")
        (self.data / "vendor-trial.json").write_text('{"slug": "x"}')
        self.assertFalse(speaker_calibrate.vendor_trial_active())
        fragment.write_text("# x speaker tuning.\n# Fitted by the Omarchy Speaker Calibrator\n")
        self.assertTrue(speaker_calibrate.vendor_trial_active())

    def test_a_trial_beside_the_calibration_gets_its_own_names_and_the_real_target(self):
        chain = ('capture.props = { node.name = "omarchy_speaker_tuning" }\n'
                 'playback.props = { node.name = "omarchy_speaker_tuning_output" target.object = "@SPEAKER_SINK@" }\n'
                 'node.description = "Laptop Speakers"\n')
        graph = speaker_calibrate.trial_graph(chain, "alsa_output.pci-test.analog-stereo")
        self.assertIn('node.name = "omarchy_speaker_trial" ', graph)
        self.assertIn('node.name = "omarchy_speaker_trial_output"', graph)
        self.assertIn('target.object = "alsa_output.pci-test.analog-stereo"', graph)
        self.assertNotIn("omarchy_speaker_tuning", graph)
        self.assertNotIn("@SPEAKER_SINK@", graph)
        self.assertIn("omarchy-speaker-trial.conf", speaker_calibrate.TRIAL_UNIT_TEXT)
        self.assertNotIn("omarchy-speaker-tuning.conf", speaker_calibrate.TRIAL_UNIT_TEXT)

    def test_every_unit_runs_in_pipewires_own_sandbox(self):
        loudness = speaker_calibrate.LOUDNESS_UNIT_TEXT.format(tracker='"/x.py"')
        for text in (speaker_calibrate.UNIT_TEXT, speaker_calibrate.TRIAL_UNIT_TEXT, loudness):
            service = text.split("[Service]")[1].split("[Install]")[0]
            self.assertIn(speaker_calibrate.UNIT_SANDBOX, service)
        # The filter-chain's data thread is made realtime through RTKit.
        for text in (speaker_calibrate.UNIT_TEXT, speaker_calibrate.TRIAL_UNIT_TEXT):
            self.assertIn("RestrictRealtime=no", text)
        self.assertIn("RestrictRealtime=yes", loudness)

    def test_the_tracker_path_is_one_argument_whatever_the_directory_is_called(self):
        self.assertEqual(speaker_calibrate.unit_quoted('/a b/%h"x.py'), '"/a b/%%h\\"x.py"')

    def test_the_overlay_links_omarchy_and_holds_only_the_rendered_tuning(self):
        rendered = {"slug": "slimbook-executive", "tuning": 'description="x"\n', "chain": "context.modules = []\n"}
        overlay = speaker_calibrate.build_vendor_overlay(rendered)
        self.assertTrue((overlay / "bin").is_symlink())
        self.assertEqual((overlay / "bin").resolve(), (self.share / "bin").resolve())
        self.assertTrue((overlay / "default" / "systemd").is_symlink())
        self.assertTrue((overlay / "default" / "audio" / "filter-chain-host.conf").is_symlink())
        tunings = overlay / "default" / "audio" / "tunings"
        self.assertFalse(tunings.is_symlink())
        self.assertEqual(sorted(p.name for p in tunings.iterdir()), ["slimbook-executive"])
        conf = tunings / "slimbook-executive" / "tuning.conf"
        self.assertFalse(conf.is_symlink())
        self.assertEqual(conf.read_text(), 'description="x"\n')
        # Rebuilt from scratch on every trial.
        speaker_calibrate.build_vendor_overlay({**rendered, "slug": "other-machine"})
        self.assertEqual(sorted(p.name for p in tunings.iterdir()), ["other-machine"])



class FakeRecorder:
    """Stands in for the pw-record Popen object."""

    def __init__(self, *, hangs=False):
        self.signals = []
        self.killed = False
        self.hangs = hangs
        self.waits = 0

    def poll(self):
        return None if not self.signals and not self.killed else 0

    def send_signal(self, signum):
        self.signals.append(signum)

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        self.waits += 1
        if self.hangs and not self.killed:
            raise subprocess.TimeoutExpired("pw-record", timeout)
        return 0


class PluginDirectoryHygieneTests(unittest.TestCase):
    """The helper must never write into the plugin directory (issue #2)."""

    def test_importing_the_helper_switches_bytecode_writing_off(self):
        self.assertTrue(sys.dont_write_bytecode)
        source = Path(speaker_calibrate.__file__).read_text()
        self.assertLess(source.index("sys.dont_write_bytecode = True"),
                        source.index("from calibration_io import"))

    def test_tracker_does_the_same_before_loading_the_helper(self):
        source = (Path(speaker_calibrate.__file__).parent / "loudness-tracker.py").read_text()
        self.assertLess(source.index("sys.dont_write_bytecode = True"), source.index("HELPER ="))


class RecorderCleanupTests(unittest.TestCase):
    """A cancelled or failed measurement leaves no pw-record behind (issue #1)."""

    def test_playback_failure_still_stops_the_recorder(self):
        recorder = FakeRecorder()
        with mock.patch.object(speaker_calibrate.subprocess, "Popen", return_value=recorder) as popen, \
                mock.patch.object(speaker_calibrate, "run", side_effect=subprocess.CalledProcessError(1, "pw-play")), \
                mock.patch.object(speaker_calibrate, "pactl_json", return_value=[{"name": "alsa_output.synthetic"}]), \
                mock.patch.object(speaker_calibrate.time, "sleep"):
            # In words: it is what the panel shows.
            with self.assertRaisesRegex(ValueError, "did not play to the end on the speaker output"):
                speaker_calibrate.record_while_playing(
                    "alsa_output.synthetic", "mic", 1, Path("/tmp/p.wav"), Path("/tmp/r.wav"), 0, 0)
        self.assertEqual(recorder.signals, [speaker_calibrate.signal.SIGINT])
        self.assertEqual(recorder.waits, 1)
        # The recorder is told to follow the helper if the helper is killed outright.
        self.assertIs(popen.call_args.kwargs["preexec_fn"], speaker_calibrate.die_with_parent)

    def test_a_recorder_that_ignores_sigint_is_killed(self):
        recorder = FakeRecorder(hangs=True)
        speaker_calibrate.stop_recorder(recorder)
        self.assertEqual(recorder.signals, [speaker_calibrate.signal.SIGINT])
        self.assertTrue(recorder.killed)

    def test_an_already_finished_recorder_is_not_signalled(self):
        recorder = FakeRecorder()
        recorder.killed = True  # poll() reports it gone
        speaker_calibrate.stop_recorder(recorder)
        self.assertEqual(recorder.signals, [])

    def test_sigterm_becomes_a_normal_exit(self):
        with self.assertRaises(SystemExit) as caught:
            speaker_calibrate.exit_on_terminate(speaker_calibrate.signal.SIGTERM, None)
        self.assertEqual(caught.exception.code, 143)



def load_tracker():
    path = Path(speaker_calibrate.__file__).parent / "loudness-tracker.py"
    spec = importlib.util.spec_from_file_location("loudness_tracker", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LoudnessRampTests(unittest.TestCase):
    """A volume change reaches the graph as a short ramp, not one jump."""

    def test_a_small_change_is_one_write_of_the_whole_target(self):
        start = speaker_calibrate.loudness_controls(-20.0, True, 1.0)
        target = speaker_calibrate.loudness_controls(-20.3, True, 1.0)
        self.assertEqual(speaker_calibrate.loudness_ramp(start, target), [target])

    def test_a_volume_step_is_walked_in_half_decibel_writes(self):
        # Levels above the compensator's floor, where a step still moves it;
        # in this range the contour level moves twice as far as the volume.
        start = speaker_calibrate.loudness_controls(-8.0, True, 1.0)
        target = speaker_calibrate.loudness_controls(-7.25, True, 1.0)
        ramp = speaker_calibrate.loudness_ramp(start, target)
        self.assertEqual(len(ramp), 3)
        self.assertEqual(ramp[-1], target)
        for write in ramp[:-1]:
            self.assertEqual(set(write), {"loudcomp:volume", "limiter:g_in"})
        volumes = [start["loudcomp:volume"]] + [w["loudcomp:volume"] for w in ramp]
        gains = [start["limiter:g_in"]] + [w["limiter:g_in"] for w in ramp]
        for before, after in zip(volumes, volumes[1:]):
            self.assertAlmostEqual(after - before, 0.5, places=2)
        # The make-up walks in decibels too, so the two never drift apart.
        for before, after in zip(gains, gains[1:]):
            self.assertAlmostEqual(20 * np.log10(after / before), 20 * np.log10(target["limiter:g_in"] / start["limiter:g_in"]) / 3, places=3)

    def test_a_large_jump_takes_bigger_steps_instead_of_lagging(self):
        start = speaker_calibrate.loudness_controls(-15.0, True, 1.0)
        target = speaker_calibrate.loudness_controls(0.0, True, 1.0)
        ramp = speaker_calibrate.loudness_ramp(start, target)
        self.assertEqual(len(ramp), speaker_calibrate.LOUDNESS_RAMP_MAX_WRITES)
        self.assertEqual(ramp[-1], target)


class FakeTrackerHelper:
    """The slice of the helper the tracker touches, with writes recorded."""

    def __init__(self):
        self.writes = []
        self.loudness_controls = speaker_calibrate.loudness_controls
        self.loudness_ramp = speaker_calibrate.loudness_ramp

    def tuning_node_id(self):
        return 7

    def write_controls(self, node, controls):
        self.writes.append((node, dict(controls)))
        return True


class TrackerRampTests(unittest.TestCase):
    def setUp(self):
        self.module = load_tracker()
        self.helper = FakeTrackerHelper()
        self.tracker = self.module.Tracker(self.helper)
        self.tracker.node = 7
        self.tracker.input_gain = 1.0

    def test_shelf_tracks_with_compensation_off(self):
        self.tracker.fit = {"bass_protection": {"shelf_cap_db": 2.4}, "bass_shelf": {"gain_db": 2.4}}
        self.tracker.compensation = False
        self.helper.dynamic_bass_controls = speaker_calibrate.dynamic_bass_controls
        with mock.patch.object(self.module.time, "sleep"):
            self.tracker.apply(-10)
            self.tracker.apply(0)
        gains = [c["bs_l:Gain"] for _, c in self.helper.writes]
        self.assertEqual(gains, sorted(gains, reverse=True))
        self.assertGreater(len(gains), 2)
        self.assertEqual((gains[0], gains[-1]), (2.4, 0))
        for _, controls in self.helper.writes:
            self.assertEqual(controls["bs_l:Gain"], controls["bs_r:Gain"])
            self.assertEqual(controls.get("loudcomp:enabled", 0), 0)

    def test_the_first_level_is_applied_in_one_write(self):
        with mock.patch.object(self.module.time, "sleep"):
            self.assertTrue(self.tracker.apply(-20.0))
        self.assertEqual(len(self.helper.writes), 1)
        self.assertEqual(self.tracker.applied_db, -20.0)

    def test_a_later_level_is_ramped_from_the_applied_one(self):
        self.tracker.applied_db = -8.0
        with mock.patch.object(self.module.time, "sleep") as sleep:
            self.assertTrue(self.tracker.apply(-6.5))
        expected = speaker_calibrate.loudness_ramp(
            speaker_calibrate.loudness_controls(-8.0, True, 1.0),
            speaker_calibrate.loudness_controls(-6.5, True, 1.0))
        self.assertGreater(len(expected), 1)
        self.assertEqual([w for _, w in self.helper.writes], expected)
        self.assertEqual(sleep.call_count, len(expected) - 1)
        self.assertEqual(self.tracker.applied_db, -6.5)

    def test_switching_off_is_immediate(self):
        self.tracker.applied_db = -20.0
        with mock.patch.object(self.module.time, "sleep"):
            self.assertTrue(self.tracker.apply(0.0, enabled=False))
        self.assertEqual(len(self.helper.writes), 1)
        self.assertIsNone(self.tracker.applied_db)

    def test_a_burst_of_volume_events_is_applied_once(self):
        import os
        read_end, write_end = os.pipe()
        os.write(write_end, b"Event 'change' on sink #59\n" * 5)
        os.close(write_end)

        class FakeSubscription:
            stdout = os.fdopen(read_end, "rb", buffering=0)
            def terminate(self): pass
            def wait(self, timeout=None): return 0
            def kill(self): pass

        followed = []
        self.tracker.follow_volume = lambda: followed.append(True) or True
        with mock.patch.object(self.module.subprocess, "Popen", return_value=FakeSubscription()):
            self.assertFalse(self.tracker.watch())  # the subscription ended
        self.assertEqual(followed, [True])

    def test_a_stop_ends_the_wait_for_the_next_volume_change(self):
        import threading
        # A subscription on which nothing ever happens, as on a machine whose
        # volume nobody touches while the session is being closed.
        quiet = subprocess.Popen(["/usr/bin/sleep", "30"], stdout=subprocess.PIPE, bufsize=0)
        ended = []
        with mock.patch.object(self.module.subprocess, "Popen", return_value=quiet):
            watching = threading.Thread(target=lambda: ended.append(self.tracker.watch()), daemon=True)
            watching.start()
            deadline = time.monotonic() + 2.0
            while self.tracker.events is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.tracker.stop()
            watching.join(timeout=2.0)
        try:
            self.assertFalse(watching.is_alive(), "still waiting for a volume change after the stop")
            self.assertIsNone(self.tracker.events)
        finally:
            quiet.kill()
            quiet.wait()

    def test_a_stop_that_came_before_the_subscription_does_not_wait_on_it(self):
        class NeverRead:
            terminated = False
            class stdout:
                @staticmethod
                def readline():
                    raise AssertionError("waited on a subscription after the stop")
                @staticmethod
                def close(): pass
            def terminate(self): self.terminated = True
            def wait(self, timeout=None): return 0
            def kill(self): pass

        subscription = NeverRead()
        self.tracker.stop()
        with mock.patch.object(self.module.subprocess, "Popen", return_value=subscription):
            self.assertTrue(self.tracker.watch())
        self.assertTrue(subscription.terminated)

    def test_the_wait_before_a_retry_ends_at_a_stop(self):
        with mock.patch.object(self.module, "RETRY_SECONDS", 0.3):
            started = time.monotonic()
            self.tracker.pause()
            self.assertGreaterEqual(time.monotonic() - started, 0.25)
        self.tracker.stop()
        started = time.monotonic()
        self.tracker.pause()
        self.assertLess(time.monotonic() - started, 0.2)

    def test_a_follower_that_cannot_reach_the_filter_still_stops_at_once(self):
        import threading
        self.tracker.wanted = lambda: True
        self.tracker.follow_volume = lambda: False       # the filter is not there yet
        running = threading.Thread(target=self.tracker.run, daemon=True)
        running.start()
        time.sleep(0.2)
        self.tracker.stop()
        running.join(timeout=1.0)
        self.assertFalse(running.is_alive(), "slept its whole retry time after the stop")


class FakeSession:
    """A control session that records writes and can be told to refuse one."""

    opened = 0

    def __init__(self):
        FakeSession.opened += 1
        self.writes = []
        self.closed = False
        self.refuse_at = None

    def write(self, node, controls):
        if self.refuse_at is not None and len(self.writes) >= self.refuse_at:
            return False
        self.writes.append(dict(controls))
        return True

    def close(self):
        self.closed = True


class SessionHelper(FakeTrackerHelper):
    """The helper as this version ships it: it can open a session."""

    ControlSession = FakeSession


class TrackerSessionTests(unittest.TestCase):
    """A ramp goes through one session instead of a process per write."""

    def setUp(self):
        self.module = load_tracker()
        FakeSession.opened = 0
        self.tracker = self.module.Tracker(SessionHelper())
        self.tracker.node = 7
        self.tracker.input_gain = 1.0
        self.tracker.applied_db = -8.0

    def ramp(self, target):
        with mock.patch.object(self.module.time, "sleep"):
            return self.tracker.apply(target)

    def test_volume_events_leave_bypass_alone(self):
        self.tracker.helper.compare_state = lambda: {"bypass": True}
        self.assertTrue(self.tracker.follow_volume())
        self.assertIsNone(self.tracker.applied_db)
        self.assertEqual(FakeSession.opened, 0)

    def test_dead_control_client_is_not_a_successful_write(self):
        session = speaker_calibrate.ControlSession(["/usr/bin/false"])
        try:
            self.assertFalse(session.write(7, {"limiter:g_in": 1.0}))
        finally:
            session.close()

    def test_a_ramp_goes_through_one_session_and_its_last_step_reports(self):
        sessions = []
        opened = FakeSession.__init__
        with mock.patch.object(FakeSession, "__init__",
                               lambda session: (opened(session), sessions.append(session))[0]):
            self.assertTrue(self.ramp(-6.5))
        expected = speaker_calibrate.loudness_ramp(
            speaker_calibrate.loudness_controls(-8.0, True, 1.0),
            speaker_calibrate.loudness_controls(-6.5, True, 1.0))
        self.assertGreater(len(expected), 2)
        self.assertEqual(len(sessions), 1)
        # Every step is streamed, the one that stays included: a stream still
        # working through its steps then ends on the same values.  That one
        # also has an exit code behind it.
        self.assertEqual(sessions[0].writes, expected)
        self.assertEqual([controls for _, controls in self.tracker.helper.writes], expected[-1:])
        self.assertEqual(self.tracker.applied_db, -6.5)

    def test_a_second_level_reuses_the_open_session(self):
        self.ramp(-6.5)
        self.tracker.applied_db = -6.5
        self.assertTrue(self.ramp(-5.0))
        self.assertEqual(FakeSession.opened, 1)

    def test_a_client_that_never_stops_talking_does_not_stall_or_fail_a_write(self):
        # An interactive pw-cli prints every object that comes and goes on the
        # bus.  Read between ramps only, that filled its pipe and the next
        # volume change failed; waiting for it to go quiet never ended.
        session = speaker_calibrate.ControlSession(["/usr/bin/yes", "remote 0 added global: id 71"])
        try:
            started = time.monotonic()
            for _ in range(20):
                self.assertTrue(session.write(7, {"limiter:g_in": 1.0}))
            self.assertLess(time.monotonic() - started, 1.5)
        finally:
            session.close()

    def test_one_write_alone_opens_no_session(self):
        self.tracker.applied_db = None
        self.assertTrue(self.ramp(-20.0))
        self.assertEqual(FakeSession.opened, 0)
        self.assertEqual(len(self.tracker.helper.writes), 1)

    def test_a_last_step_that_is_refused_is_not_taken_as_applied(self):
        self.tracker.helper.write_controls = lambda node, controls: False
        self.assertFalse(self.ramp(-6.5))
        self.assertIsNone(self.tracker.node)
        self.assertEqual(self.tracker.applied_db, -8.0)

    def test_a_volume_at_zero_is_a_level_like_any_other(self):
        at_zero = speaker_calibrate.parse_sink_volume_db(
            "Volume: front-left: 0 /   0% / -inf dB,   front-right: 0 /   0% / -inf dB")
        self.assertEqual(at_zero, -120.0)
        # Unchanged has to compare as unchanged, or every event writes the controls again:
        # minus infinity less minus infinity is not a number, and not less than anything.
        self.tracker.helper.sink_volume_db = lambda sink: at_zero
        self.tracker.helper.VIRTUAL_SINK = "omarchy_speaker_tuning"
        self.tracker.wanted = lambda: True
        self.tracker.applied_db = None
        self.assertTrue(self.tracker._follow_volume())
        written = len(self.tracker.helper.writes)
        self.assertEqual((self.tracker.applied_db, written), (-120.0, 1))
        self.assertTrue(self.tracker._follow_volume())
        self.assertEqual(len(self.tracker.helper.writes), written)

    def test_a_refused_step_drops_the_session_and_reports_failure(self):
        self.tracker.session = FakeSession()
        self.tracker.session.refuse_at = 1
        self.assertFalse(self.ramp(-6.5))
        self.assertIsNone(self.tracker.session)
        self.assertIsNone(self.tracker.node)
        # The level was not taken, so the next move is applied from scratch.
        self.assertEqual(self.tracker.applied_db, -8.0)


class MicrophoneArchiveIdentityTests(unittest.TestCase):
    """One record is kept per kind; the panel must know which device made it."""

    def test_the_summary_carries_the_device_name_when_the_record_has_it(self):
        directory = Path(tempfile.mkdtemp())
        (directory / "external.json").write_text(json.dumps({
            "kind": "external", "created_at": "2026-09-16T20:55:00+00:00",
            "microphone": "Usb Microphone Mono",
            "microphone_name": "alsa_input.usb-Usb_Microphone-00.mono-fallback",
            "calibration_file": None, "verdict": "warning",
        }))
        (directory / "internal.json").write_text(json.dumps({
            "kind": "internal", "created_at": "2026-09-09T20:26:00+00:00",
            "microphone": "Built-in Audio Analog Stereo", "calibration_file": None, "verdict": "pass",
        }))
        saved = speaker_calibrate.MICROPHONE_ARCHIVE
        speaker_calibrate.MICROPHONE_ARCHIVE = directory
        try:
            found = speaker_calibrate.archived_microphones()
        finally:
            speaker_calibrate.MICROPHONE_ARCHIVE = saved
        self.assertEqual(found["external"]["name"], "alsa_input.usb-Usb_Microphone-00.mono-fallback")
        self.assertEqual(found["external"]["microphone"], "Usb Microphone Mono")
        # A record from before the name was kept: the panel falls back to the label.
        self.assertEqual(found["internal"]["name"], "")
        self.assertEqual(found["internal"]["warnings"], [])

    def test_the_summary_carries_the_reasons_for_a_warning(self):
        directory = Path(tempfile.mkdtemp())
        (directory / "external.json").write_text(json.dumps({
            "kind": "external", "created_at": "2026-09-16T20:45:00+00:00", "microphone": "m",
            "microphone_name": "n", "calibration_file": None, "verdict": "warning",
            "warnings": ["The accepted test signal peaked at only -21.5 dBFS.", "<b>x</b>", 7],
        }))
        saved = speaker_calibrate.MICROPHONE_ARCHIVE
        speaker_calibrate.MICROPHONE_ARCHIVE = directory
        try:
            found = speaker_calibrate.archived_microphones()
        finally:
            speaker_calibrate.MICROPHONE_ARCHIVE = saved
        reasons = found["external"]["warnings"]
        self.assertEqual(reasons[0], "The accepted test signal peaked at only -21.5 dBFS.")
        self.assertEqual(len(reasons), 2)
        self.assertNotIn("<", reasons[1])

    def test_the_panel_matches_a_row_to_its_own_record_only(self):
        source = (Path(speaker_calibrate.__file__).parent / "Panel.qml").read_text()
        note = source[source.index("function microphoneRecord"):source.index("function calibrationMicrophone")]
        self.assertIn("record.name === entry.name", note)
        self.assertIn("record.microphone === entry.description", note)
        self.assertIn("active.name === entry.name", note)
        self.assertNotIn("active.internal === entry.internal", note)
        self.assertIn("record.warnings", note)



class DeviceSelectionTests(unittest.TestCase):
    """The panel must not forget a hand-picked device when its lists refresh."""

    def setUp(self):
        self.source = (Path(speaker_calibrate.__file__).parent / "Panel.qml").read_text()
        start = self.source.index("function selectDevices()")
        self.select = self.source[start:self.source.index("\n  }\n", start)]

    def test_a_refresh_no_longer_reselects_the_built_in_devices(self):
        self.assertNotIn("selectInternalDevices", self.source)
        self.assertIn("function onMicrophonesChanged() { root.selectDevices() }", self.source)
        self.assertIn("function onSinksChanged() { root.selectDevices() }", self.source)

    def test_the_order_is_hand_pick_then_the_calibration_then_built_in(self):
        chosen = self.select.index("deviceIndex(service.microphones, root.chosenMic)")
        calibrated = self.select.index("(profile.microphone || {}).name")
        builtin = self.select.index("firstInternal(service.microphones)")
        self.assertLess(chosen, calibrated)
        self.assertLess(calibrated, builtin)
        chosen = self.select.index("deviceIndex(service.sinks, root.chosenSink)")
        calibrated = self.select.index("(profile.speaker || {}).name")
        builtin = self.select.index("firstInternal(service.sinks)")
        self.assertLess(chosen, calibrated)
        self.assertLess(calibrated, builtin)

    def test_pipewire_s_default_decides_between_built_in_microphones_only(self):
        calibrated = self.select.index("(profile.microphone || {}).name")
        default = self.select.index("defaultInternal(service.microphones)")
        builtin = self.select.index("firstInternal(service.microphones)")
        self.assertLess(calibrated, default)
        self.assertLess(default, builtin)
        start = self.source.index("function defaultInternal(list)")
        helper = self.source[start:self.source.index("\n  }\n", start)]
        # A dock's webcam as the default source must not displace the laptop's
        # own microphone without being picked.
        self.assertIn("list[index].default === true && list[index].internal === true", helper)
        self.assertNotIn("defaultInternal(service.sinks)", self.select)

    def test_a_click_is_remembered_by_name(self):
        self.assertIn("root.chosenMic = modelData.name", self.source)
        self.assertIn("root.chosenSink = modelData.name", self.source)
        self.assertIn("root.chosenChannel = currentIndex", self.source)


class UnitFileTests(unittest.TestCase):
    """A unit is written only when it changed, and systemd reads it when it did."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        ran = mock.patch.object(speaker_calibrate, "run")
        self.ran = ran.start()
        self.addCleanup(ran.stop)

    def reloads(self):
        return [call for call in self.ran.call_args_list
                if call.args[0] == ["systemctl", "--user", "daemon-reload"]]

    def test_an_unchanged_unit_is_left_alone(self):
        unit = self.base / "omarchy-speaker-tuning.service"
        unit.write_text(speaker_calibrate.UNIT_TEXT)
        os.utime(unit, (1_000_000, 1_000_000))
        self.assertFalse(speaker_calibrate.write_unit(unit, speaker_calibrate.UNIT_TEXT))
        self.assertEqual(unit.stat().st_mtime, 1_000_000)
        self.assertEqual(self.reloads(), [])

    def test_a_changed_or_missing_unit_is_written_and_reloaded(self):
        unit = self.base / "omarchy-speaker-tuning.service"
        for before in ("[Service]\nExecStart=/usr/bin/false\n", None):
            if before is None:
                unit.unlink()
            else:
                unit.write_text(before)
            self.ran.reset_mock()
            self.assertTrue(speaker_calibrate.write_unit(unit, speaker_calibrate.UNIT_TEXT))
            self.assertEqual(unit.read_text(), speaker_calibrate.UNIT_TEXT)
            self.assertEqual(len(self.reloads()), 1)

    def test_a_live_install_does_not_leave_systemd_a_stale_unit(self):
        # The calibration installed live never restarts the service, so a
        # unit rewritten with the same bytes stayed marked for a reload.
        names = ("DATA", "PROFILE", "HOST", "FRAGMENT", "UNIT", "LIMITER_PROBE")
        saved = {name: getattr(speaker_calibrate, name) for name in names}
        self.addCleanup(lambda: [setattr(speaker_calibrate, name, value) for name, value in saved.items()])
        speaker_calibrate.DATA = self.base / "data"
        speaker_calibrate.PROFILE = speaker_calibrate.DATA / "active-profile.json"
        speaker_calibrate.HOST = self.base / "pipewire/omarchy-speaker-tuning.conf"
        speaker_calibrate.FRAGMENT = self.base / "pipewire/omarchy-speaker-tuning.conf.d/90-tuning.conf"
        speaker_calibrate.UNIT = self.base / "systemd/user/omarchy-speaker-tuning.service"
        speaker_calibrate.LIMITER_PROBE = self.base / "limiter_stereo.ttl"
        speaker_calibrate.LIMITER_PROBE.write_text("")
        speaker_calibrate.UNIT.parent.mkdir(parents=True)
        speaker_calibrate.UNIT.write_text(speaker_calibrate.UNIT_TEXT)
        os.utime(speaker_calibrate.UNIT, (1_000_000, 1_000_000))
        with mock.patch.object(speaker_calibrate, "library_add"), \
             mock.patch.object(speaker_calibrate, "activate_profile", return_value="live"):
            method = speaker_calibrate.install_profile({"speaker": {"name": "alsa_output.x"}})
        self.assertEqual(method, "live")
        self.assertEqual(speaker_calibrate.UNIT.stat().st_mtime, 1_000_000)
        self.assertEqual(self.reloads(), [])


if __name__ == "__main__":
    unittest.main()
