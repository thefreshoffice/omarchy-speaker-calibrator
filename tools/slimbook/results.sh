#!/usr/bin/env bash
# Print a small local report. Never send it anywhere.
set -euo pipefail
data="${XDG_DATA_HOME:-$HOME/.local/share}/omarchy-speaker-calibrator"
profile="$data/active-profile.json"
check="$data/verification.json"
if [[ ! -s $profile || ! -s $check ]]; then
  echo "Calibrate and run Check this calibration first." >&2
  exit 1
fi
model=$(cat /sys/class/dmi/id/product_name 2>/dev/null || echo unknown)
jq -e -n --arg model "$model" --slurpfile profiles "$profile" --slurpfile checks "$check" '
  $profiles[0] as $p | $checks[0] as $c |
  if ($p.imported or ($p.created_at == null) or $c.stale or
      $p.created_at != $c.profile_created_at or $p.bass != $c.profile_bass or
      $p.loudness != $c.profile_loudness) then
    error("Run a fresh check for the current local calibration.")
  else
    {
      model: $model, version: $p.plugin_version,
      internal_mic: $p.microphone.internal, positions: (if $p.measurement.positions then 3 else 1 end),
      settings: ($p | {voicing, bass, loudness, channel_trim, loudness_compensation, deep_bass}),
      probe: ($p.measurement.level_search | {status, selected_level_dbfs,
        microphone_gain_db: (.microphone_gain_db // 0), linearity: .linearity.verdict, slope: .linearity.slope}),
      suspended_switches: ($p.measurement.microphone_processing_suspended | length),
      quality: ($p.quality.metrics | {snr_low_db, snr_mid_db, snr_high_db, worst_repeatability_db,
          clipped_samples, maximum_accepted_peak_dbfs}),
      fit: ($p.fit | {filter_count, highpass_hz, trusted_percent: .measurement_evidence.trusted_percent,
          bass_complete: .measurement_evidence.bass_complete, shelf_cap_db: .bass_protection.shelf_cap_db,
          bass_harmonics_db: .bass_protection.harmonic_bands_db.bass}),
      check: ($c | {verdict, score, speaker_volume_db, target_error_db: (.target_error_db |
        {before, planned, measured}), model_error_db: .model_error_db.rms,
        linearity: .level_search.linearity.verdict}),
      refinement: ($p.measurement.refinement.verified | if . then {before_db, measured_db} else null end)
    }
  end'
