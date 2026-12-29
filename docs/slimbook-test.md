# Test Speaker Calibrator on a Slimbook

Use this snapshot on an Omarchy laptop with PipeWire, a working desktop bar
and working built-in speakers. The kit contains the modified plugin and
setup scripts. Each laptop needs its own calibration. No Framework profile
or recordings are included.

## Install the local build

Copy `slimbook-speaker-test.tar.gz` to **Downloads** on the Slimbook.
Open a terminal as your desktop user. Use a fresh extraction folder.

```bash
cd ~/Downloads
tar -xzf slimbook-speaker-test.tar.gz
cd slimbook-speaker-test
bash install.sh
```

Setup validates this copy, requests missing Arch packages through Omarchy
(NumPy, SciPy, LSP LV2, ALSA utilities and rtkit), checks the running audio
session and enables the widget on the right of the bar. Package installation
may require internet access and sudo. Setup plays no sound. The plugin is a
local snapshot. Installing the public Git version would fetch different code.

If the calibrator is already installed, setup stops. To preserve an existing
copy at the standard path, first use **Tune the fit → Switch off completely**
if tuning is running. Then run the following from the extracted folder.
Keep the printed backup location. An installation in a different directory
needs to be moved out of the plugins folder separately.

```bash
id=thefreshoffice.speaker-calibrator
backup=$(mktemp -d "$HOME/speaker-calibrator-backup.XXXXXXXX")
echo "$backup"
omarchy plugin disable "$id"
mv -T "$HOME/.config/omarchy/plugins/$id" "$backup/$id" && bash install.sh
```

Your local calibration library is separate from the plugin directory.
To keep a copy before testing, copy
`${XDG_DATA_HOME:-$HOME/.local/share}/omarchy-speaker-calibrator` to a
private backup folder. It can contain audio captures.

If setup copied the files but the widget didn't appear, run these commands
from the Omarchy desktop after the bar has loaded.

```bash
omarchy-shell shell rescanPlugins
omarchy plugin enable thefreshoffice.speaker-calibrator --section right
```

## First run with the built-in mic

1. Unplug headphones and docks. Play a familiar clip through the laptop
   speakers to confirm both channels work. Measuring sets its own volume, so
   the sweeps can be louder than what you were playing. Yours comes back after.
   Pause all playback, close calls and leave the laptop on a stable desk.
2. Open **Speaker Calibrator**. Select the physical laptop speakers and
   the built-in microphone. Use all channels for a microphone array if
   offered. Leave three-position measurement off.
3. Choose **Calibrate speakers** or **Calibrate again**. Expect short
   level probes before the sweeps. Watch for the mic peak and any input gain
   adjustment. An adequate level can stay unchanged. Stay quiet and keep
   speaker volume and lid angle fixed. Stop if the sound is uncomfortable.
4. If the level check stops, check the selected input, hardware mute key,
   automatic gain and noise reduction. Retry in a quiet room. A persistent
   compression warning is a reason to try the USB mic.
5. After a successful fit, choose **Check this calibration**. Keep the
   setup unchanged for the second set of sweeps. Record the verdict, score
   out of 100 and measured target error. An inconclusive check needs a
   retry. The confidence percentage shows how much of the measured range
   supports correction. Missing bass data holds back
   automatic bass boosts, but not the **Fuller bass** switch.
6. Save a local report from the extracted folder before changing settings
   or selecting a different profile.

```bash
bash results.sh > slimbook-internal.json
```

The report contains model, settings, measurement statistics and the
current check. It excludes recordings, paths, serial numbers and device
names. Nothing is uploaded by these scripts. **Share with everyone** is a
separate public action and can be skipped.

## Compare a USB measurement mic

Connect the USB mic and select it explicitly. Place it at the center of your
usual listening position at ear height. Use its matching calibration file
if available. Keep the same desk, volume, lid angle and fit settings. Repeat
calibration and check with one position, then save the result.

```bash
bash results.sh > slimbook-usb.json
```

Compare the two reports for level response, clipping, repeatability,
confidence, bass evidence and target error before and after correction.
Each mic hears a different position. A higher score alone cannot identify
the better-sounding profile. Listen to both library entries at comparable
loudness, especially voices and bass at your normal listening position.

## Optional tests

- **Improve from the check** under **Tune the fit** can play six more
  sweeps for a single-position profile. Keep the mic still. A new fit must
  pass and reduce measured target error by at least 0.15 dB without making
  any broad band worse by more than 0.5 dB. Save the outcome with
  `bash results.sh > slimbook-after.json`. If the panel kept the previous
  fit, note the message too.
- To test repeatability, recalibrate with the same mic and settings, then
  check again. A worse comparable check can restore the previous passing
  profile. Both profiles remain in the library. The first calibration on a
  laptop has no previous check to restore.
- To try **Measure three positions**, use an external mic. Start at the
  center, then move 15–20 cm left and 15–20 cm right of center when
  prompted. Return to center for the check. The score covers that position.
- To listen for distortion, leave **Deep bass** off and toggle **Loudness**
  with the same short clip at a comfortable volume. Note any buzz, rattle
  or pumping and the volume where it starts. Reduce volume if it occurs.
  Checks temporarily silence both effects, so the score cannot assess them.

## Restore normal audio

Use **Tune the fit → Switch off completely** before removing the widget.
If the panel is unavailable, run this while the test plugin is installed.

```bash
id=thefreshoffice.speaker-calibrator
/usr/bin/python3 -B -s "$HOME/.config/omarchy/plugins/$id/speaker-calibrate.py" disable
```

Confirm the physical speakers play again. To remove the test copy from
the bar and keep it outside the plugins folder, run the following.

```bash
id=thefreshoffice.speaker-calibrator
omarchy plugin disable "$id"
saved=$(mktemp -d "$HOME/speaker-test-finished.XXXXXXXX")
mv -T "$HOME/.config/omarchy/plugins/$id" "$saved/$id"
omarchy-shell shell rescanPlugins
```

If you saved an earlier installation, move its plugin directory back to
`~/.config/omarchy/plugins/` and use the rescan and enable commands above.
Select your original profile from the library. The installed Arch packages
and the library remain available.
