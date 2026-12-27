#!/usr/bin/env bash
# Rebuild a transferable snapshot from the current checkout, including local edits.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd)
dest=${1:-"$root/../slimbook-speaker-test.tar.gz"}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
kit="$work/slimbook-speaker-test"
mkdir -p "$kit/plugin"
cp "$root"/{manifest.json,LICENSE,BarWidget.qml,Panel.qml,Service.qml,speaker-calibrate.py,loudness-tracker.py,calibration_{dsp,io,levels,optimizer,share}.py} "$kit/plugin/"
cp "$root"/tools/slimbook/{install,results}.sh "$kit/"
cp "$root/docs/slimbook-test.md" "$kit/SLIMBOOK.md"
omarchy plugin validate "$kit/plugin"
tar -czf "$dest" -C "$work" slimbook-speaker-test
printf 'Wrote %s\n' "$dest"
