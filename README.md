# Omarchy Speaker Calibrator

![Speaker Calibrator 1.4. Tune it. Prove it. Auto mic levels, fuller bass, headphone-aware, calibration score. The curves across the speaker are the equalizer of a real calibration.](preview.png)

Tune your laptop speakers from the Omarchy bar. The calibrator sets the mic
level, measures each speaker and applies a custom PipeWire equalizer. A
single-position measurement takes about 30 seconds.

**New in 1.4** · [Check your score](#checking-the-result), try
[three positions](#measuring-one-or-three-positions) with an external mic,
or let a second measurement verify a proposed improvement.

## Install

```bash
omarchy plugin add https://github.com/thefreshoffice/omarchy-speaker-calibrator.git --enable
```

Omarchy asks where to put the bar widget. Playing any calibration requires
`lsp-plugins-lv2`. New measurements also need `python-numpy` and
`python-scipy`. If dependencies are missing,
**Install missing packages** at the top of the panel opens a terminal for
approval. The panel checks for completion for up to two minutes. You can
reopen it later to check again.

For a fresh installation with measurement support in one command, use this
instead of the command above. Omarchy skips packages already installed.

```bash
omarchy pkg add python-numpy python-scipy lsp-plugins-lv2 rtkit && omarchy plugin add https://github.com/thefreshoffice/omarchy-speaker-calibrator.git --enable
```

The Python extensions come from Arch so the package manager keeps their
compiled libraries compatible with Python. The plugin runs without a private
Python environment. Omarchy's Git plugin installer has no package dependency
step of its own.

### MacBook10,1 audio setup

On the 12-inch MacBook (2017), the stock audio driver can list the speakers and
microphone while routing them incorrectly. See the [audio diagnosis and tested
configuration](docs/macbook10-internal-audio.md) before calibrating this model.

### Apple Silicon (Asahi)

asahi-audio plays the speakers through a software DSP and puts the raw
microphone array behind one of its own. The speaker side is handled by this
plugin. To calibrate from the built-in array, expose it once:

```bash
cp /usr/share/wireplumber/wireplumber.conf.d/99-asahi.conf \
   ~/.config/wireplumber/wireplumber.conf.d/99-asahi.conf
```

In the copy, find the `node.software-dsp.rules` entry for
`~hw:AppleJ[0-9][0-9][0-9]HPAI,0`, which is the microphone, and set
`hide-parent = false`. Leave the speaker entry hidden. Then apply it:

```bash
systemctl --user restart wireplumber
```

Until then the panel lists the MacBook microphone as unsupported and says why:
that source is the array behind an adaptive beamformer, which re-estimates its
weights while a sweep runs and suppresses sound that does not come from the
user, the speakers included. A correction fitted through it would describe the
beamformer. WirePlumber withdraws every client's access to the raw array, so
the plugin cannot reach it by itself.

The array then appears as `alsa_input.platform-sound.RawMics`, and the panel
offers it as the built-in microphone with one channel per microphone. The copy
shadows Asahi's packaged file, so repeat the one-line change after an
asahi-audio update replaces it.

## Using it

1. **Click the speaker icon** in the bar.
2. **Press Calibrate speakers.** Your built-in speakers and microphones are
   already selected. Pick another microphone and the panel keeps that choice;
   once a calibration is installed it starts from the devices that one was
   made with, whenever they are connected.
3. **Stay quiet for about thirty seconds.** Short probes set the mic level
   before three sweeps play through each speaker.
4. **Listen.** If the measurement passes its quality checks it plays right
   away and goes to the top of the **Calibrations** list. The one you had
   before is right under it: click it to hear it again, and click the new one
   to come back.
5. **Check this calibration.** Leave the mic in place and the volume unchanged.
   A conclusive check shows a score out of 100 and how much closer to the target it is.

![Speaker Calibrator showing a checked result, sharing, five sound switches and the equalizer](screenshot.png)

*Example from a Slimbook Executive 14 with a USB mic. The check gave this
calibration 80/100 and found it 65% closer to the target.*

When a WirePlumber smart filter feeds the selected output, the panel names it
above **Calibrate speakers**. A sweep aimed at the speakers can still go
through that filter. Leave speaker protection on. If an optional EQ should
stay out of the calibration, turn it off and re-scan the devices first.

### Switching calibrations

Every calibration that played is kept in the **Calibrations** list: the last
ten of your own you played, the last twenty shared for your model that you
loaded, and every one you pin, up to twenty pins. Click a row to play it. For the same speakers only the filter's
settings change, so the sound switches without stopping. A calibration for
other speakers, or the first switch after an update, restarts the tuning,
which costs a tick of a few hundredths of a second; only what was playing
through the calibration is put back on it afterwards. Nothing runs or uses
memory for the calibrations that are not playing; they are small files on
disk. The pin keeps one past those
limits until you unpin it, and the bin deletes one that is not playing. If
the list itself is damaged, the panel says so and nothing in it changes until
you move `library/index.json` away; the list is then rebuilt from the
calibrations on disk, without their pins. Deep bass and the loudness
compensation are switches of this machine, so they stay as they are when you
switch.

Middle-click the bar icon to re-scan for devices. If a measurement fails a
quality gate it is kept for diagnosis but never installed, so a bad
measurement cannot make your speakers worse.

In Omarchy's sound menu and output switcher the calibration is the output
called **Calibrated Speakers**; keep that one selected. The raw speaker device
stays listed next to it, because Omarchy hides the hardware only behind its own
laptop tunings ([omacom/omarchy#12191](https://github.com/omacom/omarchy/issues/12191)
asks for the same treatment of this sink). Selecting the raw device plays
around the calibration, and so does an application that switches the default
output on its own.

### The five switches

| Switch | What it does |
| --- | --- |
| **Calibration** | Switch it off to hear the plain speakers, level-matched so only the tone changes. |
| **Fuller bass** | Adds up to 3 dB and backs off at high speaker volume. |
| **Deep bass** | Suggests low notes the speakers cannot physically play, using their harmonics. |
| **Loudness** | Follows the volume: the quieter you play, the more bass comes back, the way hearing needs it. |
| **Make it louder** | Gives back the volume the correction takes away. The limiter works harder at full volume. |

Under the list of calibrations sits **Calibrate again**, with one line naming
the speakers and microphone it will use; **change** opens the pickers, and they
open by themselves before the first calibration. When a device you picked is
not connected, a note under that line says so; the line names what stands in.
Below that, three folds hold the rest, closed each time the panel opens:

- **Tune the fit**: voicing, the three loudness levels, channel balance,
  checking the calibration and improving from the check, and switching it off
  completely.
- **Save and share**: sharing with everyone, saving a file for someone with the
  same machine, saving an Omarchy tuning, and whether to look online for
  calibrations others shared.
- **Measurement details**: the last measurement, its graph, the fitted sections,
  a comparison of what each microphone measured, the last check, and how it all
  works.

## Deep bass, built in

Your speakers are too small to make low notes at all. **Deep bass** plays
their harmonics instead, and your ear fills in the note that is missing: what
lies below the measured knee is saturated and its harmonics between the knee
and three times the knee are added back ahead of the EQ, where the drivers can
play them. The recipe is bankstown's, the bass enhancer James Calligeros wrote
for Asahi Linux (MIT), written out in PipeWire's own built-in nodes, so
nothing has to be installed and it works on every Omarchy machine out of the
box. It is on by default; the switch turns it off.

## How it works

### Measuring one or three positions

**One position is the default.** With an external mic, turn on **Measure
three positions** for a single calibration. Start at ear height in the center
of your listening position. Keep the laptop and microphone
orientation fixed. Move the mic 15–20 cm left of center, then 15–20 cm right
of center. Press the button at each position when ready. Each takes about
30 seconds and has its own level check. You can retry a failed step or cancel
between steps. Only a complete series creates a new calibration.

The fit uses the median response for each speaker after matching the midrange
levels across positions. Where moving the microphone changes the response
substantially, the optimizer trusts the measurement less. One clean repeat
per speaker at every position is held back to validate the fit. Refit uses
the combined curves. Return the mic to the center for **Check**. Its score
covers the center only, so **Improve from the check** is unavailable for
these profiles.

### Sweep analysis

Three exponential sine sweeps per speaker, left and right measured
independently. The analyzer deconvolves the response, finds the direct sound,
and reads the magnitude through a window of fifteen cycles: 150 ms at 100 Hz,
15 ms at 1 kHz, 1.5 ms at 10 kHz. That keeps the desk reflection you also
hear while dropping later room reflections, so the filters are fitted to the
speaker rather than to the room around the microphone.

The room between sweeps is put through the identical deconvolution to measure
the noise floor at every frequency. The resulting signal-to-noise ratio widens
the optimizer's uncertainty wherever the floor is close, which on small
speakers is mostly the bass. Clock drift between playback and recording is
estimated and corrected. Clipping, sweep prominence, alignment, repeatability,
microphone gain stability and harmonic residuals are all checked.

Before the first probe the plugin listens to what the speakers are playing,
at their output, as samples, for a good second. Anything there, however quiet,
stops the measurement with a message before a sound is made: music under the
sweeps would be measured as if it were the speakers. It does not go by the list
of open audio streams, because a player that is paused without closing its
stream looks the same as one that plays, and it does not leave it to the
microphone, which cannot tell quiet music from a fan.

On laptops where the speakers and headphone jack share an output, the plugin
checks the active port before each probe and sweep playback. If it reports
headphones, unplug them and start again. Keep them unplugged while measuring,
as switching ports cannot stop a sweep already playing. A calibration sweep is
played straight to the speakers and stays there: it does not follow another
output that becomes the default meanwhile, and on laptops that take the
speaker output away for headphones it stops instead of moving to them. A
speaker output that cannot be seen right before a sweep ends the measurement.
A check plays through the calibrated output, which sends its sound on as it
does with music, so on those laptops headphones plugged in while one plays
get the rest of that sweep too.

**Every measurement starts from the same point**, a recalibration and a check
as much as the first run. The speakers go to their hardware's 0 dB, which is
100% unless the output can amplify above it, with left and right equal, the microphone's own hardware to 0 dB, and the volume the system
remembers for the playback tool is ignored. A calibration also flattens the running filter. A
muted output, or one at zero, is refused instead of opened up. Your own
volumes come back when the measurement ends, pass or fail, and after a run
that was killed. Speakers or a microphone pulled out during a measurement
get theirs back when they return and the helper next starts, within a week.
Music that is playing, or headphones that are plugged in, stop a measurement
before any volume is raised.

**Then the volume is tested.** Short probes set the sweep level, starting
quietly, while the plugin reads the output itself: a probe that arrives more
than 1 dB louder or quieter than it was asked to stops the measurement
before the full sweeps. The panel shows the microphone peak. A compressed
or expanded response at any input level triggers a confirmation where
possible. Two probes 6 dB apart stay within the tested range. If the
response still looks nonlinear, the plugin stops before the full sweeps. Check mic placement
and automatic gain before retrying.

Setting levels is the plugin's job, the microphone's as much as the speakers'.
What the desktop shows as 100% is the most a microphone can amplify, +16 dB on
one USB microphone and +42 dB on a laptop's own. So a measurement starts where
the hardware adds nothing, and raises the microphone first, on quiet probes.
The speakers only play louder than usual when the microphone's own gain is not
enough. The gain is set to within 1.5 dB of its aim, and the sweeps then play
at the usual level itself, so every measurement of a machine plays the same
sweep: one 3 dB louder measures more bass distortion. A microphone that reports no such point, or whose level cannot be
changed, is measured at the one level it has.

A microphone at full gain can hear its own preamplifier's hiss and the rumble
below the measured band as a loud room, and clip on the quietest probe. When
the level search stops for a reason that points at that, it lowers the microphone's input level a step
(12 dB, three steps at most) and searches again, which also lets the sweeps
play louder and stand further above the room. The level is put back exactly as
it was when the measurement ends, pass or fail, and it is written down before
it is touched, so a measurement that is killed halfway is repaired the next
time the helper starts. The result says when this happened. A room that really
is loud still fails as one: turned down, the probe has to stand clear of what
is left.

When a built-in microphone array offers two or more channels, every channel is
analyzed independently and their raw recordings are never mixed. The responses
are combined with a robust median, and disagreement between microphones is
added to the uncertainty curve, which suppresses risky corrections.

### Fitting

Cuts are the normal solution. The optimizer penalises boosts more than ten
times as strongly, and every filter is cross-validated against a held-out
repeat of the measurement, so a correction has to improve a sweep it was not
fitted to before it is kept.

Smoothing follows the ear's own resolution rather than a fixed fraction of an
octave, and weights peaks over dips: a resonance is audible and worth
removing, while a cancellation of the same depth is usually a null at the
microphone that moves when your head does.

A protective high-pass goes where the measurement says the speaker gives up,
and everything is fitted above that.

### Checking the result

**Check the calibration** replays the sweeps through the installed filter and
measures what actually comes out. It reports how closely the sound follows the
plan and whether it sits closer to the target than the plain speakers did. The
plan is what speakers that obey the filters would read through the check's own
smoothing, so a deep cut is not mistaken for speakers that fall short. A
check is always made with the microphone the calibration was made with, on the
same channels: another microphone would measure the difference between two
microphones, not between the speakers and the plan. If that microphone is not
connected, the button says so and waits. Checks temporarily silence Deep bass and Loudness to isolate
the fitted filters. The panel reports a score out of 100 for a conclusive
check, and how much closer to the target the sound measures. A built-in
microphone is enough for this; an external one can refine the result further.
**Fine correction** under Measurement details shows the percentage of usable
frequency points that meet the optimizer's confidence threshold for boosting.
It says how finely the plugin may correct, not how good the result is.

**Improve from the check** tries two fits using half and all of the reliable
difference between the prediction and the check. It projects each change in
EQ onto the same measured response. Both fits keep the usual safety and
repeatability checks. A candidate must reduce the projected RMS error by at
least 0.15 dB without worsening any broad band by more than 0.5 dB. The
panel temporarily applies the best candidate and plays up to six more
sweeps. Only a passing check that also meets both measured margins replaces
your calibration. Leave the microphone in place and the volume unchanged.

For a new local calibration, the first comparable check can restore the
previous passing calibration if the new one fails, target error rises by at
least 0.15 dB, or a broad band worsens by more than 0.5 dB. Both profiles
stay in the library. This requires matching equipment, position mode and
fit settings, recorded playback levels within 0.5 dB, sweeps that played within
6 dB of each other and at least 80% overlap
of the larger set of usable frequencies. A different mic starts a new
comparison. An inconclusive check leaves the calibration in place.

## Tune the fit

**Flat or Warm.** Flat is balanced with more clarity. Warm is softer and less
sharp for long listening. Both are voicings of the same measurement.

**Louder: Clean, Balanced, Loud.** How much of the loudness the cuts
removed is added back as input gain: none, half, or all of it up to 6 dB.
Loud is the loudest and makes the limiter work hardest. **Make it louder** on
the main view switches between Clean and Loud; the level applies at once.

Voicing and channel balance change the fit itself, so after changing either a
**Refit with these settings** row appears: it fits your last measurement again
and plays the result, and what played before stays in the list.

**Fuller bass** reserves headroom for 3 dB of lift above the
high-pass corner. The shelf keeps its full gain through −3 dB of
physical speaker volume, then eases to half of it at 0 dB, or to less when
the measurement read clear bass distortion at that volume. The volume tracker
does this even with **Loudness** off. Earlier profiles keep their original
fixed shelf until you refit or measure again. A standalone vendor export has
no volume tracker and keeps the fitted shelf fixed.

The analyzer estimates second and third harmonics relative to the fundamental
in four bands from 120 Hz to 6 kHz. A band needs at least two strong frames
in each of at least two clean sweeps. The optimizer uses the worse speaker
in each band. Between −35 and −20 dB of harmonic residual it progressively
reduces the allowed boost for filters whose tuning range touches that band.
At −20 dB or higher it skips those boosts. If either speaker lacks a
reliable bass reading at any position, boosts reaching below 250 Hz are
withheld. The optional shelf is your own choice, so harmonics never reduce
it at ordinary volumes. A measurement plays at full speaker volume, so what it
reads only decides what stays of the shelf there: harmonics below its corner
reduce that from −20 dB, and at −10 dB nothing of it stays at full volume. A
missing bass reading, common on small speakers, does not reduce it.
These thresholds are conservative fitting rules. The reading includes the
microphone and room, and cannot establish the speaker’s maximum clean output.
No extra sweeps are needed for this estimate.

**Channel balance** trims a broadband level difference between the two
speakers, which pulls the stereo image off centre. It only ever acts on a
measurement made with an external microphone at the listening position, only
when the difference stands clear of what the measurement itself varies by, and
only by turning the louder side down. A built-in array sits closer to one
speaker than the other, so what it measures is where it is rather than what
reaches you.

**Loudness**, on the main view, follows the volume and puts back what hearing drops
as the level falls, using the ISO 226:2023 equal-loudness curves. Full volume
is the reference: it does nothing there and more the further down you play.
It shares the background volume tracker with **Fuller bass**. Loudness
starts enabled for a new calibration and keeps its setting across refits.

The tracker keeps running with both of them off, for one more job: keeping
the calibrated output itself out of the way. An update of the plugin replaces
its files and restarts no service, so the first status the panel asks for
after one starts the tracker again on the new version; the filter keeps
playing through that. Nobody has to open the panel for it: the shell builds
the plugin again after an update, and the panel asks for its status as it
loads.

While headphones play in the speakers' place, the sound is theirs. Laptops do
this in two ways: most switch the port of an output the speakers and the jack
share, others remove the speaker output and add a headphone output of the same
sound card. Either way the tracker makes that output the default, so the
headphones never get the speakers' correction and the volume keys reach them.
Unplug them and the sound returns to the calibrated speakers, unless you chose
another output in the meantime. Only headphones on the speakers' own sound
card count; a monitor or a Bluetooth speaker stays yours to choose.

The calibrated output's own volume belongs at 100%, unmuted; you turn the
speakers behind it up and down. If it is turned down or muted anyway, in a
mixer, or by the volume keys while no output stood behind it, the tracker
hands that to the speakers: the same loudness, speakers first, and a mute
stays a mute. A slider that is still being dragged is handed on once, when it
rests, and speakers that have just come back get a second to be given their
own volume first. A balance set on it stays there when the speakers have other
channels than its two. A restart brings the calibrated output up at 100%,
unmuted, because the sound server is told not to restore a volume or mute for
it; what it is turned down by at that moment goes to the speakers first, or
back onto it while the speakers are away. A calibration installed by an older
version gets that the first time the tracker starts, and it takes effect at
the start after that; nothing is restarted for it.

### Which microphones can measure

The list offers real capture devices and nothing else. A Bluetooth headset
appears on the system as a microphone, but its input runs over HFP or HSP:
mono, eight to sixteen kilohertz, with automatic gain and noise suppression
applied inside the headset. It cannot describe a loudspeaker, and a
calibration fitted to one would be correcting for the headset. Those are named
in the panel as connected but unusable rather than quietly dropped.

A laptop also lists its headset jack as a microphone whether or not anything
is in it, and on some machines as a built-in one next to the real array.
PipeWire reports when a jack is empty, so such a source is marked **nothing
plugged in** and is never the automatic choice. Where the hardware cannot
tell, the measurement finds out: a built-in microphone that hears nothing of
the level probe hands over to the laptop's other built-in microphone, and the
result says that it did. It never hands over to an external microphone, and an
external microphone you picked is never replaced.

A microphone that is muted or turned down to zero in the sound settings is
marked as such in the list, and a measurement with it, or through muted
speakers, stops before the first sound with a message that says which device
and why. Nothing is played louder to find out what the settings already say.

An external microphone you picked is never swapped for another one. When it
hears nothing at all and the laptop has a microphone of its own, the failure
offers that one, and one press measures with it for that measurement only;
your pick stays what it was.

The speaker and microphone you pick by hand are remembered across restarts, in
`selection.json` in the plugin's data folder: device names only, and a name is
only honoured while a device of that name is connected.

### When the microphone is processed

Laptops with a digital microphone array often run it through a pipeline inside
the sound firmware: dynamic range compression, automatic gain, noise
suppression. A sweep cannot be measured through that. A compressor turns the
level down exactly where the speakers are loud and up where they are weak, so
the measured curve comes out flatter than the speakers are and the correction
too weak. PipeWire only sees what comes out of the firmware, and recording from
the ALSA device directly reads the same point, so there is no raw stream to ask
for; the mixer switches the firmware exposes are the only handle.

So every measurement, a calibration and a check alike, runs with the
processing switches of the measuring microphone's own sound card switched off,
and puts them back exactly as they were when it ends, pass or fail. Only
switches whose name says they change with the signal are touched (DRC, AGC,
automatic gain, noise suppression, echo cancelling), only on that one card, and
only for the seconds a measurement takes; calls and dictation before and after
are as they were. The switches are recorded before the first one is touched, so
a run that is killed halfway is repaired the next time the helper starts, which
the panel does within seconds. The result says which switches were suspended.
On a Dell XPS 16 this is the difference between a calibration and none: with
its `Microphone Capture DRC switch` on, the level search stops because the
recording will not follow the sweep level.

Not every machine exposes its processing as a switch. The level probes
therefore also check that the recorded level follows the played level
one-for-one. Persistent compression or expansion stops calibration before
the sweeps. The diagnostic command below helps identify processing that
may still be active.

To check a machine without calibrating anything, a few quiet chirps and no
sweeps:

```console
python3 speaker-calibrate.py devices-json          # the speaker and microphone names
python3 speaker-calibrate.py microphone-linearity-json --sink <speaker> --mic <microphone>
```

It probes with the switches as you have them, which a measurement never does,
so it shows what the processing does to the level. With `--bypass` it probes a
second time with those switches off, the way a measurement runs, and puts them
back afterwards.

### Comparing the two microphones

Measurement details keeps the last measurement from each kind of microphone and draws
them on one set of axes, levelled on the 250 Hz to 1 kHz band so you see the
difference in shape rather than in sensitivity, with the difference read out
by band underneath.

This is the honest answer to whether an external microphone is worth it. A
built-in array sits inside the case, inches from one driver and behind
whatever the lid is made of. A measuring microphone sits where your head is.
Where the two curves disagree, the built-in one is describing its own position
rather than the sound that reaches you.

Only the curve is kept, a few kilobytes, never the recording.

## Safety model

The whole point is that a bad measurement cannot damage anything or make the
sound worse than it started.

- The whole correction is held to -15 dB at any frequency, and no single
  filter section cuts deeper than that. With an uncalibrated built-in microphone the
  limit tightens by frequency: -6 dB at 160 Hz, -8 dB at 10 kHz, the full
  -15 dB only in the reliable midrange.
- Boosts are spent from a budget, not merely capped. Every decibel is
  electrical headroom the limiter must be given back, which is the same
  headroom **Make it louder** would otherwise return, and it is also cone
  travel: for the same pressure a driver moves four times as far an octave
  lower. Each decibel is priced by the inverse square of frequency, measured
  from where *this* speaker gives up. The same 4 dB dip at 260 Hz earns
  0.31 dB on a laptop whose knee is at 196 Hz and the full 1.5 dB on speakers
  measured down to 55 Hz. What it cost is recorded in the profile.
- The protective high-pass goes at the highest frequency below 400 Hz where
  the speaker falls more than 15 dB short of its target, clamped to between 50
  and 200 Hz. Below that the cone still travels as far as ever while producing
  almost nothing, so the content is removed rather than amplified. The slope
  doubles only when the corner is at or below 100 Hz, where a steep filter
  cannot be heard. The high-pass is added to the target too, so the optimizer
  never spends filters boosting back what was deliberately removed.
- Every positive correction is matched by automatic input trim plus 1 dB of
  margin, so no band is ever driven more than 5 dB harder than the uncorrected
  speaker at the same volume setting. The limiter ceiling stays at -1 dBFS,
  with auto-level and boost disabled.
- The limiter looks 15 ms ahead and attacks over 15 ms. On the plugin's default
  of 5 ms its gain follows each cycle of a bass note and modulates everything
  played with it, which is heard as clipping the moment it has to work: a
  player turned up to 120 % is enough, because that uses up the headroom the
  loudness contour's bass lift has left. At 15 ms the distortion it adds,
  measured with a microphone in front of the speakers for bass notes from 60
  to 150 Hz, is back at what the speakers do with the limiter idle. It costs
  10 ms of latency.
- Switching the calibration off level-matches the plain speakers to the
  loudness the correction plays at, so the comparison is about tone rather
  than volume. It only ever turns the plain sound down, never up.
- A measurement is always taken with the correction flattened, so the plugin
  can never fit a correction on top of itself.
- The filter graph always has the same shape, so installing or switching
  calibrations updates its controls rather than restarting the audio client.
  When it does have to restart, only the streams that were on the
  calibration are moved back to it.
- Existing tuning files are backed up before replacement, and failed or
  clipped measurements are saved for diagnosis but cannot be installed.

## Ready-made for your machine

A calibration belongs to one model's speakers, so one measured on the same
model is worth having, and on a machine somebody has already calibrated you
need no measurement of your own. The panel's **Ready-made for this machine**
group, above the Calibrate button, lists the calibrations others shared for
your model in the [registry](https://github.com/thefreshoffice/omarchy-speaker-profiles),
best first, each with how it was measured and its score. Looking for them asks
that public registry, so the panel asks first; after a no, one row still offers
to look, and with nothing shared yet it says so. What you shared yourself is
left out while the calibration it came from is still in your list; once the list
has let that one go, the registry's copy is offered back.

One press plays one; what you had stays in the list above, one click away.
Nothing about a shared profile can choose your speaker output or step outside
the limits the optimizer works under.

The score runs from 0 to 100 and comes from the file: a calibrated measuring
microphone counts for more than an external one, which counts for more than the
built-in ones, since those measure the sound at their own position; a result
that was checked with **Check the calibration** counts, and how close it came;
a repeatable measurement counts. A thumbs-up on a profile's page from someone
it works for adds a little. The
[registry](https://github.com/thefreshoffice/omarchy-speaker-profiles) has a
page per machine with every profile's graph.

After a local calibration, **Check this calibration** and **Share with
everyone** appear above the sound switches, with a built-in microphone as
much as with an external one. The panel recommends the check first; you can
share without it, but not after a check that failed. A conclusive check displays a local
score out of 100, calculated without a network request or community votes.
A check can contribute up to 28 points. Changing Fuller bass or the gain
setting makes the old check stale until you switch back or run a new one.
A new upload for the same machine and kind of microphone replaces the old one.

## Sharing a calibration

A calibration is specific to one model's speakers, so it can be handed to
someone with the same machine. Under Save and share, **Save a file to Downloads**
writes the calibration that is playing to your Downloads folder as one file,
named after the machine, the microphone and the date, for example
`slimbook-executive-external-mic-2026-09-16.speaker-calibration.json`. The
file carries the machine it was made on (the vendor, product, SKU and board
from the firmware, the same fields Omarchy keys its own speaker tunings on)
and the speaker device, and nothing about you: no user name, no paths, and no
microphone device name, since a USB device's name carries its serial number.
What kind of microphone it was travels, and whether it had a correction file,
never where that file lives.

A shared file dropped into your Downloads folder appears in the list of
calibrations as **From Downloads**, until it has been loaded or when it is your
own export of a calibration already in the list. A click plays it and adds it to your calibrations; your own stays in the
list, one click away. Your last measurement is left alone, so a refit still
works on your own recording. When the file was made on different hardware the
panel says so, because speakers differ between models and a calibration for
another laptop may sound wrong.
When the exporting machine's speaker device does not exist here, the
calibration is pointed at this machine's speakers instead.

**Save as an Omarchy tuning** renders the same calibration in the layout
Omarchy ships its own laptop tunings in, `tuning.conf` and `filter-chain.conf`
under `default/audio/tunings/<vendor>-<model>/`, into your Downloads folder.
The chain holds only what Omarchy ships: the high-pass, the fitted sections,
the shelves and the limiter, with loudness compensation and volume following
left out. Deep bass travels with it when the switch is on: bankstown's recipe
(the bass below the knee, saturated, its harmonics between the knee and three
times the knee added back ahead of the EQ) is written out in PipeWire's
built-in nodes, so the tuning needs no add-on. `tuning.conf` matches on the DMI product SKU and
the speaker sink name, records where the tuning came from, and reports the
four figures Omarchy asks for: the fit's RMS deviation from its target, the
group delay swing over 30 to 300 Hz from the biquad coefficients, and the
limiter headroom and loudness-range change measured by running a hot master
through the chain (pink noise unless you pass a track:
`speaker-calibrate.py vendor-tuning-json --reference song.flac`). Listen on the
hardware, fill in `validated_by`, and offer it as a pull request to Omarchy.

**Hear the exported tuning** plays it beside the calibration: the rendered
chain starts as a second output, your music is moved onto it, and a PipeWire
stream survives that move without a break, so nothing stops and nothing
restarts. What plays is the plain chain with its built-in deep bass, no
loudness compensation, no volume following. **Back to the calibration** moves
the music back and drops the second output. The faithful check of the files,
through Omarchy's own installer with its matching and verification, is
`speaker-calibrate.py vendor-try-json --installer`; that one restarts the
tuning host, so playback pauses for a second, and `vendor-restore-json` puts
the calibration back.

A shared file never chooses the speaker output. The exporter's device is used
only when this machine's own list has one of exactly that name, and otherwise
the calibration is pointed at this machine's speakers; whatever name a file
carries is never written into a configuration. A file built to upset the
reader is listed as unreadable and nothing more.

Every value a shared file could feed into the filter chain is checked against
the same limits the optimizer works under before anything is loaded: no cut
deeper than 18 dB, no boost above 6 dB, no high-pass above 400 Hz, no trim
beyond 6 dB, at most twelve filters, and a measurement that passed its own
quality checks. A file outside those limits is refused, not repaired. From a
terminal, `speaker-calibrate.py export-json` and
`speaker-calibrate.py import-json --path FILE` do the same.

## What leaves your machine

Nothing, until you press a button that says so. There is no telemetry, no
update check and no account of ours. Two things can reach the internet, both
to one public repository on GitHub,
[omarchy-speaker-profiles](https://github.com/thefreshoffice/omarchy-speaker-profiles),
and neither happens by itself. Apart from those, **Install missing packages**
opens a terminal in which Omarchy's package manager downloads the packages it
names from its own repositories, once you approve that there.

- **Looking for calibrations shared for your machine.** The panel asks once
  whether it may. After a yes it requests one small file, the list for your
  model (`index/<vendor>/<product>.json`), over HTTPS from
  `raw.githubusercontent.com`, about once a day, and a profile's own file when
  you load it. The request carries no cookie, no credential and no identifier;
  GitHub sees your address and which model's list was asked for, as any web
  server would. After a no, or with **Look online for shared calibrations** switched off, nothing is requested.
- **Sharing your calibration.** Only when you press **Share with
  everyone** and then agree. Every time, it first names the GitHub account that
  is signed in on this computer, under which the calibration is stored
  publicly, and sends nothing until you agree to that account; if another one
  is signed in by then, it asks again. Agreeing is also to that exact
  content: if what would be published is no longer what you were asked about
  (another calibration is playing, a check was run, the bass or gain setting
  was switched), nothing is sent, and sharing asks again about what is
  playing then. It sends: the filters, the
  measured and corrected curves, how the measurement went, your machine's model
  as its firmware names it (vendor, product, SKU, board), and the name PipeWire
  gives the laptop's own speakers, which is their place on the board (for
  example `alsa_output.pci-0000_00_1f.3.analog-stereo`). It never contains your
  user name, a path, a microphone's name, the name of a USB or Bluetooth
  output, a serial number, a recording, or free text of any kind. The press
  first asks the GitHub command line tool (`/usr/bin/gh`) which account is
  signed in, which reaches GitHub. If it is, the plugin hands that tool the profile on
  its standard input and the tool submits it under your account; the plugin
  never sees your token, and starts the tool without the environment's `PATH`,
  proxy, host or token settings, always for `github.com`. Without the tool, the
  profile goes to your clipboard and the registry's form opens in your browser.
  Either way it is published under your GitHub account and under CC0, and
  stays published when the plugin is removed: to withdraw it, comment on its
  page in the registry.

What comes back is treated as data from a stranger: a size limit on every read,
no redirects followed, no proxy taken from the environment, every row of a list
rebuilt field by field before it is shown, and a loaded profile held to exactly
the rules of a file someone handed you, below.

An exported calibration is a file in your Downloads folder, with its graph as
an SVG beside it, and goes nowhere unless you send it; loading one reads a file
from that folder and nothing else.

The microphone is opened only while a measurement is running. The recordings
stay on disk under `~/.local/share/omarchy-speaker-calibrator/` and are never
uploaded.

## Removing it

```bash
omarchy plugin remove thefreshoffice.speaker-calibrator
```

Press **Switch off completely** in the panel first, under Tune the fit. That restores the default output, stops
the services, ends an exported tuning that is on trial and removes its files,
and takes the filter out of the audio path. If the plugin is
removed while a calibration is still active, the PipeWire filter keeps running
from the files below, and starts again at every login because its service
stays enabled, until they are deleted. The panel is no longer there to switch
it off.

Removing the plugin deletes its own directory and nothing else. These are
created outside it and stay behind:

| Path | What it is |
| --- | --- |
| `~/.config/systemd/user/omarchy-speaker-tuning.service` | runs the filter graph |
| `~/.config/systemd/user/omarchy-speaker-loudness.service` | follows the volume for Loudness and Fuller bass |
| `~/.config/systemd/user/graphical-session.target.wants/omarchy-speaker-tuning.service` and `…/omarchy-speaker-loudness.service` | the links that start the two services at login; `systemctl --user disable` removes them |
| `~/.config/pipewire/omarchy-speaker-tuning.conf` | the filter sink |
| `~/.config/pipewire/omarchy-speaker-tuning.conf.d/90-tuning.conf` | the measured filters |
| `~/.config/systemd/user/omarchy-speaker-trial.service` | only while an exported tuning is on trial; Switch off completely removes it |
| `~/.config/pipewire/omarchy-speaker-trial.conf` | the trial's sink, same lifetime |
| `~/.config/pipewire/omarchy-speaker-trial.conf.d/90-trial.conf` | the trial's filters, same lifetime |
| `~/.local/share/omarchy-speaker-calibrator/` | profiles, checks, and the recorded sweeps; `library/` with every calibration in the list; also `registry.json` (your answer about looking online, links to what you shared and which calibration each came from) and `registry-cache.json` (the last list for your model) |
| `~/.local/share/omarchy-speaker-calibrator/microphone-processing-restore.json` | exists only during a measurement: which microphone switches to put back |
| `~/.local/share/omarchy-speaker-calibrator/speaker-volume-restore.json` | exists only during a measurement: the speaker volume to put back |
| `~/.local/share/omarchy-speaker-calibrator/microphone-volume-restore.json` | exists only during a measurement that changed the microphone's input level: what to put back |
| `~/.local/share/omarchy-speaker-calibrator/volume-restore-owed.json` | exists only after speakers or a microphone were pulled out during a measurement, for a week at most: the volume to give them back when they return |
| `~/.local/share/omarchy-speaker-calibrator/stepped-aside.json` | exists only while headphones play in the speakers' place: which output the sound was handed to, to take it back from |
| `~/.local/share/omarchy-speaker-calibrator/positions.json` | exists only between the positions of a three-position measurement: what was measured so far |
| `~/Downloads/*.speaker-calibration.json` | calibrations you exported, or that someone gave you |
| `~/Downloads/*.svg` | the graph written beside each exported calibration, under the same name |
| `~/Downloads/omarchy-tuning-*/` | vendor tunings you exported |

The files in Downloads are yours: the plugin wrote them because you pressed
Export and never deletes them. On Apple Silicon, the copy of
`99-asahi.conf` under `~/.config/wireplumber/wireplumber.conf.d/` is one you
made by hand following the setup above; delete it to hide the raw microphone
array again.

The recorded sweeps in that folder are audio captured in your room by your
microphone. They are never uploaded, also not when you share a calibration,
but they survive removal until deleted.

To remove all of it after disabling:

```bash
systemctl --user disable --now omarchy-speaker-tuning.service omarchy-speaker-loudness.service
systemctl --user stop omarchy-speaker-trial.service
rm -f ~/.config/systemd/user/omarchy-speaker-tuning.service \
      ~/.config/systemd/user/omarchy-speaker-loudness.service \
      ~/.config/systemd/user/omarchy-speaker-trial.service \
      ~/.config/pipewire/omarchy-speaker-tuning.conf \
      ~/.config/pipewire/omarchy-speaker-tuning.conf.d/90-tuning.conf \
      ~/.config/pipewire/omarchy-speaker-trial.conf \
      ~/.config/pipewire/omarchy-speaker-trial.conf.d/90-trial.conf
rmdir ~/.config/pipewire/omarchy-speaker-tuning.conf.d \
      ~/.config/pipewire/omarchy-speaker-trial.conf.d 2>/dev/null
systemctl --user daemon-reload
rm -rf ~/.local/share/omarchy-speaker-calibrator
```


## Runtime dependencies

| Package | Ships with Omarchy | Needed for |
| --- | --- | --- |
| `pipewire` | yes | everything |
| `lsp-plugins-lv2` | not always | the filter chain, the limiter, loudness compensation |
| `rtkit` | varies by installation | recommended for realtime audio scheduling |
| `python-numpy` | no | measuring |
| `python-scipy` | no | measuring |

The panel checks the Python packages and limiter and offers RTKit if missing.
After installing RTKit, sign out and back in so audio services can use it.
The plugin uses Arch's system Python so its DSP environment is deterministic
even when another Python is first on `PATH`.

## Research basis

The target curve follows the in-room response listeners prefer in controlled
tests (Olive, Welti and McMullin), which slopes gently down rather than being
flat. Fixing peaks while leaving dips largely alone follows Toole and
Välimäki: a resonance is a property of the speaker, while a deep null is
usually interference that moves with your head. Smoothing follows the ear's
critical bandwidth rather than a fixed fraction of an octave. Loudness
compensation uses the ISO 226:2023 equal-loudness contours, and Deep bass
relies on the missing fundamental, first described by Seebeck in 1841.

## Licence

MIT.
