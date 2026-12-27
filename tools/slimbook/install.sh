#!/usr/bin/env bash
# Install the local test snapshot on an Omarchy desktop.
set -euo pipefail
cd -- "$(dirname -- "$0")"
id=thefreshoffice.speaker-calibrator
plugins="$HOME/.config/omarchy/plugins"
target="$plugins/$id"

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

(( EUID != 0 )) || fail "Run as your desktop user. The package installer handles sudo."
for cmd in omarchy omarchy-shell jq; do
  command -v "$cmd" >/dev/null || fail "Missing $cmd. Run this in your Omarchy session."
done
omarchy plugin validate ./plugin
jq -e --arg id "$id" '.id == $id' plugin/manifest.json >/dev/null || fail "Unexpected plugin ID."
[[ ! -e $target && ! -L $target ]] || fail "Existing plugin at $target. See SLIMBOOK.md before replacing it."
catalog=$(omarchy plugin catalog)
jq -e --arg id "$id" 'type == "array" and all(.[]; .id != $id)' <<<"$catalog" >/dev/null ||
  fail "Cannot confirm a free plugin ID. Check omarchy plugin catalog for $id."

omarchy pkg add python-numpy python-scipy lsp-plugins-lv2 alsa-utils rtkit
/usr/bin/python3 -B -s -c 'import numpy, scipy.signal, scipy.optimize'
[[ -f /usr/lib/lv2/lsp-plugins.lv2/limiter_stereo.ttl ]] || fail "Missing the LSP stereo limiter."
for cmd in pactl pw-play pw-record pw-cli pw-dump amixer; do
  command -v "$cmd" >/dev/null || fail "Missing $cmd. Check the PipeWire and ALSA packages."
done
pactl info >/dev/null || fail "The PipeWire PulseAudio endpoint is unavailable."
mkdir -p "$plugins"
stage=$(mktemp -d "$plugins/.speaker-test.XXXXXXXX")
trap 'if [[ -n $stage ]]; then rm -rf -- "$stage"; fi' EXIT
cp -R plugin/. "$stage/"
omarchy plugin validate "$stage"
mv -Tn -- "$stage" "$target"
[[ ! -d $stage ]] || fail "Plugin directory appeared during setup. Existing files were kept."
stage=""
echo "Copied to $target. If enabling fails, see SLIMBOOK.md."
omarchy-shell shell rescanPlugins >/dev/null
for ((i = 0; i < 50; i++)); do
  if omarchy plugin list --json | jq -e --arg id "$id" 'any(.[]; .id == $id)' >/dev/null; then
    omarchy plugin enable "$id" --section right
    echo "Open Speaker Calibrator on the right of the bar. No measurement has started."
    exit 0
  fi
  sleep 0.1
done
fail "The shell has not discovered the plugin yet. See SLIMBOOK.md."
