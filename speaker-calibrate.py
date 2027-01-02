#!/usr/bin/python3
"""Guided, measurement-gated PipeWire speaker calibration for Omarchy."""

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Python caches the bytecode of the sibling modules in a __pycache__ directory
# next to them, which is inside the plugin directory. Omarchy's shell watches
# that directory and reloads the plugin on any change, killing the helper it had
# just started (issue #2). So never write bytecode: the sibling modules compile
# in a few milliseconds, and the system's own caches are still read. This must
# run before the first sibling import.
sys.dont_write_bytecode = True

# Reading and writing anything another process could have replaced first.
import calibration_share as share  # noqa: E402
from calibration_io import (  # noqa: E402
    MAX_DESCRIPTION_BYTES,
    UnsafeFile,
    read_text_bounded,
    secure_directory,
    write_atomic,
)


def parse_json(text):
    """``json.loads``, with nesting too deep to read reported like any other damage.

    Python gives up on such a document with a RecursionError, which no reader
    of a state file expects: it would end every command, the status included.
    """
    try:
        return json.loads(text)
    except RecursionError as error:
        raise ValueError("JSON nested too deeply to read") from error

# The measurement and fitting code pulls in NumPy and SciPy, a fifth of a
# second every time the process starts.  Reading the status, listing devices
# and flipping any switch need none of it, and those are the calls the panel
# makes constantly, so the import waits until something actually measures.
DSP_NAMES = (
    "LEVEL_SEARCH_ABORT_STATUSES", "LevelSearchPolicy", "SweepSpec", "analyse_capture",
    "analyse_level_probe", "build_measurement_signal",
    "combine_microphone_measurements", "combine_position_measurements", "level_after_clipping", "level_linearity",
    "level_search_advice", "linearity_probe_level", "parse_mic_calibration",
    "read_pcm16_wave_channels",
    "search_measurement_level", "write_pcm16_wave",
)
OPTIMIZER_NAMES = (
    "compare_checks", "apply_refinement", "forecast_refinement", "optimize_peq", "refinement_residual", "verification_report",
)


# Measuring needs numpy and scipy.  Omarchy does not ship either, so on a
# fresh machine they are simply absent, and everything except measuring works
# without them: the panel, the switches, the status.  They are named here so
# the panel can offer to install them instead of letting a press of Calibrate
# end in a stack trace.
MEASUREMENT_PACKAGES = ("python-numpy", "python-scipy")
# The filter chain needs the LV2 limiter even when playing a saved calibration.
LIMITER_PACKAGE = "lsp-plugins-lv2"
LIMITER_PROBE = Path("/usr/lib/lv2/lsp-plugins.lv2/limiter_stereo.ttl")


RTKIT_PROBE = Path("/usr/lib/rtkit-daemon")


def measurement_support():
    """Whether this machine can measure yet, and what it needs if not."""
    missing = []
    for module, package in zip(("numpy", "scipy"), MEASUREMENT_PACKAGES):
        try:
            __import__(module)
        except Exception:
            missing.append(package)
    if not LIMITER_PROBE.exists():
        missing.append(LIMITER_PACKAGE)
    # Optional on hosts with another provider of realtime scheduling.
    recommended = [] if RTKIT_PROBE.exists() else ["rtkit"]
    return {
        "recommended": recommended,
        "available": not missing,
        "missing": missing,
        "packages": list(MEASUREMENT_PACKAGES) + [LIMITER_PACKAGE],
        "command": "omarchy pkg add " + " ".join(missing + recommended),
    }


def install_measurement_support():
    """Install what measuring needs, in a terminal the user can watch."""
    support = measurement_support()
    if support["available"] and not support.get("recommended"):
        return {**support, "started": False,
                "message": "Measurement support is already installed."}
    started = run(
        ["omarchy", "launch", "floating", "terminal", "with", "presentation",
         support["command"]],
        # The launcher may stay for as long as the person takes in the terminal.
        check=False, timeout=None,
    ).returncode == 0
    if not started:
        raise SystemExit(
            "Could not open a terminal for the installation. Run this yourself:\n"
            f"  {support['command']}"
        )
    return {
        **support, "started": True,
        "message": "Finish setup in the terminal. The panel will check for the packages automatically.",
    }


def load_dsp(playing=True):
    """Bind the measurement and fitting names; called only when they are used.

    ``playing`` is false where only arithmetic is done: rendering a tuning
    from numbers needs numpy and scipy and no limiter on the machine, and the
    registry renders on a runner that has never heard of one.
    """
    if "np" in globals():
        return
    support = measurement_support()
    if not playing:
        support = dict(support, missing=[item for item in support["missing"] if item != LIMITER_PACKAGE])
        support["available"] = not support["missing"]
    if not support["available"]:
        raise SystemExit(
            "Measuring needs " + " and ".join(support["missing"])
            + ", which this machine does not have yet. The panel can install "
            "them for you, or run:\n  " + support["command"]
        )
    import numpy
    import calibration_dsp
    import calibration_optimizer
    globals()["np"] = numpy
    for name in DSP_NAMES:
        globals()[name] = getattr(calibration_dsp, name)
    for name in OPTIMIZER_NAMES:
        globals()[name] = getattr(calibration_optimizer, name)


# Kept as plain numbers so nothing has to be imported to read them; the tests
# check they still match what the sweep actually defaults to.
RATE = 48_000
EXTERNAL_SPEAKER_LEVEL_DBFS = -27.0
RECORD_LEAD_SECONDS = 1.0
INTERNAL_SPEAKER_LEVEL_DBFS = -12.0
# Before the long sweeps, a short two-sided sweep is played at a quiet level,
# the microphone peak is measured, and the level is moved toward the target so
# the real measurement neither clips nor sinks into the room noise.  Bounds and
# the first probe are relative to the sink's default sweep level.
LEVEL_PROBE_SPEC = dict(
    seconds=0.4, repeats=1, pre_silence=0.1, block_gap=0.05, response_tail=0.15
)
# The lead must exceed the probe's background window (0.3 s) by more than
# pw-record's start-up time, so the opening of every recording is room sound.
LEVEL_PROBE_LEAD_SECONDS = 0.8
LEVEL_PROBE_TAIL_SECONDS = 0.25
LEVEL_SEARCH_ATTEMPTS = 4
LEVEL_SEARCH_START_OFFSET_DB = -12.0
LEVEL_SEARCH_BOUNDS_DB = (-24.0, 6.0)

CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
DATA = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "omarchy-speaker-calibrator"
HOST = CONFIG / "pipewire/omarchy-speaker-tuning.conf"
FRAGMENT = CONFIG / "pipewire/omarchy-speaker-tuning.conf.d/90-tuning.conf"
UNIT = CONFIG / "systemd/user/omarchy-speaker-tuning.service"
PROFILE = DATA / "active-profile.json"
PROPOSAL = DATA / "proposed-profile.json"
# Every calibration that has played, so that any of them is one click away.
# PROFILE is always the one playing, and the live copy of its entry here.
LIBRARY = DATA / "library"
LIBRARY_INDEX = LIBRARY / "index.json"
LIBRARY_ID = re.compile(r"[0-9a-f]{12}")
# The calibrations of one's own kept by recency; pinned ones come on top of
# these, and ones loaded from the registry are counted apart.
LIBRARY_KEEP = 10
# Calibrations loaded from the registry are kept by recency as well, and
# pinning stops at a number, so the list, which rides in every status reply,
# stays small whatever is done with it.
LIBRARY_SHARED_KEEP = 20
LIBRARY_PINNED_MAX = 20
# The status reports no more rows than this, the playing and pinned ones
# first.  The limits above keep a list below it; an older one that grew past
# it, before they existed, is cut back by the next prune, not by reading it.
LIBRARY_ROWS_LIMIT = 64
# Reading the index, or rebuilding it from its directory, looks at no more
# rows or names than this: a bound for a pathological directory, far above
# any list the limits above allow.
LIBRARY_SCAN_LIMIT = 4096
LIBRARY_SOURCES = ("measured", "imported", "shared")
# What a profile carries about its place in the list, never shared.
LIBRARY_KEYS = ("library_id", "library_played_at")
# Before the library there were two slots, the profile the last install
# replaced and a decision held open after a measurement.  Read once, to fill
# the library, and then removed.
PREVIOUS_PROFILE = DATA / "previous-profile.json"
HELD_PROFILE = DATA / "held-profile.json"
HELD_PREVIOUS = DATA / "held-previous.json"
# Whether the calibration is switched off.  It used to say which of the two
# slots played as well.
COMPARE_STATE = DATA / "compare-state.json"
# Held while anything changes what is stored or what plays.  The panel runs
# one command at a time; a second bar or a terminal could run another.
STATE_LOCK = DATA / "lock"
# The verification plays through the corrected output, so its capture must
# never land on the calibration capture: refitting an already-corrected
# recording would correct the sound twice.
VERIFICATION = DATA / "verification.json"
# The last answer to "what is playing", so the panel can draw itself before
# the real query has finished.  Never read back by this program: it is written
# here and read by the panel, which then refreshes over the top of it.
STATUS_CACHE = DATA / "status-cache.json"
# One measurement kept per kind of microphone, so the two can be compared.
MICROPHONE_ARCHIVE = DATA / "microphone-archive"
# Where two microphones are compared: shape only, so a difference in
# sensitivity between them does not read as a difference in the speakers.
MICROPHONE_ALIGN_BAND_HZ = (250.0, 1000.0)
# A device names itself.  A USB microphone's product string is whatever its
# firmware says, so it is text from outside kept in a file and then drawn in
# the shell: long enough to wreck a row, and there is no reason to store more
# than fits one.
DEVICE_LABEL_LIMIT = 120
# The analysis grid is under two hundred points.  This is only a ceiling, so a
# file that has been rewritten cannot ask the panel to draw a million.
MICROPHONE_CURVE_LIMIT = 4096


# The panel puts a verdict into a section heading, and a heading is drawn by
# a shell component the plugin cannot pin to plain text.  The value comes from
# a file at a predictable name, so it is checked against the words this code
# actually produces rather than passed through.
VERDICTS = ("pass", "warning", "fail", "inconclusive")


def safe_verdict(value):
    """One of the words this produces, or None."""
    return value if value in VERDICTS else None


# PipeWire reports a description of "(null)" for a node that has none, and it
# should never be shown to anybody as if it were a name.
PLACEHOLDER_LABELS = {"(null)", "null", "none", "unknown"}


def short_label(value, limit=DEVICE_LABEL_LIMIT):
    """A device's own name, made safe to put in front of the shell.

    Length is not the only problem.  These names reach a button's label and
    the panel's heading, and both are drawn by shell components the plugin
    cannot pin to plain text, so Qt decides for itself whether the string is
    markup.  A name containing a tag would be rendered as one, and rich text
    fetches whatever an image tag points at.  The three characters that begin
    markup come out, along with anything non-printing.
    """
    if not isinstance(value, str):
        return None
    stripped = "".join(
        " " if character in "<>&" else character
        for character in value
        if character.isprintable() or character in " \t"
    )
    trimmed = " ".join(stripped.split())
    if not trimmed or trimmed.strip().lower() in PLACEHOLDER_LABELS:
        return None
    return trimmed[:limit]
VERIFICATION_SWEEPS = DATA / "verification-sweeps.wav"
VERIFICATION_RECORDING = DATA / "verification.wav"
SERVICE = "omarchy-speaker-tuning.service"
VIRTUAL_SINK = "omarchy_speaker_tuning"
# What the sink is called in Omarchy's sound menu, output switcher and OSD. ASCII
# only: pactl's JSON output turns any string with a non-ASCII character into
# "(null)", and every Omarchy audio script reads that output (issue #1). One name
# for nick, description and media.name, so the shell (which prefers the nick) and
# the switcher (which shows the description) never disagree.
SINK_LABEL = "Calibrated Speakers"

# module-rt asks RTKit directly, as the stock pipewire.conf does. Through the
# portal, a portal started before RTKit reports its limits as zero: the realtime
# budget is clamped to 0 µs, the data thread still becomes SCHED_RR, and the
# kernel kills the filter-chain the moment audio flows (issue #25).
HOST_TEXT = """context.properties = { log.level = 0 }
context.spa-libs = {
  audio.convert.* = audioconvert/libspa-audioconvert
  support.* = support/libspa-support
}
context.modules = [
  { name = libpipewire-module-rt args = { rtportal.enabled = false } flags = [ ifexists nofail ] }
  { name = libpipewire-module-protocol-native }
  { name = libpipewire-module-client-node }
  { name = libpipewire-module-adapter }
]
"""

# The sandbox PipeWire's own pipewire.service runs under, so a filter-chain
# host is held to exactly what the daemon it copies is.
UNIT_SANDBOX = """LockPersonality=yes
MemoryDenyWriteExecute=yes
NoNewPrivileges=yes
SystemCallArchitectures=native
SystemCallFilter=@system-service mincore"""

UNIT_TEXT = f"""[Unit]
Description=Omarchy speaker tuning filter-chain
After=pipewire.service wireplumber.service
Requires=pipewire.service
Wants=wireplumber.service
PartOf=pipewire.service

[Service]
Type=simple
ExecStart=/usr/bin/pipewire -c omarchy-speaker-tuning.conf
Restart=on-failure
RestartSec=2
{UNIT_SANDBOX}
# The data thread is made realtime through RTKit (see HOST_TEXT).
RestrictRealtime=no

[Install]
WantedBy=graphical-session.target
"""


def plugin_version():
    try:
        manifest = parse_json(
            # Root owns this when the plugin is installed system-wide, and it
            # sits next to this file either way.
            read_text_bounded(Path(__file__).resolve().parent / "manifest.json",
                              missing_ok=False, allow_root=True))
        return str(manifest.get("version", "unknown"))
    except (OSError, ValueError):
        return "unknown"


# How long a command to the sound server, systemd or the mixer may take.  Each
# answers within a few hundredths of a second.  One that hangs would keep the
# plugin's lock with it, and every change in the panel would then fail until
# the shell was restarted.
COMMAND_SECONDS = 20.0
TIMED_OUT = 124


def run(args, *, check=True, capture=False, timeout=COMMAND_SECONDS):
    """Run a command, and take one that does not end in time for one that failed.

    A hang is reported the way a failure is, which every caller already deals
    with: a non-zero exit code, or CalledProcessError where the check was
    asked for.  ``timeout=None`` waits without end, for what waits for a person.
    """
    try:
        return subprocess.run(args, check=check, text=True,
                              capture_output=capture, timeout=timeout)
    except subprocess.TimeoutExpired as late:
        if check:
            raise subprocess.CalledProcessError(TIMED_OUT, args, late.stdout, late.stderr) from late
        return subprocess.CompletedProcess(args, TIMED_OUT, "", "")


def pactl_json(kind):
    proc = run(["pactl", "-f", "json", "list", kind], capture=True)
    return parse_json(proc.stdout)


def harmonic_bass_status():
    """Deep bass is part of the graph: nothing to detect, nothing to install."""
    return {"available": True, "installed": True, "usable": True, "builtin": True,
            "package": None, "path": None, "missing_ports": []}


LOUDNESS_UNIT_TEXT = f"""[Unit]
Description=Omarchy speaker loudness compensation
After=omarchy-speaker-tuning.service
PartOf=omarchy-speaker-tuning.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 -B -I {{tracker}}
Restart=on-failure
RestartSec=2
{UNIT_SANDBOX}
# Only writes controls; nothing here needs to be realtime.
RestrictRealtime=yes

[Install]
WantedBy=graphical-session.target
"""


def unit_quoted(path):
    """A path as one ExecStart argument, whatever the directory is called.

    Unquoted, a space splits it in two, and systemd reads a percent sign as
    the start of a specifier, a dollar sign as a variable and a backslash as
    an escape.  A line break would end the directive, so a path holding one is
    refused rather than written.
    """
    text = str(path)
    if any(character in text for character in "\n\r\0"):
        raise SystemExit("The plugin's folder name holds a line break; move it to a plain folder name.")
    text = text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{text}"'


def loudness_unit_path():
    return CONFIG / "systemd/user" / LOUDNESS_SERVICE


def loudness_tracker_path():
    return Path(__file__).resolve().parent / LOUDNESS_TRACKER


def loudness_running():
    return run(
        ["systemctl", "--user", "is-active", LOUDNESS_SERVICE], check=False, capture=True
    ).stdout.strip() == "active"


def ensure_loudness_unit():
    """Register the tracker with systemd, doing nothing if it already is.

    Writing the unit, reloading, and enabling it together cost more than
    everything else a toggle does, so all three are skipped once they have
    been done: the unit only changes when the plugin moves, and the
    registration outlives any number of switches.
    """
    unit = loudness_unit_path()
    fresh = write_unit(unit, LOUDNESS_UNIT_TEXT.format(tracker=unit_quoted(loudness_tracker_path())))
    enabled = run(
        ["systemctl", "--user", "is-enabled", LOUDNESS_SERVICE], check=False, capture=True
    ).stdout.strip()
    if fresh or enabled != "enabled":
        run(["systemctl", "--user", "enable", LOUDNESS_SERVICE], check=False)
    return fresh


def start_loudness_tracker():
    """Ask for the tracker without waiting for it to come up.

    The compensation has already been switched on in the running filter by the
    time this is called, so nothing audible is waiting on systemd.
    """
    ensure_loudness_unit()
    run(["systemctl", "--user", "start", "--no-block", LOUDNESS_SERVICE], check=False)


def idle_loudness_tracker():
    """Stop following the loudness, but keep the service that does it running.

    It reads from the profile that there is no contour to follow any more, and
    it still keeps the calibrated output itself out of the way, whatever the
    profile asks for: at 100% and unmuted (settle_filter_volume), and not the
    default output while headphones play (step_aside).
    """
    start_loudness_tracker()


def forget_loudness_tracker():
    """Stop the tracker and unregister it, for when the plugin is switched off."""
    run(["systemctl", "--user", "disable", "--now", LOUDNESS_SERVICE], check=False)
    # Nobody is left to take the sound back from the headphones, and a note
    # found later would take it from wherever the user has put it by then.
    forget_stepped_aside()


# Every Python file of the plugin: what the tracker runs.
PLUGIN_CODE = ("loudness-tracker.py", "speaker-calibrate.py", "calibration_dsp.py", "calibration_io.py",
               "calibration_levels.py", "calibration_optimizer.py", "calibration_share.py")


def tracker_state():
    """Whether the tracker runs, and when it started: seconds since 1970, or None."""
    shown = run(["systemctl", "--user", "show", LOUDNESS_SERVICE, "--timestamp=unix",
                 "-p", "ActiveState", "-p", "ExecMainStartTimestamp"], check=False, capture=True).stdout
    fields = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
    started = fields.get("ExecMainStartTimestamp", "")
    return (fields.get("ActiveState") == "active",
            int(started[1:]) if re.fullmatch(r"@[0-9]{1,12}", started) else None)


def plugin_code_changed_at():
    """When the newest of the plugin's Python files was written, or None."""
    folder = Path(__file__).resolve().parent
    times = []
    for name in PLUGIN_CODE:
        with contextlib.suppress(OSError):
            times.append(os.stat(folder / name).st_mtime)
    return max(times, default=None)


def keep_tracker_current():
    """Have the tracker run, on this version of the plugin, while a calibration plays.

    An update replaces the plugin's files and restarts nothing.  A tracker that
    was running goes on with the code it started with, and one that an older
    version had stopped stays stopped, both until the next login; what the
    tracker does for the calibrated output would wait that long as well.  So
    the status looks, and starts it again where it is behind.  That is
    silent: the filter itself is not touched.  Returns whether it did.

    Nobody has to ask for that status.  After an update the shell builds every
    plugin again from its new files, and the panel asks as it loads.
    """
    try:
        if not PROFILE.exists() or graph_kind() != "calibrator" or not service_active():
            return False
        running, started = tracker_state()
        if running:
            changed = plugin_code_changed_at()
            # Whole seconds, as systemd gives them: within the same second it
            # is taken for current, and never started twice for one update.
            # A file dated ahead of the clock would look newer than every
            # start, and have it restarted at each status until that day.
            if started is None or changed is None or not started < math.floor(changed) <= time.time():
                return False
        # The unit as this version writes it, read by systemd before the start:
        # an older version's may start the tracker in another way.
        ensure_loudness_unit()
        # Waited for, so that the status that follows finds it running.
        run(["systemctl", "--user", "restart" if running else "start", LOUDNESS_SERVICE], check=False)
        if running:
            keep_plain_sound()
        return True
    except (subprocess.CalledProcessError, OSError, ValueError):
        return False


def keep_plain_sound():
    """Write the plain sound's controls again while the calibration is switched off; True when written.

    A tracker of 1.3.0 or before writes the calibration's own gain as it
    stops, also over the plain sound, which then plays louder by what the
    correction takes away.  This version's tracker leaves the plain sound
    alone, so nothing would put that right: after an older one was stopped,
    the level the plain sound was matched to is written again.
    """
    try:
        with state_lock(COMMAND_LOCK_WAIT_SECONDS):
            profile = playing_profile()
            if profile is None or not compare_state()["bypass"]:
                return False
            return apply_controls_live(transparent_controls(level_match_db=bypass_level_match(profile)))
    except (SystemExit, subprocess.CalledProcessError, OSError, ValueError):
        # SystemExit: a measurement holds the state, and puts back what it found.
        return False


def dynamic_bass_controls(fit, volume_db):
    """Only attenuate the optional shelf. Older fits keep their static sound.

    So does a fit whose figures for it are not numbers within the range a
    shared one is held to.  The tracker reads them on every volume change: a
    zero to divide by would stop it there, and systemd would start it again
    without end.
    """
    shelf, protection = fit.get("bass_shelf"), fit.get("bass_protection")
    if not isinstance(shelf, dict) or not isinstance(protection, dict):
        return {}
    try:
        lift = float(shelf.get("gain_db", 0))
        start = float(protection.get("taper_start_db", -3.0))
        floor = float(protection.get("taper_floor", 0.0))
    except (TypeError, ValueError, OverflowError):
        # OverflowError: a whole number of hundreds of digits.
        return {}
    # A figure that is not a number fails every one of these comparisons.
    if not (0.0 < lift < math.inf and -9.0 <= start <= -1.0 and 0.0 <= floor <= 1.0):
        return {}
    fraction = floor + (1.0 - floor) * min(1.0, max(0.0, float(volume_db) / start))
    gain = round(lift * fraction, 3)
    return {"bs_l:Gain": gain, "bs_r:Gain": gain}


def needs_volume_tracker(profile):
    return (profile.get("loudness_compensation") == "on"
            or bool(dynamic_bass_controls(profile.get("fit") or {}, 0)))


def loudness_toggle():
    """Switch volume-following loudness compensation on or off."""
    profile = load_profile(PROFILE)
    if profile is None:
        raise SystemExit("Calibrate the speakers first; there is nothing to compensate.")
    wanted = "off" if profile.get("loudness_compensation") == "on" else "on"
    profile["loudness_compensation"] = wanted

    # The sound changes here, before anything slow is asked of systemd or the
    # disk.  Only
    # the compensator and the gain that pays its attenuation back move, so
    # this is a handful of milliseconds.
    fit = profile.get("fit") or {}
    controls = loudness_controls(
        sink_volume_db(listening_sink(profile)), wanted == "on",
        fit.get("input_gain_linear", 1.0))
    if apply_controls_live(controls):
        method = "live"
        # Keep the graph on disk in step, so a restart keeps the setting.
        write_atomic(FRAGMENT, filter_config(
            profile["speaker"]["name"], profile.get("fit") or {},
            deep_bass=profile.get("deep_bass") == "on",
            loudness_compensation=wanted == "on",
            sink_volume_db=sink_volume_db(listening_sink(profile)),
        ))
    else:
        method = activate_profile(profile)
    write_atomic(PROFILE, json.dumps(profile, indent=2) + "\n")

    if needs_volume_tracker(profile):
        start_loudness_tracker()
    else:
        idle_loudness_tracker()
    return {
        "loudness_compensation": wanted,
        "tracker": "starting",
        "method": method,
        "message": ("Loudness compensation on, following the volume"
                    if wanted == "on" else "Loudness compensation off"),
    }


SILENT_VOLUME_DB = -120.0


def parse_sink_volume_db(text):
    """The loudest channel's volume in dB from what pactl prints.

    The reading looks like "front-left: 36044 /  55% / -15.58 dB", with the
    number and its unit as separate words, and one group per channel.  The
    loudest is the one to follow: it is what sets how loud the speakers are.
    """
    # pactl follows LC_NUMERIC, including decimal commas such as -9,08 dB.
    words = text.split()
    levels = []
    for value, unit in zip(words, words[1:]):
        if unit.rstrip(",") != "dB":
            continue
        try:
            levels.append(float(value.replace(",", ".")))
        except ValueError:
            continue
    # At zero pactl prints -inf, which no difference can be taken from.
    return max(max(levels), SILENT_VOLUME_DB) if levels else 0.0


def sink_volume_db(name):
    """The output's current volume in dB, or 0 when it cannot be read."""
    result = run(["pactl", "get-sink-volume", name], check=False, capture=True)
    if result.returncode != 0:
        return 0.0
    return parse_sink_volume_db(result.stdout)


# A sink name is written into PipeWire configuration, into the vendor
# tuning Omarchy sources as shell, and onto pactl's command line.  PipeWire's
# own names are letters, digits and a little punctuation; a quote, a brace or a
# leading dash is never a device and is refused wherever a name is used, however
# it got there.
SINK_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,199}")


def checked_sink_name(name):
    if not isinstance(name, str) or not SINK_NAME_PATTERN.fullmatch(name):
        raise SystemExit("That device name is not one PipeWire would give a device; refusing to use it.")
    return name


def is_physical_sink(name):
    """True for a real output device, never the calibrated sink in front of one."""
    name = str(name)
    if name in (VIRTUAL_SINK, "alsa_output.platform-sound.RawSpeakers"):
        return False
    # Asahi's DSP sink preserves the hardware-specific speaker protection.
    return name.startswith("alsa_output.") or is_asahi_speaker(name)


def is_asahi_speaker(name):
    return re.fullmatch(r"audio_effect\.j[0-9]+-convolver", str(name)) is not None


# Asahi hides the raw microphone array behind its voice DSP; once exposed it is
# the laptop's own array, whatever bus it sits on.
ASAHI_RAW_MICROPHONES = "alsa_input.platform-sound.RawMics"


def is_internal_speaker(name):
    """True for the machine's own speakers: never a monitor or S/PDIF output."""
    name = str(name)
    if name.startswith("alsa_output.pci-"):
        return not any(kind in name.lower() for kind in EXTERNAL_PCI_OUTPUTS)
    return is_asahi_speaker(name)


def is_internal_microphone(name):
    name = str(name)
    return name.startswith("alsa_input.pci-") or name == ASAHI_RAW_MICROPHONES


def listening_sink(profile=None):
    """The sink whose volume says how loud the speakers actually are.

    Not this filter's own.  The volume keys deliberately resolve through a DSP
    sink to the device behind it, so that the keys move real loudness and the
    processing keeps seeing full-scale input; this filter's volume therefore
    stays at full, and reading it reports that however quiet the room is.
    Following it would leave the contour flat at every setting, which is what
    it did.  The keys only reach it while the speakers are gone and nothing
    plays in their place, and settle_filter_volume puts that right.
    """
    if profile is None:
        profile = load_profile(PROFILE)
    name = ((profile or {}).get("speaker") or {}).get("name")
    return name or VIRTUAL_SINK


def physical_sinks(sinks=None):
    """Only real outputs are offered, so a calibration cannot measure itself."""
    if sinks is None:
        sinks = pactl_json("sinks")
    return [item for item in sinks if is_physical_sink(item.get("name", ""))]


def is_measurement_microphone(name):
    """True for a capture device that can describe a speaker.

    The speaker side already refuses anything that is not a real output; this
    is the same rule for the other end.  A Bluetooth headset offers a source,
    but its microphone runs over HFP or HSP: mono, eight to sixteen kilohertz,
    with automatic gain and noise suppression applied inside the headset. It
    cannot measure a loudspeaker, and a measurement taken through one would be
    fitted to the headset's processing rather than to the speakers.
    """
    return str(name).startswith("alsa_input.")


def microphones():
    return [item for item in pactl_json("sources")
            if not item.get("name", "").endswith(".monitor")
            and is_measurement_microphone(item.get("name", ""))]


def unusable_microphones():
    """Capture devices deliberately left out, so the panel can say why."""
    return [label(item) for item in pactl_json("sources")
            if not item.get("name", "").endswith(".monitor")
            and not is_measurement_microphone(item.get("name", ""))]


def is_asahi_voice_microphone(name):
    """Asahi's processed microphone: the array behind an adaptive beamformer."""
    return re.fullmatch(r"effect_output\.j[0-9]+-mic", str(name)) is not None


def asahi_array_hidden(sources=None):
    """True on an Apple Silicon machine whose own microphone array cannot be seen.

    asahi-audio puts the array behind a beamformer that adapts to the sound it
    hears and suppresses what does not come from the user, which is where the
    speakers are, so it cannot be measured through.  WirePlumber then withdraws
    every client's permission on the raw array, and no choice of recording
    target gets it back: only the documented one-line override does.  Without
    this the panel tells the user to select a built-in array that is not there.
    """
    names = [str(item.get("name", "")) for item in (pactl_json("sources") if sources is None else sources)]
    return (any(is_asahi_voice_microphone(name) for name in names)
            and ASAHI_RAW_MICROPHONES not in names)


def channel_count(item):
    spec = item.get("sample_specification") or item.get("sample_spec") or ""
    found = re.search(r"(\d+)ch", str(spec))
    return int(found.group(1)) if found else 1


# Digital outputs on the machine's own sound card carry sound out of it, to a
# monitor or an amplifier, so they are not the laptop's speakers however the
# card is attached.  Treating them as built in started their sweep 15 dB
# louder than any other external output and let the panel choose a monitor as
# "the laptop's speakers".
EXTERNAL_PCI_OUTPUTS = ("hdmi", "iec958", "spdif")


def is_built_in(name):
    """True for the machine's own speakers and microphones."""
    return is_internal_speaker(name) or is_internal_microphone(name)


def source_plugged_in(item):
    """False only when PipeWire says the source's jack has nothing plugged in.

    A laptop lists its headset jack as a microphone whether or not anything is
    in it, and on some machines as a built-in one.  PipeWire reports each
    port's jack state, so the dead one can be told apart without playing a
    sound.  Codecs without jack detection report "unknown", and unknown counts
    as present: this only ever rules a source out on a positive report.
    """
    ports = [port for port in item.get("ports") or [] if isinstance(port, dict)]
    if not ports:
        return True
    active = item.get("active_port")
    chosen = [port for port in ports if port.get("name") == active] or ports
    return not all(str(port.get("availability", "")).strip().lower() == "not available"
                   for port in chosen)


# The speaker and microphone picked by hand, kept across a restart of the
# shell.  Names only, held to the shape PipeWire gives a device, and only ever
# honoured while a device of that name is in the list.
SELECTION = DATA / "selection.json"
SELECTION_CHANNEL_LIMIT = 64


def valid_selection(found):
    """The part of a stored selection that can be trusted, possibly nothing."""
    if not isinstance(found, dict):
        return {}
    kept = {}
    for key in ("sink", "mic"):
        value = found.get(key)
        if isinstance(value, str) and SINK_NAME_PATTERN.fullmatch(value):
            kept[key] = value
    channel = found.get("channel")
    if isinstance(channel, int) and not isinstance(channel, bool) and 0 <= channel <= SELECTION_CHANNEL_LIMIT:
        kept["channel"] = channel
    return kept


def load_selection():
    try:
        return valid_selection(json.loads(read_text_bounded(SELECTION, 4096, missing_ok=True) or "{}"))
    except (OSError, ValueError, RecursionError):
        return {}


def remember_selection(sink=None, mic=None, channel=None):
    """Keep what was picked by hand; a name PipeWire would not give is refused."""
    selection = load_selection()
    for key, value in (("sink", sink), ("mic", mic)):
        if value is not None:
            selection[key] = checked_sink_name(value)
    if channel is not None:
        try:
            selection["channel"] = int(channel)
        except (TypeError, ValueError):
            raise SystemExit("The channel to remember is not a number.")
    selection = valid_selection(selection)
    secure_directory(DATA)
    write_atomic(SELECTION, json.dumps(selection) + "\n")
    return {"chosen": selection}


# --- a device that cannot make or hear a sound, known without playing one ---------
def silenced_reason(item):
    """Why this sink or source is silent in the sound settings, or None.

    A microphone turned down to zero records nothing, and the level search
    answers nothing by playing louder, up to the loudest probe allowed.  Mute
    and volume are in the device list, so this is known before a sound is made.
    """
    if not isinstance(item, dict):
        return None
    if item.get("mute") is True:
        return "is muted"
    volume = item.get("volume")
    values = [entry.get("value") for entry in volume.values() if isinstance(entry, dict)] \
        if isinstance(volume, dict) else []
    numbers = [value for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)]
    if numbers and all(value <= 0 for value in numbers):
        return "is turned down to zero"
    return None


class DeviceSilenced(ValueError):
    """A speaker or microphone is muted or at zero volume; nothing was played."""


def on_headphone_port(sink):
    """The speakers and headphone jack can share a sink. Only its active port counts."""
    active = sink.get("active_port") if isinstance(sink, dict) else None
    if not isinstance(active, str) or not active:
        return False
    return bool(re.fullmatch(r"analog-output-headphones(?:-[0-9]+)?", active)) or any(
        isinstance(port, dict) and port.get("name") == active
        and str(port.get("type")).lower() in ("headphones", "headset")
        for port in sink.get("ports") or []
    )


def refuse_headphone_port(sink):
    if on_headphone_port(sink):
        raise ValueError("The speaker output is using headphones. Unplug them or select the speaker port and measure again.")


def same_sound_card(sink, speaker):
    """Whether this output belongs to the speakers' own sound card, whose outputs are all named after it."""
    name = sink.get("name")
    card = (sink.get("properties") or {}).get("device.name")
    return (isinstance(name, str) and bool(SINK_NAME_PATTERN.fullmatch(name)) and name.startswith("alsa_output.")
            and isinstance(card, str) and card.startswith("alsa_card.")
            and str(speaker).startswith("alsa_output." + card[len("alsa_card."):] + "."))


def nothing_plugged_in(sink):
    """Whether the port this output plays on reports that nothing is plugged into it."""
    active = next((port for port in sink.get("ports") or []
                   if isinstance(port, dict) and port.get("name") == sink.get("active_port")), {})
    return active.get("availability") == "not available"


def headphones_instead(sinks, speaker):
    """The output where headphones play in the speakers' place, or None.

    Laptops do this in two ways.  Most keep one output and switch its port to
    the headphone jack: that output itself is returned.  Others remove the
    speaker output and put a headphone output of the same sound card in its
    place: that one is returned.  Nothing else counts, so a monitor, a
    Bluetooth speaker or a card switched to another profile is never chosen
    here; where the sound goes then is the user's choice, as it always was.
    """
    own = next((item for item in sinks if item.get("name") == speaker), None)
    if own is not None:
        return speaker if on_headphone_port(own) else None
    return min((item["name"] for item in sinks
                if same_sound_card(item, speaker) and on_headphone_port(item) and not nothing_plugged_in(item)),
               default=None)


def speakers_away(sinks, speaker):
    """Whether the calibrated speakers cannot be heard now: gone, or switched to headphones."""
    own = next((item for item in sinks if item.get("name") == speaker), None)
    return own is None or on_headphone_port(own)


def refuse_silenced_devices(sink_names, mic_name):
    """Stop before the first probe when the sound settings already explain a silence."""
    try:
        sinks = {item.get("name"): item for item in pactl_json("sinks")}
        sources = {item.get("name"): item for item in pactl_json("sources")}
    except (subprocess.CalledProcessError, ValueError, OSError):
        return
    for name in dict.fromkeys(name for name in sink_names if name):
        reason = silenced_reason(sinks.get(name))
        if reason:
            raise DeviceSilenced(
                f"The speaker output {short_label(label(sinks[name]))} {reason} in the sound settings, "
                "so nothing was played. Unmute it or raise its volume, then measure again.")
        refuse_headphone_port(sinks.get(name, {}))
    reason = silenced_reason(sources.get(mic_name))
    if reason:
        raise DeviceSilenced(
            f"The microphone {short_label(label(sources[mic_name]))} {reason} in the sound settings, "
            "so it would record nothing and nothing was played. Unmute it or raise its input volume, "
            "then measure again.")


def linked_smart_filters(sinks):
    """Match a smart filter's playback stream to the sink it actually feeds."""
    groups = {}
    for sink in sinks:
        props = sink.get("properties") or {}
        group = props.get("node.link-group")
        if (group and sink.get("name") != VIRTUAL_SINK
                and str(props.get("filter.smart")).lower() in ("true", "1")
                and str(props.get("filter.smart.disabled")).lower() not in ("true", "1")):
            groups[group] = short_label(label(sink)) or short_label(sink.get("name")) or "A smart filter"
    if not groups:
        return {}
    try:
        streams = pactl_json("sink-inputs")
    except (subprocess.CalledProcessError, ValueError, OSError):
        # A failed lookup should never hide the device picker.
        return {}
    linked = {}
    for stream in streams:
        group = (stream.get("properties") or {}).get("node.link-group")
        if group in groups and stream.get("sink") is not None:
            linked.setdefault(str(stream["sink"]), groups[group])
    return linked


def devices_payload():
    default_source = run(
        ["pactl", "get-default-source"], check=False, capture=True
    ).stdout.strip()

    sinks = pactl_json("sinks")
    filters = linked_smart_filters(sinks)

    def public(item, kind):
        name = item["name"]
        return {
            "name": name,
            # A device names itself, and some do it with ragged spacing.
            "description": short_label(label(item)) or label(item),
            "channels": channel_count(item),
            "kind": kind,
            "internal": is_built_in(name),
            # A laptop can expose both an unplugged analog microphone jack and
            # its real built-in digital array.  Let the panel select the source
            # WirePlumber chose instead of whichever pactl happened to list first.
            "default": kind == "microphone" and name == default_source,
            # Not for speakers: headphones that are not plugged in are not a
            # reason to hide the speakers that share their device.
            "available": source_plugged_in(item) if kind == "microphone" else True,
            "silenced": silenced_reason(item),
        }
    return {
        "chosen": load_selection(),
        "sinks": [dict(public(item, "speaker"), smartFilter=filters.get(str(item.get("index"))))
                  for item in physical_sinks(sinks)],
        "microphones": [public(item, "microphone") for item in microphones()],
    }


def label(item):
    return item.get("description") or item.get("properties", {}).get("device.description") or item["name"]


def select(items, title, predicate=None):
    choices = [item for item in items if predicate is None or predicate(item)]
    if not choices:
        raise SystemExit(f"No matching {title.lower()} found.")
    print(f"\n{title}")
    for index, item in enumerate(choices, 1):
        print(f"  {index}. {label(item)}\n     {item['name']}")
    while True:
        answer = input(f"Select 1-{len(choices)}: ").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(choices):
            return choices[int(answer) - 1]


# The graph always has the same nodes, in this order per channel, so that any
# profile can be applied to the running filter by updating its controls instead
# of restarting the PipeWire client, which would drop the sink and stop every
# player attached to it.  Unused sections are transparent: a peaking or shelf
# biquad at 0 dB is unity.
# The optional psychoacoustic bass add-on.  A small speaker cannot move enough
# air to make a low note at all; this plays that note's harmonics instead and
# the ear supplies the fundamental it never heard.  The recipe is bankstown's
# (James Calligeros, MIT), written in PipeWire's built-in nodes, so nothing
# has to be installed.
HARMONIC_AMOUNT = 1.45
HARMONIC_DRIVE = 1.75
HARMONIC_FLOOR_HZ = 20.0
HARMONIC_MAX_HZ = 250.0
HARMONIC_SCALE = math.pi / (0.5 + math.e)   # bankstown scales its tanh by this
NATURAL_BASE = math.e
INVERSE_BASE = 1.0 / math.e
# A new calibration has deep bass on; the switch turns it off.
DEEP_BASS_DEFAULT = "on"

# Volume-dependent loudness compensation.  The ear loses bass and, less so,
# treble as the level drops, which is why quiet music sounds thin.  The LSP
# compensator applies the equal-loudness contour for a given listening level;
# it is already a dependency, so nothing new has to be installed.
LOUDNESS_URI = "http://lsp-plug.in/plugins/lv2/loud_comp_stereo"
LOUDNESS_STANDARD = 4.0        # ISO 226:2023
LOUDNESS_MODE = 1.0            # IIR: minimum phase, so it adds no latency
LOUDNESS_APPROX = 2.0
# Its volume control is where the listening level goes, and it attenuates by
# that much as well as choosing the contour.  The attenuation has to be paid
# back somewhere downstream of the plugin: its own input gain looks like the
# obvious place and is not, because the plugin works out how much to
# compensate from the level it sees, so gain in front of it is read as the
# music being loud again and cancels the contour exactly.  Measured at 60 Hz
# against 1500 Hz, the contour is worth +25 dB of bass at -20 dB with unity
# input and -1 dB with the input gain that matches it.  The make-up therefore
# goes on the limiter's input gain, which is past the compensator.
#
# Full volume is the reference: at 0 dB nothing is compensated and nothing is
# paid back.  That is also what keeps this safe, because the make-up is
# exactly the attenuation the volume control already applied, so the level
# arriving at the limiter is the same as it would be at full volume however
# far down the contour goes.
#
# The floor is where the make-up stops growing, and it has to be a real limit
# rather than a backstop.  Every decibel of contour is a decibel of make-up
# handed to the limiter, and the contour's bass lift rides on top of that: at
# -36 dB the compensator was being given +36 dB of gain, and the limiter
# audibly caught the bass.  Past -30 the warmth barely moves anyway, +4.6 dB
# against +6.1 dB at -42, so the depth was buying artefacts rather than sound.
LOUDNESS_FLOOR_DB = -18.0
# How much deeper than the volume reading to take the listening level.  The
# reading understates how quiet it really is, because a laptop speaker at full
# scale is already well short of the level the contour is calibrated against,
# so the same setting earns more compensation than the number alone suggests.
#
# It is never more than the volume has actually come down.  That keeps full
# volume untouched, where there is no headroom for a boost at all, and keeps
# what the contour lifts inside the headroom the attenuation just freed: the
# lift in the band this speaker can play grows at about a seventh of the
# contour's depth, so it stays comfortably under the room the volume made.
LOUDNESS_EXTRA_DEPTH_DB = 12.0
# How much of the contour's attenuation the make-up pays back.  Not all of it:
# the contour also lifts the bass, and on music that is real energy, so paying
# the midband back in full made songs two to three decibels louder with the
# compensation on and pushed their bass transients into the limiter.  Paying
# back this share keeps the loudness roughly where it was and leaves the
# limiter the headroom the lift needs.
LOUDNESS_MAKEUP_SHARE = 0.85
# A new calibration follows the volume from the start; the switch under
# Advanced turns it off.  An existing profile keeps whatever it had.
LOUDNESS_COMPENSATION_DEFAULT = "on"
LOUDNESS_SERVICE = "omarchy-speaker-loudness.service"
LOUDNESS_TRACKER = "loudness-tracker.py"

PEAKING_SLOTS = 12
DEFAULT_HIGHPASS_HZ = 55.0
# A high-pass section is switched off by moving it below the audible band
# rather than by removing it, so the graph keeps its fixed shape and a profile
# with fewer stages can still be applied to the running filter.
PARKED_HIGHPASS_HZ = 10.0
SECTION_LABELS = {
    "hp": "bq_highpass",
    "ls": "bq_lowshelf",
    "bs": "bq_lowshelf",
    "p": "bq_peaking",
    "hs": "bq_highshelf",
    # A plain gain, used to centre the stereo image when that is measurable.
    "bal": "linear",
}


def graph_sections():
    """Section names per channel, in signal order.

    ``ls`` and ``hs`` are the optimizer's shelves; ``bs`` is the full-bass
    option's shelf, kept separate so both can be present at once.
    """
    return (
        ["hp1", "hp2", "ls", "bs"]
        + [f"p{slot}" for slot in range(1, PEAKING_SLOTS + 1)]
        + ["hs", "bal"]
    )


def fit_sections(fit_payload):
    """(peaking list, low shelf, high shelf, bass shelf) from a fit payload."""
    filters = fit_payload.get("filters")
    if filters is None:
        peaking = list(zip(
            fit_payload.get("centers_hz", []),
            fit_payload.get("q", []),
            fit_payload.get("gains_db", []),
        ))
        low_shelf = high_shelf = None
    else:
        peaking = [
            (item["frequency_hz"], item["q"], item["gain_db"])
            for item in filters if item.get("type", "peaking") == "peaking"
        ]
        low_shelf = next((item for item in filters if item.get("type") == "lowshelf"), None)
        high_shelf = next((item for item in filters if item.get("type") == "highshelf"), None)
    # Profiles from 0.10.0 stored the full-bass shelf as "low_shelf".
    bass = fit_payload.get("bass_shelf")
    if bass is None and low_shelf is None:
        bass = fit_payload.get("low_shelf")
    return peaking, low_shelf, high_shelf, bass


def _shelf_controls(controls, name, shelf, default_hz):
    shelf = shelf or {}
    controls[f"{name}:Freq"] = float(shelf.get("frequency_hz", default_hz))
    controls[f"{name}:Q"] = float(shelf.get("q", 0.707))
    controls[f"{name}:Gain"] = float(shelf.get("gain_db", 0.0))


def highpass_settings(fit_payload):
    """(corner, q, stages) of the protective high-pass, with old defaults."""
    highpass = fit_payload.get("highpass") or {}
    corner = float(highpass.get(
        "frequency_hz", fit_payload.get("highpass_hz", DEFAULT_HIGHPASS_HZ)
    ))
    q = float(highpass.get("q", 0.707))
    stages = int(highpass.get("stages", fit_payload.get("highpass_stages", 2)))
    return corner, q, max(1, min(2, stages))


# The limiter is a safety net, and on its own timing it is an audible one.  LSP
# ships it with 5 ms of lookahead, attack and release; one cycle of 60 Hz lasts
# 17 ms, so whenever it has to work on bass its gain follows the waveform
# itself and everything playing with the bass is modulated by it.  That was
# heard as clipping with a player set to 120 %: the stream arrives 4.8 dB over
# full scale, which is all the headroom the chain has left once the loudness
# contour has lifted the bass, and the output sits on the limiter's ceiling at
# every volume.  No sample clips; the limiter distorts.
#
# Measured as the products around a 1 kHz tone played over a full-scale bass
# tone, in dB below the 1 kHz tone, at the chain's output and, in brackets,
# by a measuring microphone in front of the speakers:
#
#   bass tone   limiter idle    120 %, 5 ms     120 %, 10 ms    120 %, 15 ms
#     60 Hz     -41 (-34)       -28 (-22)       -40 (-34)       -44 (-36)
#     80 Hz     -40 (-31)       -23 (-13)                       -42 (-32)
#    100 Hz     -37 (-28)       -26 (-18)       -26 (-22)       -35 (-29)
#    150 Hz     -37 (-21)       -19 (-14)                       -39 (-29)
#
# Ten milliseconds cures 60 Hz and does nothing for 100 Hz; fifteen brings
# every one back to what the speakers do with the limiter idle, and twenty
# buys nothing more.  Lookahead and attack go together: either alone changes
# nothing, since the attack cannot outrun the lookahead.  A longer release
# changes nothing, oversampling changes nothing, and the plugin's slow level
# regulation cleans it up too but turns everything down by 6 to 7 dB.  The
# price is 10 ms more latency.
LIMITER_LOOKAHEAD_MS = 15.0
LIMITER_ATTACK_MS = 15.0


def limiter_timing_controls():
    """The limiter's timing, as live controls: also how a running graph gets it."""
    return {"limiter:lk": LIMITER_LOOKAHEAD_MS, "limiter:at": LIMITER_ATTACK_MS}


def loudness_level_db(sink_volume_db):
    """The listening level the contour is chosen for, in dB below full volume.

    How loud full volume is in the room is not known here, so it is taken as
    the reference and left alone; how far the volume has come down from it is
    known, and is taken as understating the case by up to
    ``LOUDNESS_EXTRA_DEPTH_DB``.
    """
    volume = float(sink_volume_db)
    extra = min(LOUDNESS_EXTRA_DEPTH_DB, max(0.0, -volume))
    return float(np_free_clip(volume - extra, LOUDNESS_FLOOR_DB, 0.0))


def loudness_makeup_linear(level_db):
    """The gain to add during playback and remove during verification."""
    return 10.0 ** (-level_db * LOUDNESS_MAKEUP_SHARE / 20.0)


def loudness_controls(sink_volume_db, enabled, input_gain_linear=1.0):
    """Compensator settings for the level the speakers are playing at.

    ``volume`` carries the listening level, which selects the contour and
    attenuates by the same amount.  Its own ``input`` gain stays at unity:
    the plugin reads the level in front of it to decide how much to
    compensate, so paying the attenuation back there would tell it the music
    is loud and leave a contour worth nothing.  It is paid back on the
    limiter instead, which the signal reaches after the compensator.
    """
    level = loudness_level_db(sink_volume_db) if enabled else 0.0
    makeup = loudness_makeup_linear(level)
    return {
        "loudcomp:enabled": 1.0 if enabled else 0.0,
        "loudcomp:volume": level,
        "loudcomp:input": 1.0,
        "loudcomp:std": LOUDNESS_STANDARD,
        "loudcomp:mode": LOUDNESS_MODE,
        "loudcomp:approx": LOUDNESS_APPROX,
        "limiter:g_in": round(float(input_gain_linear) * makeup, 6),
    }


# A volume change lands in the graph as steps: the limiter takes a new input
# gain at once and the compensator recomputes its contour, so one write for a
# change of a few decibels is heard as a tick, and a held volume key as a
# crackle. The tracker spreads a change over writes no larger than this.
LOUDNESS_RAMP_STEP_DB = 0.5
LOUDNESS_RAMP_MAX_WRITES = 16


def loudness_ramp(start, target):
    """The writes that take the compensator from one level to the next.

    The moving controls advance together, in equal decibel steps of at most
    ``LOUDNESS_RAMP_STEP_DB``, so the make-up and the contour never get ahead
    of each other; the final write is the whole target, so nothing is left to
    rounding. A change too large for the write limit takes bigger steps
    rather than longer: it is a slider being dragged, and must not lag.
    """
    moving = ("loudcomp:volume", "limiter:g_in", "bs_l:Gain", "bs_r:Gain")

    def as_db(name, controls):
        value = float(controls[name])
        if name == "limiter:g_in":
            return 20.0 * math.log10(max(value, 1e-6))
        return value

    def from_db(name, value):
        if name == "limiter:g_in":
            return round(10.0 ** (value / 20.0), 6)
        return round(value, 3)

    present = [name for name in moving if name in start and name in target]
    span = max((abs(as_db(name, target) - as_db(name, start)) for name in present), default=0.0)
    writes = max(1, min(LOUDNESS_RAMP_MAX_WRITES, math.ceil(span / LOUDNESS_RAMP_STEP_DB)))
    ramp = []
    for index in range(1, writes):
        fraction = index / writes
        ramp.append({
            name: from_db(name, as_db(name, start) + fraction * (as_db(name, target) - as_db(name, start)))
            for name in present
        })
    ramp.append(dict(target))
    return ramp


def np_free_clip(value, low, high):
    """A clamp that costs no import; the fast paths must stay light."""
    return max(low, min(high, value))


def harmonic_settings(corner_hz):
    """Where the deep bass works, tuned to where this speaker gives up."""
    limit = float(min(HARMONIC_MAX_HZ, max(10.0, corner_hz)))
    # Harmonics are made from what lies below the knee and kept above it,
    # which is the only place the speaker can reproduce them.
    return {"floor_hz": HARMONIC_FLOOR_HZ, "ceil_hz": limit, "final_hp_hz": limit,
            "drive": HARMONIC_DRIVE, "amount": HARMONIC_AMOUNT, "scale": HARMONIC_SCALE}


def harmonic_controls(corner_hz, deep_bass):
    """The live controls of the deep-bass path, for both channels."""
    h = harmonic_settings(corner_hz)
    mult = 2.0 * h["scale"] * h["amount"] if deep_bass else 0.0
    controls = {}
    for side in ("l", "r"):
        controls[f"hb_lp_{side}:Freq"] = h["ceil_hz"]
        controls[f"hb_fh_{side}:Freq"] = h["final_hp_hz"]
        controls[f"hb_fl_{side}:Freq"] = round(3.0 * h["ceil_hz"], 3)
        controls[f"hb_out_{side}:Mult"] = round(mult, 6)
        # The stage before this one is a sigmoid, so the output carries half the
        # multiplier as a constant. Subtract it here rather than leaving it to
        # the high-pass: that filter starts from zero whenever the graph starts
        # or resumes, and the constant then steps through it as a loud thump.
        controls[f"hb_out_{side}:Add"] = round(-0.5 * mult, 6)
    return controls


def harmonic_nodes(side, settings, mult):
    """The deep-bass path for one channel: node lines, links, and its ends.

    bankstown's recipe in PipeWire built-ins: the band below the knee, then
    k·amt·tanh(drive·x) written as 2·k·amt·s with s the logistic 1/(1+e^-2u)
    (exp with base 1/e, +1, log, exp with base 1/e; the constant this adds is
    removed by the path's own high-pass, and no multiplier is negative because
    PipeWire's linear node drops the sign), then the harmonics' own band,
    summed with the untouched signal.  ``mult`` is 2·k·amt with deep bass on
    and 0 with it off: the one control that switches it live.
    """
    h = settings
    specs = (
        ("hb_in", "copy", None),
        ("hb_cl", "clamp", '"Min" = -10 "Max" = 10'),
        ("hb_hp", "bq_highpass", f'"Freq" = {_plain(h["floor_hz"])} "Q" = 0.707'),
        ("hb_lp", "bq_lowpass", f'"Freq" = {_plain(h["ceil_hz"])} "Q" = 0.707'),
        ("hb_g", "linear", f'"Mult" = {_plain(2.0 * h["drive"])} "Add" = 0'),
        ("hb_e1", "exp", f'"Base" = {INVERSE_BASE:.9f}'),
        ("hb_p1", "linear", '"Mult" = 1 "Add" = 1'),
        ("hb_ln", "log", f'"Base" = {NATURAL_BASE:.9f} "M1" = 1 "M2" = 1'),
        ("hb_e2", "exp", f'"Base" = {INVERSE_BASE:.9f}'),
        ("hb_out", "linear", f'"Mult" = {float(mult):.6f} "Add" = {-0.5 * float(mult):.6f}'),
        ("hb_fh", "bq_highpass", f'"Freq" = {_plain(h["final_hp_hz"])} "Q" = 0.707'),
        ("hb_fl", "bq_lowpass", f'"Freq" = {_plain(3.0 * h["ceil_hz"])} "Q" = 0.707'),
        ("hb_mix", "mixer", '"Gain 1" = 1 "Gain 2" = 1'),
    )
    nodes = [f'{{ type = builtin name = {name + "_" + side:<8} label = {label:<12}'
             + (f' control = {{ {control} }}' if control else "") + " }"
             for name, label, control in specs]
    path = [name for name, _, _ in specs[:-1]]
    links = [f'{{ output = "{before}_{side}:Out" input = "{after}_{side}:In" }}'
             for before, after in zip(path, path[1:])]
    links.append(f'{{ output = "hb_cl_{side}:Out" input = "hb_mix_{side}:In 1" }}')
    links.append(f'{{ output = "hb_fl_{side}:Out" input = "hb_mix_{side}:In 2" }}')
    return nodes, links, f"hb_in_{side}:In", f"hb_mix_{side}:Out"


def graph_controls(fit_payload, *, deep_bass=False,
                   loudness_compensation=False, sink_volume_db=0.0):
    """Every control of the fixed-shape graph, for both channels, in order."""
    peaking, low_shelf, high_shelf, bass = fit_sections(fit_payload)
    if len(peaking) > PEAKING_SLOTS:
        raise ValueError(
            f"The graph has {PEAKING_SLOTS} parametric slots; this fit needs {len(peaking)}."
        )
    corner, highpass_q, stages = highpass_settings(fit_payload)
    controls = {}
    for side in ("l", "r"):
        for index in (1, 2):
            controls[f"hp{index}_{side}:Freq"] = (
                corner if index <= stages else PARKED_HIGHPASS_HZ
            )
            controls[f"hp{index}_{side}:Q"] = highpass_q
        _shelf_controls(controls, f"ls_{side}", low_shelf, 100.0)
        _shelf_controls(controls, f"bs_{side}", bass, 100.0)
        for slot in range(1, PEAKING_SLOTS + 1):
            if slot <= len(peaking):
                frequency, q, gain = peaking[slot - 1]
            else:
                frequency, q, gain = 1000.0, 1.0, 0.0
            controls[f"p{slot}_{side}:Freq"] = float(frequency)
            controls[f"p{slot}_{side}:Q"] = float(q)
            controls[f"p{slot}_{side}:Gain"] = float(gain)
        _shelf_controls(controls, f"hs_{side}", high_shelf, 8000.0)
        gain_db = float((fit_payload.get("channel_trim") or {}).get(f"{'left' if side == 'l' else 'right'}_db", 0.0))
        controls[f"bal_{side}:Mult"] = round(10.0 ** (gain_db / 20.0), 6)
        controls[f"bal_{side}:Add"] = 0.0
    controls.update(dynamic_bass_controls(fit_payload, sink_volume_db))
    controls.update(harmonic_controls(corner, deep_bass))
    controls.update(limiter_timing_controls())
    # Last, because the compensation's make-up rides on the limiter's input
    # gain and needs the calibrated value to build on.
    controls.update(loudness_controls(
        sink_volume_db, loudness_compensation, fit_payload["input_gain_linear"]))
    return controls


def _number(value):
    return f"{float(value):.4f}".rstrip("0").rstrip(".") or "0"


# Asks the sound server not to give a node the volume and mute it remembered.
RESTORE_OFF = "state.restore-props = false"


def filter_config(sink, fit_payload, *, deep_bass=False,
                  loudness_compensation=False, sink_volume_db=0.0):
    """The filter-chain that is the calibrated output.

    Both of its nodes ask the sound server not to restore their volume and
    mute (state.restore-props).  It stores them per name and gave a filter
    that was once turned down or muted the same again at every start, which
    is why neither a restart nor a reinstall brought the sound back.
    """
    sink = checked_sink_name(sink)
    controls = graph_controls(
        fit_payload, deep_bass=deep_bass,
        loudness_compensation=loudness_compensation, sink_volume_db=sink_volume_db,
    )
    harmonic = harmonic_settings(highpass_settings(fit_payload)[0])
    nodes, links, inputs, outputs = [], [], [], []
    for side, port in (("l", "l"), ("r", "r")):
        chain = []
        for section in graph_sections():
            name = f"{section}_{side}"
            kind = section.rstrip("0123456789")
            label = SECTION_LABELS[kind]
            if kind == "bal":
                settings = (
                    f'"Mult" = {_number(controls[f"{name}:Mult"])} '
                    f'"Add" = {_number(controls[f"{name}:Add"])}'
                )
            else:
                settings = f'"Freq" = {_number(controls[f"{name}:Freq"])} "Q" = {_number(controls[f"{name}:Q"])}'
                if kind != "hp":
                    settings += f' "Gain" = {_number(controls[f"{name}:Gain"])}'
            nodes.append(
                f'{{ type = builtin name = {name} label = {label} control = {{ {settings} }} }}'
            )
            chain.append(name)
        # The compensator lifts what the ear loses at low level; the
        # high-pass after it still throws away whatever the speaker cannot
        # play, so the lift only survives where it can be heard.
        links.append(f'{{ output = "loudcomp:out_{port}" input = "{chain[0]}:In" }}')
        # Deep bass has to see the low notes before anything takes them away,
        # so its path comes first and feeds the compensator.
        hb_nodes, hb_links, hb_input, hb_output = harmonic_nodes(
            side, harmonic, controls[f"hb_out_{side}:Mult"])
        nodes.extend(hb_nodes)
        links.extend(hb_links)
        links.append(f'{{ output = "{hb_output}" input = "loudcomp:in_{port}" }}')
        inputs.append(f'"{hb_input}"')
        for before, after in zip(chain, chain[1:]):
            links.append(f'{{ output = "{before}:Out" input = "{after}:In" }}')
        links.append(f'{{ output = "{chain[-1]}:Out" input = "limiter:in_{port}" }}')
        outputs.append(f'"limiter:out_{port}"')
    loudness = " ".join(
        f'"{name.split(":", 1)[1]}" = {_number(value)}'
        for name, value in controls.items() if name.startswith("loudcomp:")
    )
    nodes.insert(0, f'''{{ type = lv2 name = loudcomp
      plugin = "{LOUDNESS_URI}"
      control = {{ {loudness} }}
    }}''')
    input_gain = controls["limiter:g_in"]
    nodes.append(f'''{{ type = lv2 name = limiter
      plugin = "http://lsp-plug.in/plugins/lv2/limiter_stereo"
      control = {{ "alr" = 0 "boost" = 0 "g_in" = {input_gain:.6f} "th" = 0.891 "lk" = {LIMITER_LOOKAHEAD_MS:.1f} "at" = {LIMITER_ATTACK_MS:.1f} }}
    }}''')
    indented_nodes = "\n          ".join(nodes)
    indented_links = "\n          ".join(links)
    return f'''# Generated by Omarchy Speaker Calibrator. Boosts require reliable broad deficits and matching headroom.
context.modules = [
  {{ name = libpipewire-module-filter-chain args = {{
    node.description = "{SINK_LABEL}"
    media.name = "{SINK_LABEL}"
    filter.graph = {{
      nodes = [
          {indented_nodes}
      ]
      links = [
          {indented_links}
      ]
      inputs = [ {' '.join(inputs)} ]
      outputs = [ {' '.join(outputs)} ]
    }}
    audio.channels = 2
    audio.position = [ FL FR ]
    capture.props = {{
      node.name = "{VIRTUAL_SINK}"
      media.class = Audio/Sink
      node.nick = "{SINK_LABEL}"
      node.description = "{SINK_LABEL}"
      {RESTORE_OFF}
    }}
    playback.props = {{
      node.name = "{VIRTUAL_SINK}_output"
      node.passive = true
      target.object = "{sink}"
      node.dont-move = true
      node.dont-fallback = true
      node.linger = true
      {RESTORE_OFF}
    }}
  }} }}
]
'''


def backup(path):
    if path.exists():
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        destination = DATA / "backups" / f"{path.name}.{stamp}"
        secure_directory(destination.parent)
        shutil.copy2(path, destination)


def sink_description(name):
    """A readable name for any output, including ones this never calibrates.

    Bluetooth and HDMI outputs are not candidates for a calibration, so they
    are absent from the device list, but the panel still has to be able to say
    where the sound went.
    """
    if not name:
        return None
    for item in pactl_json("sinks"):
        if item.get("name") == name:
            return item.get("description") or name
    return name


def set_sink_mute(name, muted):
    return run(["pactl", "set-sink-mute", name, "1" if muted else "0"],
               check=False, capture=True).returncode == 0


def hand_on_mute(sinks, speaker):
    """Move a mute of the calibrated output to the speakers; False when that failed.

    Speakers first, so nothing is heard on the way.  The mute key reaches the
    speakers and not the filter, so a muted filter could only be undone in a
    mixer.
    """
    if not any(item.get("name") == VIRTUAL_SINK and item.get("mute") is True for item in sinks):
        return True
    return set_sink_mute(speaker, True) and set_sink_mute(VIRTUAL_SINK, False)


def hand_on_volume(speaker, ours, theirs):
    """Move what the calibrated output is turned down by to the speakers; False when that failed.

    The two volumes multiply, so moving the attenuation keeps the loudness;
    the speakers go down first, so nothing jumps on the way.
    """
    if volume_near(ours, BASE_VOLUME, 0.1):
        return True
    # A filter turned above 100% goes back to it; that boost is not passed on.
    shares = [min(value, BASE_VOLUME) for value in ours]
    if len(shares) != len(theirs):
        loudest = max(shares)
        if loudest and not volume_near(shares, loudest, 0.1):
            # A balance has no place on speakers with other channels.  It
            # stays where it was set: at full, the quiet side would be heard.
            return True
        shares = [loudest] * len(theirs)
    lowered = [round(share * value / BASE_VOLUME) for share, value in zip(shares, theirs)]
    if not set_sink_volume(speaker, lowered):
        return False
    if not set_sink_volume(VIRTUAL_SINK, [BASE_VOLUME] * len(ours)):
        # Left lowered, the next try would take the same attenuation off twice.
        # Only where the filter is still down, though: one that did go up, with
        # just the answer lost on the way, would leave the speakers at full.
        if not filter_at_full():
            set_sink_volume(speaker, theirs)
        return False
    return True


def filter_at_full():
    """Whether the calibrated output stands at 100% now; False when that cannot be read."""
    try:
        return volume_near(sink_volume_values(pactl_json("sinks"), VIRTUAL_SINK), BASE_VOLUME, 0.1)
    except (subprocess.CalledProcessError, ValueError, OSError):
        return False


def settle_filter_volume(sinks=None, *, mute=True):
    """Hand what the calibrated output is turned down by, and its mute, to the speakers.

    Its own volume is meant to stay at 100%, unmuted.  Where plugging in
    headphones takes the speaker output away, the volume keys find no device
    behind the filter and turn or mute the filter itself, and it is still that
    way when the speakers return.

    While the speakers are away it is left as it is: raised then, what the user
    turned down would be forgotten and the speakers would come back at full.
    False when the volumes could not be read or set.
    """
    speaker = listening_sink()
    if sinks is None:
        try:
            sinks = pactl_json("sinks")
        except (subprocess.CalledProcessError, ValueError, OSError):
            return False
    ours = sink_volume_values(sinks, VIRTUAL_SINK)
    theirs = sink_volume_values(sinks, speaker)
    if speaker == VIRTUAL_SINK or ours is None or theirs is None or speakers_away(sinks, speaker):
        return True
    speaker = checked_sink_name(speaker)
    if mute and not hand_on_mute(sinks, speaker):
        return False
    return hand_on_volume(speaker, ours, theirs)


# Where the sound was sent while headphones played, to take back only that.
STEPPED_ASIDE = DATA / "stepped-aside.json"


def stepped_aside_to():
    try:
        note = json.loads(read_text_bounded(STEPPED_ASIDE, 4096, missing_ok=True) or "null")
    except (OSError, ValueError, RecursionError):
        return None
    name = note.get("to") if isinstance(note, dict) else None
    return name if isinstance(name, str) and SINK_NAME_PATTERN.fullmatch(name) else None


def forget_stepped_aside():
    with contextlib.suppress(OSError):
        STEPPED_ASIDE.unlink()


def default_sink():
    """The output that new sound goes to now."""
    return run(["pactl", "get-default-sink"], check=False, capture=True).stdout.strip()


def hand_over_to(headphones):
    """Make the headphones' output the default and note that this did; False when it could not."""
    if run(["pactl", "set-default-sink", checked_sink_name(headphones)], check=False).returncode != 0:
        return False
    secure_directory(DATA)
    write_atomic(STEPPED_ASIDE, json.dumps({"to": headphones}) + "\n")
    # A stream somebody pinned to the calibrated output would stay on it,
    # unheard.  Moved to the default it is no longer pinned, and follows.
    for index in streams_on(VIRTUAL_SINK):
        run(["pactl", "move-sink-input", str(index), "@DEFAULT_SINK@"], check=False)
    return True


def take_back(sinks):
    """Make the calibration the default again, but only from where the sound was sent.

    An output the user chose meanwhile stays.  Where the headphone output
    disappears again the sound server falls back to the calibration by
    itself.  Where it is the speakers' own output, the sound server may not
    have gone back to it yet when this looks, so the calibration is chosen
    again whichever of the two is the default.  False when the sound server
    did not say what the default is, or did not take the calibration: the
    note is kept then, and it is tried again.
    """
    sent = stepped_aside_to()
    if sent is None:
        return True
    if any(item.get("name") == sent for item in sinks):
        default = default_sink()
        if not default:
            return False
        if default in (sent, VIRTUAL_SINK) and run(
                ["pactl", "set-default-sink", VIRTUAL_SINK], check=False).returncode != 0:
            return False
    forget_stepped_aside()
    return True


def step_aside(sinks=None):
    """Let headphones have the sound while they play in the speakers' place.

    The calibration belongs to the speakers it measured.  As the default
    output it kept the sound while headphones were in: through the speakers'
    correction where they share an output, and nowhere at all where the
    speaker output is gone, which is when the volume keys ended up on the
    filter.  So while headphones play instead, the default output becomes
    theirs, and the keys and the sound follow it; when the speakers are back
    it returns to the calibration.  False when the outputs could not be read.
    """
    speaker = listening_sink()
    if speaker == VIRTUAL_SINK:
        return True
    try:
        if sinks is None:
            sinks = pactl_json("sinks")
        if not any(item.get("name") == VIRTUAL_SINK for item in sinks):
            return True
        if not speakers_away(sinks, speaker):
            return take_back(sinks)
        headphones = headphones_instead(sinks, speaker)
        if headphones is None or default_sink() != VIRTUAL_SINK:
            return True
        return hand_over_to(headphones)
    except (subprocess.CalledProcessError, ValueError, OSError):
        return False


def use_calibrated_output():
    """Send the sound back through the calibration.

    Plugging in headphones or connecting a speaker moves the default output,
    which takes the filter out of the path.  Nothing is broken when that
    happens and nothing is changed behind the user's back; this is the way
    back, asked for.  Asked for, it has to be heard, so the calibrated output's
    own volume is put right and its own mute is dropped, not handed on.
    """
    sinks = pactl_json("sinks")
    if not any(item.get("name") == VIRTUAL_SINK for item in sinks):
        raise SystemExit("The calibrated output is not running; install a calibration first.")
    speaker = listening_sink()
    if speaker != VIRTUAL_SINK and speakers_away(sinks, speaker):
        raise SystemExit("The calibrated speakers are not available right now. If headphones are "
                         "plugged in, unplug them and try again.")
    if not settle_filter_volume(sinks, mute=False):
        raise SystemExit("The volume of the calibrated output could not be put right; try again.")
    run(["pactl", "set-sink-mute", VIRTUAL_SINK, "0"], check=False)
    forget_stepped_aside()
    move_apps(VIRTUAL_SINK)
    return {**status_payload(), "message": "Sound is going through the calibration again."}


def move_apps(target):
    run(["pactl", "set-default-sink", checked_sink_name(target)])
    for stream in pactl_json("sink-inputs"):
        props = stream.get("properties", {})
        if props.get("application.name") and props.get("application.name") != "EasyEffects":
            run(["pactl", "move-sink-input", str(stream["index"]), target], check=False)


def streams_on(sink):
    """The application streams playing on this sink now, by index."""
    index = next((item.get("index") for item in pactl_json("sinks") if item.get("name") == sink), None)
    if index is None:
        return []
    return [stream["index"] for stream in pactl_json("sink-inputs")
            if stream.get("sink") == index
            and (stream.get("properties") or {}).get("application.name")
            and stream["properties"]["application.name"] != "EasyEffects"]


def sink_present(name):
    return any(item.get("name") == name for item in pactl_json("sinks"))


def wait_for_sink(name, attempts=30):
    """True once a sink of this name exists, polling every quarter second."""
    for _ in range(attempts):
        if sink_present(name):
            return True
        time.sleep(0.25)
    return False


def _stored_compare_state():
    try:
        state = parse_json(read_text_bounded(COMPARE_STATE) or '')
    except (OSError, ValueError):
        state = {}
    return state if isinstance(state, dict) else {}


def compare_state():
    return {"bypass": bool(_stored_compare_state().get("bypass", False))}


def write_compare_state(state):
    write_atomic(COMPARE_STATE, json.dumps({"bypass": bool(state.get("bypass"))}) + "\n")


def transparent_controls(level_match_db=0.0):
    """Controls that make the running graph pass audio through unchanged.

    The high-pass sections drop to 10 Hz, every gain goes to 0 dB and the bass
    add-on is bypassed, so what is left is the speaker as it was; only the
    -1 dBFS ceiling remains.  ``level_match_db`` turns that plain sound down
    to the loudness the correction plays at, so switching between them is a
    question about tone rather than about volume.
    """
    controls = graph_controls(
        {"filters": [], "input_gain_linear": 10.0 ** (float(level_match_db) / 20.0)},
        deep_bass=False,
    )
    for name in list(controls):
        if name.startswith("hp") and name.endswith(":Freq"):
            controls[name] = 10.0
    return controls


def profile_summary(path):
    """A short label for a saved profile, or None when there is none."""
    try:
        profile = parse_json(read_text_bounded(path) or '')
    except (OSError, ValueError):
        return None
    return profile_summary_of(profile) if isinstance(profile, dict) else None


def profile_summary_of(profile):
    """A short label for a profile."""
    fit = profile.get("fit") or {}
    created = str(profile.get("created_at", ""))[:16].replace("T", " ")
    # The microphone comes right after the date: with one profile per kind of
    # microphone, that is the word that tells the two apart.
    kind = microphone_kind(profile)
    positions = "3 positions · " if (profile.get("measurement") or {}).get("positions") else ""
    return {
        "created_at": profile.get("created_at"),
        "microphone_kind": kind,
        "label": f"{created} · {MICROPHONE_KIND_LABELS[kind]} · {positions}"
                 f"{fit.get('filter_count', 0)} filters · "
                 f"{VOICING_LABELS.get(profile.get('voicing'), 'neutral')} · "
                 f"{BASS_LABELS.get(profile.get('bass'), 'normal bass')} · "
                 f"{LOUDNESS_LABELS.get(profile.get('loudness'), 'protected')}",
        "voicing": profile.get("voicing", "neutral"),
        "bass": profile.get("bass", "normal"),
        "loudness": profile.get("loudness", "protected"),
        "plugin_version": profile.get("plugin_version"),
    }


def service_active():
    return run(
        ["systemctl", "--user", "is-active", SERVICE], check=False, capture=True
    ).stdout.strip() == "active"


def tuning_node_id():
    """PipeWire id of the running tuning sink, or None."""
    # pactl carries PipeWire's object id and answers in a third of the time a
    # full dump takes; the dump remains as the fallback.
    for item in pactl_json("sinks"):
        if item.get("name") == VIRTUAL_SINK:
            try:
                return int((item.get("properties") or {})["object.id"])
            except (KeyError, TypeError, ValueError):
                break
    try:
        nodes = parse_json(run(["pw-dump"], capture=True).stdout)
    except (subprocess.CalledProcessError, ValueError, OSError):
        return None
    for node in nodes:
        if node.get("type") != "PipeWire:Interface:Node":
            continue
        props = node.get("info", {}).get("props", {})
        if props.get("node.name") == VIRTUAL_SINK and props.get("media.class") == "Audio/Sink":
            return node.get("id")
    return None


def live_controls(node_id):
    """The running filter graph's controls by name."""
    try:
        nodes = parse_json(run(["pw-dump", str(node_id)], capture=True).stdout)
    except (subprocess.CalledProcessError, ValueError, OSError):
        return {}
    for node in nodes:
        for entry in node.get("info", {}).get("params", {}).get("Props", []):
            items = entry.get("params")
            if items and "limiter:g_in" in items:
                return dict(zip(items[0::2], items[1::2]))
    return {}


def write_controls(node_id, controls):
    """Set controls on a running filter without reading them back.

    The verification below is worth its cost when a profile is installed and
    wrong values would be heard for as long as it plays.  It is not worth it
    on every turn of the volume knob, so the tracker uses this directly.
    """
    payload = " ".join(f'"{name}" {float(value):.6f}' for name, value in controls.items())
    return run(
        ["pw-cli", "set-param", str(node_id), "Props", f"{{ params = [ {payload} ] }}"],
        check=False, capture=True,
    ).returncode == 0


class ControlSession:
    """One ``pw-cli`` kept open, so a ramp costs one process, not one per step.

    ``write_controls`` forks a process and connects a client for every write,
    and that costs more than the write itself: about twenty milliseconds here.
    A ramp meant to step every ``RAMP_INTERVAL_SECONDS`` was really stepping at
    that plus a spawn, and one key press opened and closed a client per step.
    This streams the steps into one client instead.

    Nothing it says is read.  An interactive pw-cli also prints every object
    that comes and goes on the bus, for as long as it lives.  Read only while
    a ramp was written, that filled its pipe between two ramps and stalled it,
    so the next volume change failed; and waiting for it to go quiet, to know
    it had connected, never ended on a busy bus.  What has to be known to have
    landed, the last step of a ramp and any write that stands alone, goes
    through ``write_controls``, which has an exit code.
    """

    # A command sent before the remote is connected is refused as an unknown global.
    CONNECT_SECONDS = 0.15

    def __init__(self, argv=None):
        self.argv = list(argv or ["pw-cli"])
        self.process = None

    def _start(self):
        self.close()
        try:
            self.process = subprocess.Popen(
                self.argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, bufsize=0)
            # A pw-cli that stops reading fills its pipe; a write that would
            # then wait is refused instead, and the session started again.
            os.set_blocking(self.process.stdin.fileno(), False)
        except OSError:
            self.close()
            return False
        time.sleep(self.CONNECT_SECONDS)
        if self.process.poll() is not None:
            self.close()
            return False
        return True

    def write(self, node_id, controls):
        """Stream one step; False when there is no pw-cli to take it."""
        if self.process is None or self.process.poll() is not None:
            if not self._start():
                return False
        payload = " ".join(
            f'"{name}" {float(value):.6f}' for name, value in controls.items())
        line = f"set-param {node_id} Props {{ params = [ {payload} ] }}\n".encode()
        try:
            if self.process.stdin.write(line) != len(line):
                raise OSError("pw-cli is not taking what is written to it")
        except (BrokenPipeError, OSError, ValueError):
            self.close()
            return False
        return True

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=2)
        process.stdin.close()


def apply_controls_live(controls):
    """Update the running filter in place; False when it must be restarted."""
    node_id = tuning_node_id()
    if node_id is None:
        return False
    if not write_controls(node_id, controls):
        return False
    # One read-back does both jobs: a control the running graph does not have
    # (an older shape, which only a restart can replace) shows up as missing,
    # and a value that did not land shows up as different.
    after = live_controls(node_id)
    for name, value in controls.items():
        try:
            readback = float(after[name])
        except (KeyError, TypeError, ValueError):
            return False
        if abs(readback - float(value)) > 1e-3 * max(1.0, abs(float(value))):
            return False
    return True


def activate_profile(profile):
    """Make the running tuning play this profile, live when possible.

    The graph file is regenerated from the profile's filters either way, so
    the on-disk graph always has the fixed shape and the next activation can
    be live even if this one had to restart an older graph.
    """
    fit = profile.get("fit") or {}
    deep_bass = profile.get("deep_bass") == "on"
    compensation = profile.get("loudness_compensation") == "on"
    volume = sink_volume_db(listening_sink(profile))
    controls = graph_controls(
        fit, deep_bass=deep_bass,
        loudness_compensation=compensation, sink_volume_db=volume,
    )
    graph = filter_config(
        profile["speaker"]["name"], fit, deep_bass=deep_bass,
        loudness_compensation=compensation, sink_volume_db=volume,
    )
    state = compare_state()
    if state["bypass"]:
        state["bypass"] = False
        write_compare_state(state)
    # The sound changes first.  The running graph never reads the file on
    # disk, so nothing audible should wait for its fsyncs.  A unit file that
    # changed was already reloaded by write_unit, and restart_tuning reloads
    # again before it restarts.
    #
    # The speaker is the one thing a control cannot change: it is the graph's
    # target, read when the host starts.  The controls of a graph aimed at
    # another speaker would all land, and the sound would stay where it was.
    running = running_target()
    same_speaker = running is None or running == checked_sink_name(profile["speaker"]["name"])
    live = same_speaker and service_active() and apply_controls_live(controls)
    # The graph file is written only when it changed, so that a restart, now
    # or later, loads what is playing.
    try:
        unchanged = read_text_bounded(FRAGMENT) == graph
    except (OSError, UnsafeFile):
        unchanged = False
    if not unchanged:
        write_atomic(FRAGMENT, graph)
    if live:
        return "live"
    restart_tuning()
    return "restart"


def running_target():
    """The speaker the tuning graph on disk plays into, or None when unknown."""
    try:
        text = read_text_bounded(FRAGMENT, errors="ignore") or ""
    except (OSError, UnsafeFile):
        return None
    if not text.startswith(CALIBRATOR_HEADER):
        return None
    match = re.search(r'^\s*target\.object = "([^"\\]+)"', text, re.MULTILINE)
    return match.group(1) if match else None


def refresh_filter_file():
    """Give a filter file written by an older version what it lacks; True when it was changed.

    The file is only written when a setting changes, so a filter installed
    before it asked not to be given a remembered volume and mute would go on
    getting them at every start.  Those two lines are added and nothing else
    is touched, and nothing is restarted: the file is read when the filter
    next starts.
    """
    try:
        text = read_text_bounded(FRAGMENT) or ""
    except (OSError, ValueError):
        return False
    if not text.startswith(CALIBRATOR_HEADER) or "state.restore-props" in text:
        return False
    # Each of the two nodes' properties, up to the brace that closes them.
    props = re.compile(r"^( *)((?:capture|playback)\.props = \{\n(?:\1 +\S.*\n)*)\1\}", re.MULTILINE)
    fresh, nodes = props.subn(lambda found: f"{found[1]}{found[2]}{found[1]}  {RESTORE_OFF}\n{found[1]}}}", text)
    if nodes != 2:
        return False
    try:
        write_atomic(FRAGMENT, fresh)
    except OSError:
        return False
    return True


@contextlib.contextmanager
def added_sound_silenced():
    """Mute everything that invents sound while the filters are measured.

    The bass add-on makes harmonics that were never in the signal, and the
    loudness compensator bends the response by an amount that depends on the
    volume knob.  Neither is something a linear model of the filters
    predicts, so a check that left them running would measure them as error
    exactly where they act, and feeding that back would have the optimizer
    cut away what they had just added.  Only their own controls are touched,
    so the filters under test are untouched.
    """
    node_id = tuning_node_id() if service_active() else None
    live = live_controls(node_id) if node_id is not None else {}
    if not live:
        raise ValueError("Cannot read the tuning controls. Switch the calibration on and retry the check.")
    running, quiet = {}, {}

    harmonics = {name: value for name, value in live.items()
                 if name.startswith("hb_out_")}
    if any(name.endswith(":Mult") and float(value) > 0.0 for name, value in harmonics.items()):
        running.update(harmonics)
        quiet.update({name: 0.0 for name in harmonics})

    compensation = {
        name: value for name, value in live.items() if name.startswith("loudcomp:")
    }
    if compensation and compensation.get("loudcomp:enabled", 0.0) >= 0.5:
        # The make-up that pays back the contour's attenuation lives on the
        # limiter, so silencing the contour has to take that back off too, or
        # the speaker would be measured louder than it plays.
        makeup = loudness_makeup_linear(float(compensation.get("loudcomp:volume", 0.0)))
        gain = float(live.get("limiter:g_in", 1.0))
        running.update(compensation)
        running["limiter:g_in"] = gain
        quiet.update({**compensation, "loudcomp:enabled": 0.0,
                      "loudcomp:volume": 0.0, "loudcomp:input": 1.0,
                      "limiter:g_in": round(gain / makeup, 6)})

    if not quiet:
        yield False
        return
    try:
        if not apply_controls_live(quiet):
            raise ValueError("Cannot temporarily disable playback effects. No check was recorded.")
        yield True
    finally:
        if tuning_node_id() != node_id or not apply_controls_live(running):
            original = load_profile(PROFILE)
            if original and graph_kind() == "calibrator":
                activate_profile(original)
            raise ValueError("The tuning controls changed during the check. Check the output and retry.")


@contextlib.contextmanager
def correction_silenced():
    """Flatten the running filter while the raw speakers are measured.

    Sweeps are played straight at the physical device, which already bypasses
    the filter chain, but that relies on the stream landing where it was
    aimed.  Flattening the filter as well makes a calibration measure the bare
    speakers even if the stream is routed through the correction, so a profile
    can never be fitted to a sound that was already corrected.  The previous
    control values are restored afterwards, without restarting the tuning.
    """
    node_id = tuning_node_id() if service_active() else None
    if node_id is None or compare_state()["bypass"]:
        yield False
        return
    # Flattened, not level-matched: a calibration measures the speaker as it
    # is, and an attenuation here would be measured as the speaker being quiet.
    wanted = set(transparent_controls())
    live = live_controls(node_id)
    saved = {name: value for name, value in live.items() if name in wanted}
    if len(saved) != len(wanted) or not apply_controls_live(transparent_controls()):
        # The filter could not be flattened, so leave it alone and rely on the
        # stream target; the measurement records that this happened.
        yield False
        return
    try:
        yield True
    finally:
        apply_controls_live(saved)


def playing_profile():
    """The profile that should be audible now."""
    return load_profile(PROFILE)


def bypass_level_match(profile):
    """Attenuation for the plain speakers, matched to the correction's loudness."""
    fit = (profile or {}).get("fit") or {}
    if "loudness_loss_db" not in fit:
        # A profile from before the loudness of a correction was measured.
        return 0.0
    # From the light module rather than the optimizer: the panel asks for this
    # on every status read, and the optimizer would load numpy to answer it.
    from calibration_levels import bypass_level_match_db
    return bypass_level_match_db(fit)


def bypass_toggle():
    """Switch the running graph between unity and the playing profile, live."""
    state = compare_state()
    profile = playing_profile()
    if profile is None:
        raise SystemExit("No calibration is installed, so there is nothing to switch off.")
    match = bypass_level_match(profile)
    if not state["bypass"]:
        method = "live"
        flat = transparent_controls(level_match_db=match)
        if not (service_active() and apply_controls_live(flat)):
            # The running graph has an older shape, so its controls cannot be
            # zeroed by name.  Activating the profile regenerates the graph in
            # the current shape (restarting once); then unity can be applied.
            method = activate_profile(profile)
            if not apply_controls_live(transparent_controls(level_match_db=match)):
                raise SystemExit(
                    "Could not switch the calibration off; the tuning was restarted with it on."
                )
        state = compare_state()
        state["bypass"] = True
        write_compare_state(state)
    else:
        # activate_profile clears the bypass flag itself.
        method = activate_profile(profile)
    payload = compare_payload()
    payload["method"] = method
    payload["level_match_db"] = match
    return payload


def write_unit(path, text):
    """Write a systemd unit only when it changed, and reload systemd when it did.

    systemd marks a unit for a reload as soon as its file is newer than the
    copy it read, even with the same bytes, and then warns on every command
    for that service.  A unit that did change has to be read before the next
    start, or the next restart runs the old one.  Returns whether it was
    written.
    """
    try:
        if read_text_bounded(path) == text:
            return False
    except OSError:
        pass
    write_atomic(path, text)
    run(["systemctl", "--user", "daemon-reload"], check=False)
    return True


def restart_tuning():
    """Start the tuning host, or restart it with the graph on disk.

    Starting it is switching the calibration on, so everything playing moves
    to it and it becomes the default output.  A restart only puts back what
    played through it: while the host restarts its streams fall back to
    another output for a moment, and a stream on headphones or HDMI was never
    the calibration's to take.
    """
    running = calibration_sink_present()
    streams = streams_on(VIRTUAL_SINK) if running else []
    default = default_sink() if running else ""
    kept = filter_volume_to_keep() if running else None
    run(["systemctl", "--user", "daemon-reload"])
    run(["systemctl", "--user", "enable", "--now", SERVICE])
    run(["systemctl", "--user", "restart", SERVICE])
    if not wait_for_sink(VIRTUAL_SINK, 30):
        raise SystemExit("The tuning sink did not appear; inspect the user service status.")
    if kept:
        values, muted = kept
        set_sink_volume(VIRTUAL_SINK, values)
        if muted:
            set_sink_mute(VIRTUAL_SINK, True)
    # A filter written by an older version was given back the volume and mute
    # the sound server remembered for it.
    settle_filter_volume()
    if not running:
        move_apps(VIRTUAL_SINK)
        return
    for index in streams:
        run(["pactl", "move-sink-input", str(index), VIRTUAL_SINK], check=False)
    if default == VIRTUAL_SINK:
        run(["pactl", "set-default-sink", VIRTUAL_SINK], check=False)


def filter_volume_to_keep():
    """Before the filter restarts: what it is turned down by, which the new one would not have.

    The new filter starts at 100%, unmuted.  One that was turned down or muted
    and had not been handed to the speakers yet would come back at full.  So
    it is handed on first, the speakers being lowered before the filter goes.
    What cannot be handed on, the speakers being away, is returned for the new
    filter as (volumes, muted); None when there is nothing to keep.
    """
    settle_filter_volume()
    try:
        sinks = pactl_json("sinks")
    except (subprocess.CalledProcessError, ValueError, OSError):
        return None
    ours = sink_volume_values(sinks, VIRTUAL_SINK)
    muted = any(item.get("name") == VIRTUAL_SINK and item.get("mute") is True for item in sinks)
    if ours is None or (volume_near(ours, BASE_VOLUME, 0.1) and not muted):
        return None
    return [min(value, BASE_VOLUME) for value in ours], muted


def require_limiter():
    if not LIMITER_PROBE.exists():
        raise SystemExit(
            f"The filter chain needs {LIMITER_PACKAGE}, which this machine does "
            "not have. The panel can install it for you, or run:\n"
            f"  omarchy pkg add {LIMITER_PACKAGE}"
        )


def install_profile(profile):
    require_limiter()
    secure_directory(DATA, repair_contents=True)
    previous = load_profile(PROFILE)
    baseline = load_verification() if previous and comparable_profiles(previous, profile) else None
    # Into the library first: what played until now is written back to its
    # own entry, and this one is added as the one that plays.
    library_add(profile)
    pending = DATA / "pending-comparison.json"
    if (baseline and not baseline["stale"] and baseline["verdict"] == "pass"
            and baseline.get("speaker_volume_db") is not None
            and profile_identity(previous) != profile_identity(profile)):
        write_atomic(pending, json.dumps({
            "installed": profile["library_played_at"], "candidate": profile_identity(profile),
            "previous": profile_identity(previous), "check": baseline,
        }))
    else:
        pending.unlink(missing_ok=True)
    write_compare_state({"bypass": False})
    for path in (HOST, FRAGMENT, UNIT):
        backup(path)
        secure_directory(path.parent)
    write_atomic(HOST, HOST_TEXT)
    # Not the graph: activate_profile writes it, and has to read the one on
    # disk first to know which speaker the running tuning plays into.
    write_unit(UNIT, UNIT_TEXT)
    write_atomic(PROFILE, json.dumps(profile, indent=2) + "\n")
    return activate_profile(profile)


def load_profile(path):
    """A profile, or None for anything that is not one: a missing or refused
    file, broken JSON, or JSON of another shape, which would otherwise stop
    every status that reads it."""
    try:
        profile = json.loads(read_text_bounded(path) or '')
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(profile, dict):
        return None
    fit, speaker = profile.get("fit"), profile.get("speaker")
    if not isinstance(fit, dict) or not fit or not isinstance(speaker, dict) or not speaker.get("name"):
        return None
    return profile


# How a switch landed, in the words the panel shows after it.
SWITCH_WORDS = {"live": " · switched live"}


def compare_payload(profile=None):
    return {
        "bypass": compare_state()["bypass"],
        "level_match_db": bypass_level_match(profile if profile is not None else playing_profile()),
    }


# ---- the calibration library ---------------------------------------------------
# Every calibration that played is kept on disk, so any of them is one click
# away: the last LIBRARY_KEEP of one's own, the last LIBRARY_SHARED_KEEP loaded
# from the registry, and every pinned one, of which there are at most
# LIBRARY_PINNED_MAX.  Nothing runs for them and nothing is held in
# memory.  PROFILE is the one that plays and the live copy of its entry: the
# bass, loudness and deep-bass switches change PROFILE alone, and it is
# written back into its entry before anything else plays.  The index holds
# what the panel lists, so the status never reads the profiles themselves.

def profile_identity(profile):
    """The library id of a profile, fixed the first time it is added."""
    known = profile.get("library_id")
    if isinstance(known, str) and LIBRARY_ID.fullmatch(known):
        return known
    imported = profile.get("imported") or {}
    if imported.get("registry"):
        key = ["registry", imported["registry"]]
    elif imported:
        # A shared file carries the day it was measured and not the time, so
        # two from the same day are told apart by their filters.
        key = ["file", (profile.get("fit") or {}).get("filters"), imported.get("exported_at")]
    else:
        key = ["measured", profile.get("created_at"), (profile.get("speaker") or {}).get("name")]
    return hashlib.sha256(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()[:12]


def profile_source(profile):
    imported = profile.get("imported") or {}
    return "shared" if imported.get("registry") else ("imported" if imported else "measured")


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def _entry_file(identifier):
    if not isinstance(identifier, str) or not LIBRARY_ID.fullmatch(identifier):
        raise SystemExit("That is not a calibration in the list.")
    return LIBRARY / f"{identifier}.json"


def _entry_summary(profile):
    summary = profile_summary_of(profile)
    imported = profile.get("imported") or {}
    summary["name"] = short_label(imported.get("name"))
    summary["speaker"] = short_label((profile.get("speaker") or {}).get("description")) \
        or short_label((profile.get("speaker") or {}).get("name"))
    return summary


def _clean_entry(item):
    """An index row as this program writes it, or None."""
    if not isinstance(item, dict):
        return None
    identifier = item.get("id")
    if not isinstance(identifier, str) or not LIBRARY_ID.fullmatch(identifier):
        return None
    registry = item.get("registry")
    return {
        "id": identifier,
        "source": item.get("source") if item.get("source") in LIBRARY_SOURCES else "measured",
        "registry": registry if isinstance(registry, str) and REGISTRY_ID.fullmatch(registry) else None,
        "pinned": item.get("pinned") is True,
        "added_at": short_label(item.get("added_at"), 40),
        "played_at": short_label(item.get("played_at"), 40) or "",
        "summary": item.get("summary") if isinstance(item.get("summary"), dict) else {},
    }


class LibraryUnreadable(SystemExit):
    """The index is there and cannot be used: nothing in the list may change."""


LIBRARY_UNREADABLE = ("The list of calibrations cannot be read (library/index.json), so nothing in it "
                      "was changed. Move that file away and the list is rebuilt from the calibrations "
                      "themselves; pins are not kept, so pin again the ones to keep.")


def _read_index():
    """The index, or None when there is none yet.

    An index that is there but refused or unreadable is not "none": rebuilding
    over it would forget every pin, and the next prune would then delete
    calibrations that were pinned.  So it stops every change instead.  An
    empty file holds no pins to forget, and counts as none.
    """
    try:
        text = read_text_bounded(LIBRARY_INDEX)
        if text is None or not text.strip():
            return None
        data = json.loads(text)
    except (OSError, ValueError, RecursionError):
        raise LibraryUnreadable(LIBRARY_UNREADABLE)
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise LibraryUnreadable(LIBRARY_UNREADABLE)
    entries, seen = [], set()
    # Every row is read, pinned ones however old: one cut here would be
    # written back by the next change, and its file never pruned.
    for item in data["entries"][:LIBRARY_SCAN_LIMIT]:
        entry = _clean_entry(item)
        if entry and entry["id"] not in seen and _entry_file(entry["id"]).exists():
            seen.add(entry["id"])
            entries.append(entry)
    return entries


def _write_index(entries):
    entries = sorted(entries, key=lambda entry: entry["played_at"], reverse=True)
    secure_directory(LIBRARY)
    write_atomic(LIBRARY_INDEX, json.dumps({"entries": entries}, indent=1) + "\n")
    return entries


def _entry_for(profile, *, played_at, pinned=False, added_at=None):
    imported = profile.get("imported") or {}
    return _clean_entry({
        "id": profile_identity(profile), "source": profile_source(profile),
        "registry": imported.get("registry"), "pinned": pinned,
        "added_at": added_at or played_at, "played_at": played_at,
        "summary": _entry_summary(profile),
    })


def _store_entry(profile):
    identifier = profile_identity(profile)
    profile["library_id"] = identifier
    secure_directory(LIBRARY)
    write_atomic(_entry_file(identifier), json.dumps(profile, indent=2) + "\n")
    return identifier


def _library_files(*, first_only=False):
    """The entry files in the library directory, by name, with a budget.

    Only names are looked at, at most LIBRARY_SCAN_LIMIT of them; other files
    lying there are passed over, not a reason to stop looking.
    """
    files = []
    try:
        with os.scandir(LIBRARY) as listing:
            for seen, item in enumerate(listing):
                if seen >= LIBRARY_SCAN_LIMIT:
                    break
                stem, _, suffix = item.name.partition(".")
                if suffix == "json" and LIBRARY_ID.fullmatch(stem):
                    files.append(LIBRARY / item.name)
                    if first_only:
                        break
    except OSError:
        return []
    return sorted(files)


def _rebuild_index():
    """An index from the entry files alone, when there is no index.

    Every calibration found is listed, the most recently played first, so
    each is still pruned by the usual rules and none is left on disk unlisted.
    """
    entries = []
    for file in _library_files():
        profile = load_profile(file)
        if profile is None or profile.get("library_id") != file.stem:
            continue
        stamp = str(profile.get("library_played_at") or profile.get("created_at") or "")
        entries.append(_entry_for(profile, played_at=stamp))
    return _write_index(entries)


def _migrate():
    """Fill the library from the two slots and the held decision of before."""
    raw = _stored_compare_state()
    candidates = []
    # What plays comes first: the previous slot, if that was what played.
    if raw.get("active") == "previous" and load_profile(PREVIOUS_PROFILE) is not None:
        playing = load_profile(PREVIOUS_PROFILE)
    else:
        playing = load_profile(PROFILE)
    if playing is not None:
        candidates.append(playing)
    for path in (PROFILE, PREVIOUS_PROFILE, HELD_PROFILE, HELD_PREVIOUS):
        profile = load_profile(path)
        if profile is not None:
            candidates.append(profile)
    proposal = load_profile(PROPOSAL)
    if proposal is not None and (proposal.get("quality") or {}).get("accepted"):
        candidates.append(proposal)
    entries, seen = [], set()
    now = _now()
    for index, profile in enumerate(candidates):
        identifier = profile_identity(profile)
        if identifier in seen:
            continue
        seen.add(identifier)
        stamp = now if index == 0 and playing is not None else str(profile.get("created_at") or "")
        profile["library_played_at"] = stamp
        _store_entry(profile)
        entries.append(_entry_for(profile, played_at=stamp))
    entries = _write_index(entries)
    if playing is not None:
        # Already audible, so it is written down and not activated again.
        write_atomic(PROFILE, json.dumps(playing, indent=2) + "\n")
    write_compare_state({"bypass": raw.get("bypass", False)})
    for path in (PREVIOUS_PROFILE, HELD_PROFILE, HELD_PREVIOUS):
        try:
            path.unlink()
        except OSError:
            pass
    return entries


def library_entries():
    """The list, filled from the old slots or rebuilt from its files when it has to be.

    Filling and rebuilding write PROFILE and the index, so they take the state
    lock even from a status read: an install running at that moment must not
    have its new PROFILE overwritten by the old one.  When another change
    holds the lock, a status gets no list this time, and the next one does.
    """
    entries = _read_index()
    if entries is not None:
        return entries
    with state_lock():
        # Another run may have filled it while this one waited for the lock.
        entries = _read_index()
        if entries is not None:
            return entries
        if LIBRARY.is_dir() and _library_files(first_only=True):
            return _rebuild_index()
        return _migrate()


def _write_back(entries):
    """Keep what the switches did to the playing profile in its own entry."""
    current = load_profile(PROFILE)
    if current is None:
        return
    identifier = current.get("library_id")
    if isinstance(identifier, str) and any(entry["id"] == identifier for entry in entries):
        _store_entry(current)
        for entry in entries:
            if entry["id"] == identifier:
                entry["summary"] = _entry_summary(current)


def _prune(entries, playing):
    """Drop unpinned calibrations beyond the most recently played: LIBRARY_KEEP
    of one's own, LIBRARY_SHARED_KEEP of those loaded from the registry."""
    kept, counted = [], {"own": 0, "shared": 0}
    for entry in sorted(entries, key=lambda item: item["played_at"], reverse=True):
        if not entry["pinned"]:
            kind = "shared" if entry["source"] == "shared" else "own"
            counted[kind] += 1
            limit = LIBRARY_SHARED_KEEP if kind == "shared" else LIBRARY_KEEP
            if counted[kind] > limit and entry["id"] != playing:
                try:
                    _entry_file(entry["id"]).unlink()
                except OSError:
                    pass
                continue
        kept.append(entry)
    return kept


def library_add(profile):
    """Add a profile as the one that plays now, keeping what played before."""
    entries = library_entries()
    _write_back(entries)
    identifier = profile_identity(profile)
    existing = next((entry for entry in entries if entry["id"] == identifier), None)
    now = _now()
    profile["library_played_at"] = now
    _store_entry(profile)
    entry = _entry_for(profile, played_at=now,
                       pinned=bool(existing and existing["pinned"]),
                       added_at=existing["added_at"] if existing else now)
    entries = [entry] + [item for item in entries if item["id"] != identifier]
    return _write_index(_prune(entries, identifier))


def _library_entry(entries, identifier):
    _entry_file(identifier)
    entry = next((item for item in entries if item["id"] == identifier), None)
    if entry is None:
        raise SystemExit("That calibration is not in the list any more.")
    return entry


def library_play(identifier):
    """Play a calibration from the list: live, or with a restart when the speaker or the graph changed."""
    entries = library_entries()
    entry = _library_entry(entries, identifier)
    profile = load_profile(_entry_file(identifier))
    if profile is None:
        raise SystemExit("That calibration cannot be read; delete it from the list.")
    if graph_kind() == "vendor-trial":
        raise SystemExit("The exported tuning is playing through Omarchy's installer; "
                         "go back to the calibration first.")
    current = load_profile(PROFILE) or {}
    if current.get("library_id") == identifier:
        return {**status_payload(), "method": "live", "message": "That calibration is already playing."}
    require_limiter()
    _write_back(entries)
    # Deep bass and the loudness compensation are this machine's switches,
    # not the calibration's: they stay as they are.
    for key, default in (("deep_bass", DEEP_BASS_DEFAULT),
                         ("loudness_compensation", LOUDNESS_COMPENSATION_DEFAULT)):
        profile[key] = current.get(key, profile.get(key, default))
    profile["library_id"] = identifier
    # Written down first, as an install is: if the restart below fails, the
    # graph on disk, PROFILE and the list still agree on what plays.
    now = _now()
    profile["library_played_at"] = now
    write_atomic(PROFILE, json.dumps(profile, indent=2) + "\n")
    _store_entry(profile)
    entry["played_at"] = now
    entry["summary"] = _entry_summary(profile)
    _write_index(_prune([entry] + [item for item in entries if item is not entry], identifier))
    method = activate_profile(profile)
    if needs_volume_tracker(profile):
        start_loudness_tracker()
    else:
        idle_loudness_tracker()
    if entry["source"] == "measured":
        # The microphone comparison follows the calibration that plays.
        try:
            archive_measurement(profile)
        except Exception:        # a chart is never a reason to fail a switch
            pass
    label = entry["summary"].get("name") or entry["summary"].get("label") or "the calibration"
    return {**status_payload(), "method": method,
            "message": f"Playing {label}" + SWITCH_WORDS.get(method, " · tuning restarted")}


def library_pin(identifier, pinned):
    entries = library_entries()
    entry = _library_entry(entries, identifier)
    if pinned and not entry["pinned"] and sum(item["pinned"] for item in entries) >= LIBRARY_PINNED_MAX:
        raise SystemExit(f"{LIBRARY_PINNED_MAX} calibrations are pinned already; unpin one first.")
    entry["pinned"] = bool(pinned)
    _write_index(entries)
    if pinned:
        message = "Pinned: kept until you unpin it"
    elif entry["source"] == "shared":
        message = f"Unpinned: kept while it is among the last {LIBRARY_SHARED_KEEP} loaded from the registry"
    else:
        message = f"Unpinned: kept while it is among your last {LIBRARY_KEEP} played"
    return {**status_payload(), "message": message}


def library_delete(identifier):
    entries = library_entries()
    _library_entry(entries, identifier)
    if (load_profile(PROFILE) or {}).get("library_id") == identifier:
        raise SystemExit("That calibration is playing; play another one before deleting it.")
    try:
        _entry_file(identifier).unlink()
    except OSError:
        pass
    _write_index([entry for entry in entries if entry["id"] != identifier])
    return {**status_payload(), "message": "Deleted from the list"}


def library_status(profile):
    """The list as the panel draws it: short labels only, every string cleaned.

    At most LIBRARY_ROWS_LIMIT rows, in the list's order; when there are more,
    the playing one and the pinned ones are among them before any other.
    """
    try:
        entries = library_entries()
    except (OSError, SystemExit):
        return []
    playing = (profile or {}).get("library_id")
    if len(entries) > LIBRARY_ROWS_LIMIT:
        def rank(entry):
            return 0 if entry["id"] == playing else 1 if entry["pinned"] else 2
        shown = {entry["id"] for entry in sorted(entries, key=rank)[:LIBRARY_ROWS_LIMIT]}
        entries = [entry for entry in entries if entry["id"] in shown]
    rows = []
    for entry in entries:
        summary = _entry_summary(profile) if entry["id"] == playing else entry["summary"]
        rows.append({
            "id": entry["id"], "source": entry["source"], "pinned": entry["pinned"],
            "playing": entry["id"] == playing, "registry": entry["registry"],
            "played_at": short_label(entry["played_at"], 40),
            "created_at": short_label(summary.get("created_at"), 40),
            "label": short_label(summary.get("label"), 200),
            "name": short_label(summary.get("name")),
            "speaker": short_label(summary.get("speaker")),
            "microphone_kind": summary.get("microphone_kind") if summary.get("microphone_kind") in ("internal", "external") else None,
        })
    return rows


_STATE_LOCK_HELD = False


@contextlib.contextmanager
def state_lock(wait_seconds=0.0):
    """Hold the one lock that every change takes, or say that one is running.

    ``wait_seconds`` lets a short holder finish first: the volume tracker takes
    the lock for the fraction of a second that a ramp lasts.
    """
    global _STATE_LOCK_HELD
    if _STATE_LOCK_HELD:
        yield
        return
    secure_directory(DATA)
    descriptor = os.open(STATE_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        # Checked on the descriptor that is locked: a FIFO, a file of another
        # user or a second name for some other file is not this lock.
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise SystemExit("The calibrator's lock file is not a plain file of its own; "
                             f"remove {STATE_LOCK} and try again.")
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SystemExit(
                        "Another change to the calibration is running; try again when it has finished.")
            time.sleep(0.01)
        _STATE_LOCK_HELD = True
        try:
            yield
        finally:
            _STATE_LOCK_HELD = False
    finally:
        os.close(descriptor)


def analyze_recording(
    recording, channel, schedule, measurement_spec, *, internal_mic, calibration,
    full_response=False,
):
    load_dsp()
    # A short direct-sound gate truncates Asahi's FIR speaker response. Retain
    # that response in both the calibration and its verification measurement.
    gate_options = {"gate_cycles": None} if full_response else {}
    captures = read_pcm16_wave_channels(recording, measurement_spec.rate)
    recorded_channels = captures.shape[1]
    if channel == "all":
        if not internal_mic:
            raise ValueError("All-channel mode is reserved for built-in microphone arrays.")
        input_channels = list(range(recorded_channels))
        measurements = [
            analyse_capture(
                captures[:, input_channel],
                schedule,
                measurement_spec,
                record_lead_seconds=RECORD_LEAD_SECONDS,
                internal_mic=True,
                calibration=None,
                **gate_options,
            )
            for input_channel in input_channels
        ]
        measurement = combine_microphone_measurements(measurements, input_channels)
    else:
        if channel < 0 or channel >= recorded_channels:
            raise ValueError(
                f"Microphone has {recorded_channels} channel(s), not channel {channel + 1}."
            )
        measurement = analyse_capture(
            captures[:, channel],
            schedule,
            measurement_spec,
            record_lead_seconds=RECORD_LEAD_SECONDS,
            internal_mic=internal_mic,
            calibration=calibration,
            **gate_options,
        )
        for curve in measurement.get("validation_curves", []):
            curve["input_channel"] = channel
    measurement["microphone_channels"] = recorded_channels
    measurement["microphone_channel"] = channel
    return measurement


def default_sweep_level(sink_name):
    """Built-in speakers get a louder sweep than external outputs."""
    if is_internal_speaker(sink_name):
        return INTERNAL_SPEAKER_LEVEL_DBFS
    return EXTERNAL_SPEAKER_LEVEL_DBFS


def die_with_parent():
    """Have the kernel end this child when the helper dies without cleaning up.

    Runs in the child between fork and exec. The panel ends a cancelled run with
    SIGTERM and, two seconds later, SIGKILL; nothing in this process runs after
    the latter, so the recorder's parent-death signal is the last line.
    """
    try:
        import ctypes
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM, 0, 0, 0)
    except (OSError, AttributeError):
        pass


# WirePlumber remembers a volume per application and applies it to every new
# stream, so a pw-play that was once turned up plays each sweep too loud: seen
# as +4.6 dB, enough to push a check into the limiter.  A measurement plays and
# records at the level it asks for, whatever is remembered.
PLAIN_STREAM = ("-P", "{ state.restore-props = false }")
PLAIN_MONITOR_STREAM = ("-P", "{ stream.capture.sink = true state.restore-props = false }")
# What is played goes to the output it is aimed at, or nowhere.  Left to the
# session manager, a sweep aimed at the default output follows the default
# when that changes, to headphones that connect meanwhile, and one whose
# output is not there, or goes away while it plays, is sent to the default:
# where plugging in headphones takes the speaker output away, into them.
# All three are needed.  dont-fallback alone ends every sweep aimed at the
# default output: the session manager notes that such a stream follows the
# default, and then no longer finds the output the stream names.  dont-move
# has that note ignored, dont-reconnect keeps it from being written.
PINNED_STREAM = ("-P", "{ state.restore-props = false node.dont-fallback = true"
                       " node.dont-move = true node.dont-reconnect = true }")


def stop_recorder(recorder):
    """Stop pw-record and make sure it is gone; a stray one keeps the microphone."""
    if recorder.poll() is None:
        recorder.send_signal(signal.SIGINT)
    try:
        recorder.wait(timeout=5)
    except subprocess.TimeoutExpired:
        recorder.kill()
        recorder.wait(timeout=5)


# On top of the length of what is played: pw-play connects, plays and drains.
PLAY_MARGIN_SECONDS = 20.0


# Nothing this helper plays lasts longer; a header can claim any length.
PROGRAM_SECONDS_LIMIT = 600.0


def program_seconds(program):
    """How long a recording lasts, or a generous guess when it cannot be read.

    Asked of a plain file only, opened without waiting: by now the microphone
    is recording, and a pipe put in the file's place would hold that forever.
    """
    import wave

    try:
        descriptor = os.open(program, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as raw:
            if not stat.S_ISREG(os.fstat(raw.fileno()).st_mode):
                return 120.0
            with contextlib.closing(wave.open(raw)) as audio:
                seconds = audio.getnframes() / float(audio.getframerate())
    except (OSError, EOFError, ValueError, ZeroDivisionError, wave.Error):
        return 120.0
    return min(max(seconds, 0.0), PROGRAM_SECONDS_LIMIT)


def record_while_playing(
    sink_name, mic_name, channels, program, recording, lead_seconds, tail_seconds, *, level_sink=None
):
    """Record the microphone while a program plays on the selected sink."""
    command = [
        "pw-record", *PLAIN_STREAM, f"--target={mic_name}", f"--rate={RATE}",
        f"--channels={channels}", "--format=s16"]
    if mic_name == ASAHI_RAW_MICROPHONES:
        # PipeWire otherwise chooses FL,FR,LFE for a three-channel recording.
        command.append("--channel-map=" + ",".join(f"AUX{i}" for i in range(channels)))
    # pw-record announces the file it writes; on the helper's error stream that
    # line ended up in front of every failure message the panel shows.
    recorder = subprocess.Popen(command + [str(recording)], preexec_fn=die_with_parent,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    try:
        time.sleep(lead_seconds)
        # The jack can take over between probes or before the full sweep.
        # A verification plays through the filter, so check the output behind it.
        try:
            sinks = pactl_json("sinks")
        except (subprocess.CalledProcessError, ValueError, OSError):
            sinks = []
        heard = next((sink for sink in sinks if sink.get("name") == (level_sink or sink_name)), None)
        if heard is None:
            # Gone, or the sound server did not answer: played now, the sound
            # goes wherever the sound server sends it, which may be headphones.
            raise ValueError("The speaker output could not be checked right before playing. "
                             "Check that the speakers are selected and measure again.")
        refuse_headphone_port(heard)
        try:
            run(["pw-play", *PINNED_STREAM, f"--target={sink_name}", str(program)],
                timeout=program_seconds(program) + PLAY_MARGIN_SECONDS)
        except subprocess.CalledProcessError as error:
            raise ValueError("The sweep did not play to the end on the speaker output. "
                             "Check that the speakers are selected and measure again.") from error
        time.sleep(tail_seconds)
    finally:
        stop_recorder(recorder)


def playing_applications():
    """Names of applications with an unpaused playback stream right now."""
    names = []
    try:
        streams = pactl_json("sink-inputs")
    except (subprocess.CalledProcessError, ValueError, OSError):
        return names
    for stream in streams:
        if stream.get("corked") or stream.get("mute"):
            continue
        properties = stream.get("properties", {})
        name = properties.get("application.name") or properties.get("media.name")
        if name and name not in ("pw-play", "pw-record", "(null)") and name not in names:
            names.append(name)
    return names


# Laptops with a digital microphone array run it through a pipeline inside the
# sound firmware: compression, automatic gain, noise suppression.  PipeWire
# only ever sees what comes out of it, and recording from the ALSA device
# directly reads the same point, so the mixer switches the firmware exposes
# are the only handle there is.  These words in a capture switch's name mark
# processing that changes with the signal, which a sweep cannot measure through.
MIC_PROCESSING_PATTERN = re.compile(
    r"\b(?:drc|agc|ns|aec)\b|auto(?:matic)?[ _-]?gain|dynamic range|"
    r"noise[ _-]?(?:suppress|reduc|cancel|gate)|echo[ _-]?(?:cancel|suppress)|"
    r"(?:mic|capture|input).*compress", re.IGNORECASE
)
MIC_PROCESSING_NOT_CAPTURE = re.compile(r"playback|speaker|headphone|hdmi", re.IGNORECASE)
MIC_PROCESSING_STATE = DATA / "microphone-processing-restore.json"
# A few switches of one sound card, each with its name and values.
MIC_PROCESSING_RECORD_BYTES = 16384
# A control's name as the mixer lists it: one short line.  A quote would end
# the name inside the identifier amixer is given and start another field of
# it, such as the number of a different control.
MIXER_NAME = re.compile(r"[^'\x00-\x1f\x7f]{1,64}")
MIXER_CARD = re.compile(r"[0-9]{1,3}")
MIXER_VALUES = re.compile(r"(?:on|off)(?:,(?:on|off)){0,15}")


def restorable_switch(card, name, values):
    """Whether this is a switch as the record of switches to put back may hold it.

    Asked before one is turned off as well as when the record is read: a
    switch that the record could not give back stays as it is.
    """
    return (isinstance(name, str) and bool(MIXER_NAME.fullmatch(name))
            and bool(MIC_PROCESSING_PATTERN.search(name)) and not MIC_PROCESSING_NOT_CAPTURE.search(name)
            and name.lower().endswith("switch")
            and isinstance(values, str) and bool(MIXER_VALUES.fullmatch(values))
            and bool(MIXER_CARD.fullmatch(str(card))))


def source_alsa_card(mic_name):
    """The ALSA card number behind a PipeWire source, or None."""
    try:
        sources = pactl_json("sources")
    except (subprocess.CalledProcessError, ValueError, OSError):
        return None
    for item in sources:
        if item.get("name") == mic_name:
            card = str(item.get("properties", {}).get("alsa.card", "")).strip()
            return card if card.isdigit() else None
    return None


def mixer_switch_values(card, name):
    """A boolean mixer control's values as amixer prints them ("on,on"), or None."""
    if not MIXER_NAME.fullmatch(name):
        return None
    try:
        shown = run(["amixer", "-c", card, "cget", f"name='{name}'"],
                    check=False, capture=True)
    except OSError:
        return None
    if shown.returncode != 0 or "type=BOOLEAN" not in shown.stdout:
        return None
    found = re.search(r"^\s*: values=([a-z,]+)\s*$", shown.stdout, re.MULTILINE)
    return found.group(1) if found else None


def microphone_processing_switches(mic_name):
    """Signal-dependent processing switches on this microphone's sound card.

    Every failure is an empty list: a machine without amixer, a microphone that
    is not an ALSA device and a card without such switches all look the same.
    """
    card = source_alsa_card(mic_name)
    if card is None:
        return []
    try:
        listing = run(["amixer", "-c", card, "controls"], check=False, capture=True)
    except OSError:
        return []
    if listing.returncode != 0:
        return []
    switches = []
    for name in re.findall(r"name='([^']+)'", listing.stdout):
        if not name.lower().endswith("switch"):
            continue
        if not MIC_PROCESSING_PATTERN.search(name) or MIC_PROCESSING_NOT_CAPTURE.search(name):
            continue
        values = mixer_switch_values(card, name)
        if values is None:
            continue
        switches.append({"card": card, "name": name, "values": values,
                         "on": "on" in values.split(",")})
    return switches


def set_mixer_switch(card, name, values):
    try:
        done = run(["amixer", "-c", str(card), "cset", f"name='{name}'", values],
                   check=False, capture=True)
    except OSError:
        return False
    return done.returncode == 0


def process_is_alive(pid):
    """Whether the run that wrote a record is still there.

    Only for a number that names one process.  Zero and the negative ones name
    groups, and with the first process they are always there: a record that
    held one would belong to a run that never ends, and never be put right.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except (OSError, OverflowError):
        return False
    return True


def restore_microphone_processing(*, own=False):
    """Put back the switches a bypassed measurement turned off.

    The record is written before anything is switched, so a run that was killed
    outright is repaired by the next start of this helper.  A record whose run
    is still alive belongs to that run.
    """
    try:
        state = parse_json(read_text_bounded(MIC_PROCESSING_STATE, MIC_PROCESSING_RECORD_BYTES) or "{}")
    except (OSError, ValueError):
        return []
    if not isinstance(state, dict) or not state or (not own and process_is_alive(state.get("pid"))):
        return []
    switches = state.get("switches")
    if not isinstance(switches, list) or not switches:
        return []
    mic = state.get("microphone")
    card = source_alsa_card(mic) if mic else None
    restored = []
    for item in switches:
        if not isinstance(item, dict):
            continue
        name, values = item.get("name"), item.get("values")
        # Held to what this helper writes, the name first: only a name the
        # mixer could have listed is looked at any further, or given to amixer.
        if not restorable_switch(item.get("card"), name, values):
            continue
        # Card numbers can be reassigned after unplugging a USB microphone.
        if mic and card is None:
            continue
        if set_mixer_switch(card or str(item["card"]), name, values):
            restored.append(item.get("name"))
    if len(restored) < len(switches):
        if own:
            raise ValueError("Some input processing switches could not be restored. Reconnect the mic and reopen the panel.")
        return restored
    try:
        MIC_PROCESSING_STATE.unlink()
    except OSError:
        pass
    return restored


@contextlib.contextmanager
def microphone_processing_bypassed(mic_name):
    """Turn this microphone's processing switches off for the body, then back."""
    switches = [item for item in microphone_processing_switches(mic_name) if item["on"]]
    if not switches:
        yield []
        return
    if MIC_PROCESSING_STATE.exists():
        raise ValueError("A previous microphone still needs its settings restored. Reconnect it and reopen the panel.")
    record = json.dumps({"pid": os.getpid(), "microphone": mic_name, "switches": switches})
    if (len(record.encode()) > MIC_PROCESSING_RECORD_BYTES
            or not all(restorable_switch(item["card"], item["name"], item["values"]) for item in switches)):
        # Turned off now, the record could not put it back.
        raise ValueError("Microphone processing is still active. Disable automatic gain or noise suppression and retry.")
    MIC_PROCESSING_STATE.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(MIC_PROCESSING_STATE, record)
    try:
        turned_off = [
            item for item in switches
            if set_mixer_switch(item["card"], item["name"],
                                ",".join("off" for _ in item["values"].split(",")))
        ]
        if len(turned_off) != len(switches):
            raise ValueError("Microphone processing is still active. Disable automatic gain or noise suppression and retry.")
        measurement_progress("Temporarily disabled microphone processing · checking levels…")
        # The firmware pipeline takes a moment to settle on the new setting.
        time.sleep(0.3)
        yield turned_off
    finally:
        restore_microphone_processing(own=True)


def microphone_linearity(sink_name, mic_name, channel, bypass=False):
    """Run only the level probes and report how linear the capture path is.

    A diagnostic for a machine whose microphone may be processed: a few quiet
    chirps, no sweeps, nothing installed.  With ``bypass`` the probes run a
    second time with the processing switches off, and the switches are put back.
    """
    sink = next((item for item in physical_sinks() if item["name"] == sink_name), None)
    mic = next((item for item in microphones() if item["name"] == mic_name), None)
    if sink is None or mic is None:
        raise SystemExit("The selected speaker or microphone is no longer available.")
    channels = channel_count(mic)
    channel = parse_channel_selection(channel)

    def measure():
        try:
            with speakers_at_base([sink_name]):
                search = find_measurement_level(sink_name, mic_name, channel, channels)
        except ValueError as error:
            return {"error": str(error)}
        warnings, guidance = level_search_advice(search)
        return {
            "status": search["status"],
            "selected_level_dbfs": search["selected_level_dbfs"],
            "linearity": search.get("linearity"),
            "probes": [
                {key: item.get(key) for key in (
                    "level_dbfs", "loud_rms_dbfs", "peak_dbfs", "noise_dbfs",
                    "prominence_db", "background_rms_dbfs", "clipped_samples")}
                for item in search["attempts"] + (
                    [search["linearity_probe"]] if search.get("linearity_probe") else [])
            ],
            "warnings": warnings,
            "guidance": guidance,
        }

    report = {
        "speaker": sink_name,
        "microphone": mic_name,
        "switches": microphone_processing_switches(mic_name),
        "as_configured": measure(),
        "bypassed": None,
    }
    if bypass:
        with microphone_processing_bypassed(mic_name) as turned_off:
            report["bypassed"] = dict(
                measure(), switched_off=[item["name"] for item in turned_off]
            ) if turned_off else {"skipped": "No processing switch is on for this microphone."}
        report["switches_after"] = microphone_processing_switches(mic_name)
    return report


class NoSignal(ValueError):
    """The microphone heard nothing of the probe, even at the loudest level.

    The one measurement failure that another microphone can cure, so it has a
    type of its own instead of being recognised by its wording.
    """


# A built-in microphone is often left at full input gain: on the machine this
# was found on, +36 dB of boost and +6 dB of capture gain.  At that setting
# the preamplifier's own hiss and the rumble below the measured band sit above
# the background gate in a quiet room, and the quietest probe clips.  Setting
# levels is this search's job, the microphone's as much as the speakers', so
# when the search stops for a reason that points at a hot microphone, the
# input level comes down a step and the search runs again.  PipeWire maps the
# source volume onto the codec's boost and capture controls where it has them.
MIC_GAIN_STEP_DB = 12
MIC_GAIN_STEPS = 3
MIC_GAIN_RAISE_MINIMUM_DB = 3
# How close to its aim the input gain is set.  What is left over, the sweep
# level makes up for, so this is also how far apart two measurements of the
# same machine can end up in how loud they play: a sweep 3 dB louder measured
# 3.6 dB more bass distortion on a Slimbook and halved its bass lift.
MIC_GAIN_AIM_TOLERANCE_DB = 1.5
# Aimed this far under the search's own target, so that what the tolerance
# leaves never asks the sweep to play quieter than usual: the search then
# takes the usual level itself.
MIC_GAIN_AIM_UNDER_DB = 1.0
# Probes spent on it at most; the level search takes it from wherever that is.
MIC_GAIN_AIM_PROBES = 6
# A peak that moves by less than this share of a gain step, twice in a row,
# is not the microphone's to move: its control does nothing.  Once is a knock
# or a key in the earlier probe, which made it read louder than it was.
MIC_GAIN_FOLLOWS_MINIMUM = 0.25
# How often the gain is raised again after a level search that ended with the
# speakers playing louder than usual.
MIC_GAIN_AFTER_SEARCH_STEPS = 2
MIC_GAIN_STATE = DATA / "microphone-volume-restore.json"
# A device pulled out during a measurement comes back at the level the
# measurement left it at, which for speakers is their loudest.  What could not
# be given back is written here, by device, and given back when the device is
# there at a later start of the helper; after a week it is forgotten.
OWED_VOLUME_STATE = DATA / "volume-restore-owed.json"
OWED_VOLUME_SECONDS = 7 * 86400
OWED_VOLUME_COMMANDS = {"sinks": "set-sink-volume", "sources": "set-source-volume"}


def owed_volumes():
    """Levels still to give back, read with the suspicion every record here is read with."""
    try:
        state = json.loads(read_text_bounded(OWED_VOLUME_STATE, 16384, missing_ok=True) or "null")
    except (OSError, ValueError, RecursionError):
        state = None
    owed = {}
    for kind in OWED_VOLUME_COMMANDS:
        entries = state.get(kind) if isinstance(state, dict) else None
        for name, entry in (entries.items() if isinstance(entries, dict) else ()):
            values = entry.get("values") if isinstance(entry, dict) else None
            since = entry.get("since") if isinstance(entry, dict) else None
            left = entry.get("left") if isinstance(entry, dict) else None
            # The bounds come first: no sum is taken of a number that is not a time.
            if (isinstance(name, str) and SINK_NAME_PATTERN.fullmatch(name) and _raw_volumes(values)
                    and (kind == "sinks" or all(value > 0 for value in values))
                    and isinstance(since, (int, float)) and not isinstance(since, bool)
                    and 0 < since < 1e11 and 0 <= time.time() - since < OWED_VOLUME_SECONDS):
                owed.setdefault(kind, {})[name] = {"values": values, "since": since}
                if _raw_volumes([left]) and left > 0:
                    owed[kind][name]["left"] = left
    return owed


def write_owed_volumes(owed):
    if any(owed.values()):
        secure_directory(DATA)
        write_atomic(OWED_VOLUME_STATE, json.dumps(owed) + "\n")
    else:
        with contextlib.suppress(OSError):
            OWED_VOLUME_STATE.unlink()


# The record is held for a read and a write, which take a few milliseconds.
OWED_LOCK_SECONDS = 2.0


@contextlib.contextmanager
def owed_volumes_locked():
    """One helper at a time reads the record and writes it back.

    A status poll that gives one device its volume back would otherwise write
    its older view over what a measurement, ending at that moment, added.
    Held for the read and the write only, never while the sound server is asked.
    """
    descriptor, held = None, False
    with contextlib.suppress(OSError):
        secure_directory(DATA)
        descriptor = os.open(DATA, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        # Not waited for without end: whoever keeps it must not stop every
        # start of the helper.  Without it this goes on as it does when the
        # folder cannot be opened, and says so: a level newly owed is written
        # down all the same, an older view of the record is not written back.
        deadline = time.monotonic() + OWED_LOCK_SECONDS
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
    try:
        yield held
    finally:
        if descriptor is not None:
            os.close(descriptor)


def owe_volume(kind, name, values, left=None):
    """Write down a level that could not be given back, and where the measurement left the device."""
    with owed_volumes_locked():
        owed = owed_volumes()
        owed.setdefault(kind, {})[name] = {"values": list(values), "since": time.time(),
                                           **({"left": left} if left else {})}
        write_owed_volumes(owed)


def restore_owed_volumes():
    """Give back the level of a device that was not there when its measurement ended."""
    settled = []
    for kind, entries in owed_volumes().items():
        try:
            listed = pactl_json(kind)
        except (subprocess.CalledProcessError, ValueError, OSError):
            continue
        for name, entry in entries.items():
            current = sink_volume_values(listed, name)
            if current is None:
                continue                                    # still out
            # Where the measurement left it: speakers at their base.  Found
            # anywhere else, it was turned by hand since, and that is newer.
            left, step = (sink_base_volume(listed, name), VOLUME_STEP_DB) if kind == "sinks" \
                else (entry.get("left"), MIC_GAIN_RAISE_MINIMUM_DB)
            if left is None or volume_near(current, left, step):
                if run(["pactl", OWED_VOLUME_COMMANDS[kind], name, *map(str, entry["values"])],
                       check=False, capture=True).returncode != 0:
                    continue                                # not just now: still owed
            settled.append((kind, name, entry["since"]))
    with owed_volumes_locked() as held:
        if not held:
            # Still written down, and looked at again by the next status.
            return
        owed = owed_volumes()
        for kind, name, since in settled:
            if owed.get(kind, {}).get(name, {}).get("since") == since:
                del owed[kind][name]
        if settled or not any(owed.values()):
            # Not rewritten while nothing changed.
            write_owed_volumes({kind: entries for kind, entries in owed.items() if entries})
HOT_MICROPHONE_STATUSES = ("background-too-loud", "clipping-at-minimum-level", "limited-by-minimum-level")
# Lowered for a loud background, the room still has to prove it was the
# microphone: the probe must then stand this far above what is left.
MIC_GAIN_MINIMUM_PROMINENCE_DB = 12.0
# After a step down, a loudest sweep that peaks at least here is simply a good level.
MIC_GAIN_GOOD_PEAK_DBFS = -18.0


def source_volume_values(mic_name):
    """The source's per-channel volume as PipeWire's raw integers, or None."""
    try:
        sources = pactl_json("sources")
    except (subprocess.CalledProcessError, ValueError, OSError):
        return None
    for item in sources:
        if item.get("name") != mic_name:
            continue
        volume = item.get("volume")
        if not isinstance(volume, dict):
            return None
        values = [entry.get("value") for entry in volume.values() if isinstance(entry, dict)]
        if values and all(isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 262144
                          for value in values):
            return values
    return None


def device_base_volume(items, name):
    """The volume at which this device's hardware adds no gain, as a raw integer.

    PipeWire calls the top of a device's range 100% and 0 dB, whatever
    amplification that is: +16 dB on one USB microphone, +42 dB on a laptop's
    own.  Its base volume is where the hardware itself stands at 0 dB, which
    is the same starting point on every machine.  Without one, 100% is all
    there is.
    """
    item = next((item for item in items if item.get("name") == name), None) or {}
    base = item.get("base_volume")
    value = base.get("value") if isinstance(base, dict) else None
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value < BASE_VOLUME:
        return value
    return BASE_VOLUME


def source_listed(mic_name):
    """False only when the sound server answers and does not have this source."""
    try:
        return any(item.get("name") == mic_name for item in pactl_json("sources"))
    except (subprocess.CalledProcessError, ValueError, OSError):
        return True


def source_base_volume(mic_name):
    try:
        return device_base_volume(pactl_json("sources"), mic_name)
    except (subprocess.CalledProcessError, ValueError, OSError):
        return BASE_VOLUME


def volume_near(values, wanted, decibels):
    """Whether a device stands at a volume, give or take the step its hardware can make."""
    return bool(values) and all(
        value > 0 and abs(60.0 * math.log10(value / wanted)) <= decibels for value in values)


def restore_microphone_volume(*, own=False, left=None):
    """Put a microphone's input level back after a measurement changed it.

    The record is written before the level is touched, so a run that was
    killed outright is repaired when this helper next starts.  A record whose
    run is still alive belongs to that run.
    """
    try:
        state = json.loads(read_text_bounded(MIC_GAIN_STATE, 4096, missing_ok=True) or "null")
    except (OSError, ValueError, RecursionError):
        state = None
    if not isinstance(state, dict):
        return False
    if not own and process_is_alive(state.get("pid")):
        return False
    name, values = state.get("microphone"), state.get("values")
    done = False
    if (isinstance(name, str) and SINK_NAME_PATTERN.fullmatch(name) and isinstance(values, list) and values
            and all(isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 262144
                    for value in values)):
        done = run(["pactl", "set-source-volume", name] + [str(value) for value in values],
                   check=False, capture=True).returncode == 0
        if not done:
            owe_volume("sources", name, values, left)
    try:
        MIC_GAIN_STATE.unlink()
    except OSError:
        pass
    return done


class MicrophoneGain:
    """The measuring microphone's input level for the length of one measurement."""

    def __init__(self, mic_name):
        self.mic_name = mic_name
        self.lowered_db = 0
        self.raised_db = 0
        self.headroom_db = 0
        self._base = BASE_VOLUME
        self._channels = 0
        self.reasons = []
        self._recorded = False
        self.present_at_start = False

    def _remember(self, values):
        if not values or not SINK_NAME_PATTERN.fullmatch(str(self.mic_name)):
            return False
        secure_directory(DATA)
        write_atomic(MIC_GAIN_STATE, json.dumps(
            {"pid": os.getpid(), "microphone": self.mic_name, "values": values}) + "\n")
        self._recorded = True
        return True

    @property
    def gain_db(self):
        """What the input adds to its hardware's own 0 dB."""
        return self.raised_db - self.lowered_db

    def start_from_base(self):
        """Start every measurement with the hardware at 0 dB, whatever the input was left at.

        The gain is then set for this microphone, so the result does not
        depend on where the last run or the user left it.
        """
        values = source_volume_values(self.mic_name)
        if not values:
            return
        self.present_at_start = True
        self._base = source_base_volume(self.mic_name)
        self._channels = len(values)
        self.headroom_db = int(60.0 * math.log10(BASE_VOLUME / self._base) + 0.01)
        if all(value == self._base for value in values):
            return
        if not self._remember(values):
            return
        run(["pactl", "set-source-volume", self.mic_name, *(str(self._base) for _ in values)],
            check=False, capture=True)
        time.sleep(0.4)
        if not volume_near(source_volume_values(self.mic_name), self._base, MIC_GAIN_RAISE_MINIMUM_DB):
            # A level that cannot be moved is always the same one, which is
            # what the base is for.  The speakers then do all the adjusting.
            self.headroom_db = 0

    def raise_by(self, decibels):
        """Add input gain, or take some of it back, between the base and the most this microphone has."""
        step = max(-self.raised_db, min(int(decibels), self.headroom_db - self.raised_db))
        if step == 0 or (not self._recorded and not self._remember(source_volume_values(self.mic_name))):
            return False
        total = self.raised_db + step
        value = BASE_VOLUME if total >= self.headroom_db else round(self._base * 10 ** (total / 60.0))
        if run(["pactl", "set-source-volume", self.mic_name, *([str(value)] * self._channels)],
               check=False, capture=True).returncode != 0:
            return False
        self.raised_db = total
        time.sleep(0.4)
        return True

    def lower(self, reason):
        """Take the input level down one step; False when it cannot or should not."""
        if self.lowered_db >= MIC_GAIN_STEP_DB * MIC_GAIN_STEPS:
            return False
        if not self._recorded and not self._remember(source_volume_values(self.mic_name)):
            return False
        lowered = run(["pactl", "set-source-volume", self.mic_name, f"-{MIC_GAIN_STEP_DB}dB"],
                      check=False, capture=True)
        if lowered.returncode != 0:
            return False
        self.lowered_db += MIC_GAIN_STEP_DB
        self.reasons.append(reason)
        # The codec's gain stage takes a moment to settle on the new step.
        time.sleep(0.4)
        return True

    def restore(self):
        if self._recorded:
            # Where this measurement leaves the input, should it be gone by now.
            left = min(BASE_VOLUME, round(self._base * 10 ** (self.gain_db / 60.0)))
            restore_microphone_volume(own=True, left=left)
            self._recorded = False


MICROPHONE_DISCONNECTED = "The microphone was disconnected during the measurement. Connect it and measure again."
SPEAKERS_DISCONNECTED = "The speakers were disconnected during the measurement. Connect them and measure again."


@contextlib.contextmanager
def microphone_gain_managed(mic_name):
    gain = MicrophoneGain(mic_name)
    try:
        gain.start_from_base()
        try:
            yield gain
        except ValueError:
            # What it recorded after that is silence, which reads as a dozen other faults.
            if gain.present_at_start and not source_listed(mic_name):
                raise ValueError(MICROPHONE_DISCONNECTED) from None
            raise
        if gain.present_at_start and not source_listed(mic_name):
            raise ValueError(MICROPHONE_DISCONNECTED)
    finally:
        gain.restore()


# PulseAudio's 100 percent: 0 dB, no gain and no attenuation in software.
BASE_VOLUME = 65536
SPEAKER_VOLUME_STATE = DATA / "speaker-volume-restore.json"


# What a volume control may be off by and still count as untouched.
VOLUME_STEP_DB = 1.0
# An output that amplifies above its own 0 dB starts there instead of at 100%.
# More than this is a table that cannot be right for a speaker.
SPEAKER_AMPLIFICATION_LIMIT_DB = 12.0


def sink_base_volume(items, name):
    """The speakers' own 0 dB, which is 100% unless the hardware goes above it."""
    return max(device_base_volume(items, name),
               round(BASE_VOLUME * 10 ** (-SPEAKER_AMPLIFICATION_LIMIT_DB / 60.0)))


def sink_volume_values(items, name):
    """The sink's per-channel volume as raw integers, or None."""
    item = next((item for item in items if item.get("name") == name), None)
    volume = (item or {}).get("volume")
    values = [entry.get("value") for entry in volume.values() if isinstance(entry, dict)] \
        if isinstance(volume, dict) else []
    return values if _raw_volumes(values) else None


def _raw_volumes(values):
    return bool(isinstance(values, list) and values and all(
        isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 262144 for value in values))


def set_sink_volume(name, values):
    return run(["pactl", "set-sink-volume", name, *map(str, values)],
               check=False, capture=True).returncode == 0


def restore_speaker_volume(*, own=False):
    """Put the speaker volumes back after a measurement, or after one that was killed."""
    try:
        state = json.loads(read_text_bounded(SPEAKER_VOLUME_STATE, 4096, missing_ok=True) or "null")
    except (OSError, ValueError, RecursionError):
        state = None
    if not isinstance(state, dict) or (not own and process_is_alive(state.get("pid"))):
        return False
    done = True
    try:
        sinks = pactl_json("sinks")
    except (subprocess.CalledProcessError, ValueError, OSError):
        sinks = []
    saved = state.get("sinks")
    for name, values in (saved.items() if isinstance(saved, dict) else ()):
        if not SINK_NAME_PATTERN.fullmatch(name) or not _raw_volumes(values):
            continue
        current = sink_volume_values(sinks, name)
        # Turned by hand in the meantime: that choice is newer than the record.
        if current is not None and not volume_near(current, sink_base_volume(sinks, name), VOLUME_STEP_DB):
            continue
        if not set_sink_volume(name, values):
            # Pulled out, or the sound server is not answering just now.
            done = False
            owe_volume("sinks", name, values)
    with contextlib.suppress(OSError):
        SPEAKER_VOLUME_STATE.unlink()
    return done


# The outputs this process is holding at their base right now.
_HELD_AT_BASE = set()


@contextlib.contextmanager
def speakers_at_base(sink_names):
    """Measure at 0 dB with the channels level, then give the user's volume back.

    A result measured at whatever the volume happened to be cannot be compared
    with the next one, nor with another machine's.  A muted output, or one at
    zero, is refused rather than opened up: that silence was asked for.
    """
    names = list(dict.fromkeys(name for name in sink_names if name))
    if _HELD_AT_BASE.issuperset(names):
        # A check wraps its own measurement.  The volume is the outer one's to
        # hold and to give back: set again on an output that lands a step off
        # its base, the inner one wrote its record over the user's own volume.
        yield
        return

    def standing():
        """The sinks as they are, and the volumes among them that are not at their base."""
        try:
            sinks = pactl_json("sinks")
        except (subprocess.CalledProcessError, ValueError, OSError):
            sinks = []
        changed = {}
        for name in names:
            item = next((item for item in sinks if item.get("name") == name), None)
            reason = silenced_reason(item)
            if reason:
                raise DeviceSilenced(
                    f"The speaker output {short_label(label(item))} {reason} in the sound settings, "
                    "so nothing was played. Unmute it or raise its volume, then measure again.")
            values = sink_volume_values(sinks, checked_sink_name(name))
            if values is None:
                raise ValueError("Cannot read the speaker volume, so nothing was played. Check the output and retry.")
            if not volume_near(values, sink_base_volume(sinks, name), 0.1):
                changed[name] = values
        return sinks, changed

    sinks, changed = standing()
    if changed:
        # Before the volume goes up, not after it: music that is playing, or
        # headphones that are in, would get the full volume for as long as it
        # takes to notice them.  Whichever of the outputs is turned down, the
        # sound is heard at the real one.
        for name in names:
            refuse_headphone_port(next((item for item in sinks if item.get("name") == name), {}))
        load_dsp()
        refuse_playing_speakers([name for name in names if is_physical_sink(name)])
        # That took a second.  What was turned meanwhile is the user's own.
        sinks, changed = standing()

    def at_base():
        try:
            now = pactl_json("sinks")
        except (subprocess.CalledProcessError, ValueError, OSError):
            return False
        return all(volume_near(sink_volume_values(now, name), sink_base_volume(sinks, name), VOLUME_STEP_DB)
                   for name in names)

    def pulled_out():
        try:
            present = {item.get("name") for item in pactl_json("sinks")}
        except (subprocess.CalledProcessError, ValueError, OSError):
            return False
        return any(name not in present for name in names)

    held = set(names) - _HELD_AT_BASE
    try:
        if changed:
            secure_directory(DATA)
            write_atomic(SPEAKER_VOLUME_STATE, json.dumps({"pid": os.getpid(), "sinks": changed}) + "\n")
            measurement_progress("Setting the speakers to their base volume…")
            for name, values in changed.items():
                set_sink_volume(name, [sink_base_volume(sinks, name)] * len(values))
            time.sleep(0.3)
            if not at_base():
                raise ValueError("Could not set the speakers to their base volume. Check the output and retry.")
        _HELD_AT_BASE.update(held)
        try:
            yield
        except ValueError:
            # Whatever the measurement made of the silence, this is why.
            if pulled_out():
                raise ValueError(SPEAKERS_DISCONNECTED) from None
            raise
        if not at_base():
            if pulled_out():
                raise ValueError(SPEAKERS_DISCONNECTED)
            raise ValueError("The speaker volume changed during the measurement. Leave it alone and measure again.")
    finally:
        _HELD_AT_BASE.difference_update(held)
        if changed:
            restore_speaker_volume(own=True)


PLAYBACK_TOLERANCE_DB = 1.0


@contextlib.contextmanager
def playback_level_checked(sink_name, level_dbfs):
    """Test the volume with the probe itself: what arrives must be what was asked for.

    Reads the output's own monitor while the probe plays.  An application
    volume, a boost or another sound shows up here, before the long sweeps.
    When the monitor cannot be read, or a smart filter sits in front of the
    speakers and shapes the sound on purpose, there is nothing to compare.
    """
    recording = DATA / "playback-level-check.wav"
    try:
        sinks = pactl_json("sinks")
    except (subprocess.CalledProcessError, ValueError, OSError):
        sinks = []
    item = next((item for item in sinks if item.get("name") == sink_name), None)
    if item is None or channel_count(item) != 2 or str(item.get("index")) in linked_smart_filters(sinks):
        yield
        return
    try:
        monitor = subprocess.Popen([
            "pw-record", *PLAIN_MONITOR_STREAM, f"--target={checked_sink_name(sink_name)}",
            f"--rate={RATE}", "--channels=2", "--format=s16", str(recording)],
            preexec_fn=die_with_parent, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        yield
        return
    try:
        try:
            yield
        finally:
            stop_recorder(monitor)
        try:
            peak = float(np.max(np.abs(read_pcm16_wave_channels(recording, RATE))))
        except (OSError, ValueError, EOFError):
            return
    finally:
        with contextlib.suppress(OSError):
            recording.unlink()
    if peak <= 1e-4:
        return
    difference = 20.0 * math.log10(peak) - level_dbfs
    # Most monitors carry the sound before the output's own volume, some after
    # it.  Below 100%, at the 0 dB of speakers that amplify, either is right.
    standing = sink_volume_values(sinks, sink_name) or [BASE_VOLUME]
    own_volume = 60.0 * math.log10(max(1, min(standing)) / BASE_VOLUME)
    if min(abs(difference), abs(difference - own_volume)) > PLAYBACK_TOLERANCE_DB:
        difference = min(difference, difference - own_volume, key=abs)
        raise ValueError(
            f"The test sound reached the speakers {abs(difference):.1f} dB too "
            f"{'loud' if difference > 0 else 'quiet'}, so nothing was measured. "
            "Close other audio apps and measure again.")


def hot_microphone_reason(search, default_level):
    """Why this search's outcome points at too much microphone gain, or None."""
    status = search.get("status")
    if status in HOT_MICROPHONE_STATUSES:
        return status
    attempts = search.get("attempts") or []
    # It settled, but only by playing very quietly after clipping: the
    # microphone overloads long before the speakers are anywhere near their
    # level, and what little is played then stands barely above the noise.
    if (any(int(item.get("clipped_samples", 0)) > 0 for item in attempts)
            and float(search.get("selected_level_dbfs", 0.0)) <= default_level - 12.0):
        return "clipped-at-a-quiet-level"
    return None


# Whether the speakers are already playing something is not a guess to make
# from the microphone: their output can be read directly, as samples, and
# silence there is exact silence.  A list of open streams does not say it
# either, since a player that is paused without corking its stream, or a
# dictation tool that holds one open, looks the same as music.
SPEAKERS_PLAYING_LISTEN_SECONDS = 1.2
SPEAKERS_PLAYING_SETTLE_SECONDS = 0.3
SPEAKERS_PLAYING_THRESHOLD_DBFS = -70.0
SPEAKERS_PLAYING_BLOCK_SHARE = 0.2


class SpeakersPlaying(ValueError):
    """Sound is already coming out of the speakers; nothing was played."""


def speakers_output_levels(sink_name):
    """Block levels, in dBFS, of what the sink is playing right now, or None.

    Recorded from the sink's own monitor, so it is the mix of every stream
    after their volumes.  None when it cannot be read: the check then steps
    aside rather than blocking a measurement.
    """
    recording = DATA / "speaker-output-check.wav"
    try:
        recorder = subprocess.Popen([
            "pw-record", *PLAIN_MONITOR_STREAM, f"--target={checked_sink_name(sink_name)}",
            f"--rate={RATE}", "--channels=2", "--format=s16", str(recording)],
            preexec_fn=die_with_parent, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    try:
        time.sleep(SPEAKERS_PLAYING_LISTEN_SECONDS)
    finally:
        stop_recorder(recorder)
    try:
        captured = read_pcm16_wave_channels(recording, RATE)
    except (OSError, ValueError, EOFError):
        return None
    finally:
        try:
            recording.unlink()
        except OSError:
            pass
    import numpy as np
    block = int(0.05 * RATE)
    # The monitor's own start is not sound from any player.
    captured = captured[int(SPEAKERS_PLAYING_SETTLE_SECONDS * RATE):]
    usable = (captured.shape[0] // block) * block
    if usable < 4 * block:
        return None
    blocks = captured[:usable].reshape(-1, block, captured.shape[1])
    rms = np.sqrt(np.mean(blocks * blocks, axis=1)).max(axis=1)
    return [float(20.0 * np.log10(max(value, 1e-9))) for value in rms]


def refuse_playing_speakers(sink_names):
    """Stop before the first probe when the speakers are already playing something.

    Asked twice in a measurement that changes the volume: before the volume
    goes up, and again before the first probe.  An output whose monitor
    follows its volume hides quiet music at a low volume the first time, and
    music can start in between.
    """
    for name in dict.fromkeys(name for name in sink_names if name):
        levels = speakers_output_levels(name)
        if not levels:
            continue
        loud = [level for level in levels if level > SPEAKERS_PLAYING_THRESHOLD_DBFS]
        if len(loud) >= max(1, round(SPEAKERS_PLAYING_BLOCK_SHARE * len(levels))):
            playing = playing_applications()
            raise SpeakersPlaying(
                f"Sound is playing through the speakers (up to {max(loud):.0f} dBFS at their output), "
                "so nothing was measured. Pause it, then measure again."
                # Open is all that can be said of a stream: one that is paused
                # without being corked looks the same as one that plays.
                + (" Audio streams open right now: " + ", ".join(playing) + "." if playing else ""))


def measurement_progress(message):
    if "--progress" in sys.argv:
        print("progress " + message, file=sys.stderr, flush=True)


def find_measurement_level(sink_name, mic_name, channel, channels, level_sink=None, gain=None):
    """Probe the speaker/microphone pair and choose the sweep level."""
    refuse_silenced_devices([sink_name, level_sink], mic_name)
    load_dsp()
    # The real speakers, which is where every stream ends up whether it plays
    # to them directly or through the calibrated sink in front of them.
    refuse_playing_speakers([level_sink or sink_name])
    default_level = default_sweep_level(level_sink or sink_name)
    probe_program = DATA / "level-probe.wav"
    probe_recording = DATA / "level-probe-recording.wav"

    def run_probe(level_dbfs):
        spec = SweepSpec(level_dbfs=level_dbfs, **LEVEL_PROBE_SPEC)
        program, _ = build_measurement_signal(spec)
        write_pcm16_wave(probe_program, program, RATE)
        with playback_level_checked(sink_name, level_dbfs):
            record_while_playing(
                sink_name, mic_name, channels, probe_program, probe_recording,
                LEVEL_PROBE_LEAD_SECONDS, LEVEL_PROBE_TAIL_SECONDS, level_sink=level_sink,
            )
        captures = read_pcm16_wave_channels(probe_recording, RATE)
        if channel != "all":
            if channel < 0 or channel >= captures.shape[1]:
                raise ValueError(
                    f"Microphone has {captures.shape[1]} channel(s), not channel {channel + 1}."
                )
            captures = captures[:, [channel]]
        probe = analyse_level_probe(captures, RATE)
        measurement_progress(f"Setting microphone level · probe peak {probe['peak_dbfs']:.1f} dBFS")
        return probe

    # The last probe that set the microphone's gain is the search's first one.
    played = []

    def run_search():
        found = search_measurement_level(
            lambda level: played.pop() if played else run_probe(level),
            start_level_dbfs=default_level + LEVEL_SEARCH_START_OFFSET_DB,
            bounds=(
                default_level + LEVEL_SEARCH_BOUNDS_DB[0],
                default_level + LEVEL_SEARCH_BOUNDS_DB[1],
            ),
            attempts=LEVEL_SEARCH_ATTEMPTS,
            usual_level_dbfs=default_level,
        )
        found["default_level_dbfs"] = default_level
        return found

    start_level = default_level + LEVEL_SEARCH_START_OFFSET_DB
    if gain is not None:
        heard = raise_microphone_first(gain, run_probe, start_level)
        if heard is not None:
            played.append(heard)
    search = run_search()
    for _ in range(MIC_GAIN_AFTER_SEARCH_STEPS):
        # The speakers only play louder than usual for a microphone that has
        # no gain left.  One that has, and still ended up there, was read too
        # loud while its gain was set: somebody typing is enough.
        last = (search.get("attempts") or [{}])[-1]
        if (gain is None or not gain.headroom_db or search["status"] in LEVEL_SEARCH_ABORT_STATUSES
                or search["selected_level_dbfs"] - default_level < MIC_GAIN_AIM_TOLERANCE_DB
                or last.get("clipped_samples") or "peak_dbfs" not in last
                or search.get("target_peak_dbfs") is None):
            break
        # What the recording is short of at the usual level.
        short = (search["target_peak_dbfs"] - MIC_GAIN_AIM_UNDER_DB
                 - (last["peak_dbfs"] + default_level - last["level_dbfs"]))
        if short < MIC_GAIN_AIM_TOLERANCE_DB or not gain.raise_by(round(short)):
            break
        measurement_progress(f"Setting microphone gain · {gain.gain_db:+d} dB")
        search = run_search()
    first = search
    while gain is not None:
        reason = hot_microphone_reason(search, default_level)
        if reason is None or not gain.lower(reason):
            break
        search = run_search()
    if gain is not None and gain.headroom_db:
        search["microphone_gain_db"] = gain.gain_db
        search["microphone_gain_at_maximum"] = not gain.lowered_db and gain.raised_db >= gain.headroom_db
    if gain is not None and gain.lowered_db:
        search["microphone_gain_db"] = gain.gain_db
        search["microphone_gain_reasons"] = list(gain.reasons)
        best = max((float(item.get("prominence_db", 0.0)) for item in search.get("attempts") or [{}]),
                   default=0.0)
        if first["status"] == "background-too-loud" and (
                search["status"] == "no-signal"
                or search["status"] not in LEVEL_SEARCH_ABORT_STATUSES and best < MIC_GAIN_MINIMUM_PROMINENCE_DB):
            # Turning the microphone down quietens any room on paper.  If the
            # probe still barely stands out, or is lost altogether, it was the
            # room after all: not a speaker to unmute, or another microphone
            # to try.
            search = dict(first, microphone_gain_db=gain.gain_db)
    if search["status"] in LEVEL_SEARCH_ABORT_STATUSES:
        warnings, guidance = level_search_advice(search)
        playing = playing_applications()
        if playing:
            guidance.append("Currently playing audio: " + ", ".join(playing) + ".")
        failure = NoSignal if search["status"] == "no-signal" else ValueError
        raise failure(" ".join(warnings + guidance))
    # One more probe, quieter than anything played so far, when the search
    # settled too quickly to show how the recorded level follows the played one.
    extra_level = linearity_probe_level(search)
    if extra_level is not None:
        search["linearity_probe"] = {"level_dbfs": extra_level, **run_probe(extra_level)}
    search["linearity"] = level_linearity(
        search["attempts"] + ([search["linearity_probe"]] if extra_level is not None else [])
    )
    if gain is not None and nonlinear_probe(search):
        confirm_weak_probe(search, run_probe)
    search["microphone_processing"] = (
        microphone_processing_switches(mic_name)
        if (search["linearity"] or {}).get("verdict") in ("compressed", "expanded") else []
    )
    return search


def raise_microphone_first(gain, run_probe, quiet_level):
    """Set the input gain on quiet probes, before any louder one is played.

    Aimed so that a sweep at the usual level lands on the search's target:
    the speakers then only have to play louder than usual for a microphone
    whose own gain is not enough, and every measurement of a machine plays at
    about the same level.  What a control says it adds is not always what it
    adds (one USB microphone moved 32 dB for 16), so the result is listened
    to.  Returns the last probe when the gain has not moved since.

    Aimed with the peak the level search steers on.  The end of a sweep stands
    some 13 dB above the rest of it in the recording, and whether those blocks
    count as tone turns on a decibel of crest factor: aimed at the tonal peak,
    the gain came out 13 dB apart from one run to the next, and a check then
    played its sweeps 11 dB quieter than the check it was compared with.
    """
    if not gain.headroom_db:
        return None
    policy = LevelSearchPolicy()
    target = policy.target_peak_dbfs + LEVEL_SEARCH_START_OFFSET_DB - MIC_GAIN_AIM_UNDER_DB
    earlier, ignored = None, 0
    for _ in range(MIC_GAIN_AIM_PROBES):
        probe = run_probe(quiet_level)
        too_loud = probe["clipped_samples"] or probe["background_rms_dbfs"] > policy.maximum_background_dbfs
        if too_loud:
            missing = -MIC_GAIN_STEP_DB
        elif probe["prominence_db"] >= policy.minimum_prominence_db:
            # The louder of the two readings: neither may end above the aim.
            loudest = probe["peak_dbfs"]
            if probe.get("tonal_blocks", 1):
                loudest = max(loudest, probe.get("tonal_peak_dbfs", loudest))
            missing = target - loudest
            if earlier and gain.gain_db > earlier[0]:
                # What a step really did, once two of them have been heard.
                followed = (loudest - earlier[1]) / (gain.gain_db - earlier[0])
                ignored = ignored + 1 if followed < MIC_GAIN_FOLLOWS_MINIMUM else 0
                if ignored >= 2:
                    return probe
                # Only a control that adds more than it says is allowed for:
                # one that seems to add less had a knock in its earlier probe
                # as often as not, and is simply asked again.
                missing /= min(4.0, max(1.0, followed))
            earlier = (gain.gain_db, loudest)
        else:
            # Nothing stands out yet: a step up, but not past what is already there.
            missing = min(MIC_GAIN_STEP_DB, target - probe["peak_dbfs"])
        if abs(missing) < MIC_GAIN_AIM_TOLERANCE_DB or not gain.raise_by(round(missing)):
            return None if too_loud else probe
        measurement_progress(f"Setting microphone gain · {gain.gain_db:+d} dB")
        if missing < 0:
            # Taken back once, it is not raised again: up and down has no end.
            break
    return None


def capture_measurement(sink_name, mic_name, *args, **kwargs):
    """Measure with the microphone's own processing out of the way.

    On a laptop whose microphone runs through a firmware compressor, a
    calibration does not come out weak, it does not come out at all: the level
    search stops because the recording will not follow the sweep level (first
    reported on a Dell XPS 16, pull request #13).  So every measurement, a
    calibration and a check alike, runs with the processing switches of the
    microphone's own sound card off, and puts them back exactly as they were:
    when it passes, when it fails, and, through the record written before the
    first switch is touched, after a run that was killed.  A microphone with no
    such switch is measured as before, with the linearity check as the net.
    """
    with speakers_at_base([kwargs.get("level_sink"), sink_name]), \
            microphone_processing_bypassed(mic_name) as suspended:
        measurement = measure_through_sweeps(sink_name, mic_name, *args, **kwargs)
    return note_suspended_processing(measurement, suspended)


def note_suspended_processing(measurement, suspended):
    """Say in the result what was switched off for it; never a warning."""
    names = [short_label(item.get("name")) for item in suspended or [] if item.get("name")]
    if not names or not isinstance(measurement, dict):
        return measurement
    measurement["microphone_processing_suspended"] = names
    quality = measurement.get("quality")
    if isinstance(quality, dict):
        listed = ", ".join(f"'{name}'" for name in names)
        note = (f"Microphone processing was switched off for this measurement and switched back "
                f"on afterwards: {listed}.")
        quality["guidance"] = list(dict.fromkeys(list(quality.get("guidance") or []) + [note]))
    return measurement


def measure_through_sweeps(
    sink_name, mic_name, channel, mic_cal_file=None, *,
    level_sink=None, sweeps=None, recording=None,
):
    load_dsp()
    """Find a safe level, play the Phase 1 program, capture it, and analyze it.

    ``level_sink`` names the output the level default should be taken from,
    which differs from the played sink when measuring through the calibrated
    sink that fronts it.
    """
    channels = next(
        (channel_count(item) for item in microphones() if item["name"] == mic_name), 1
    )
    secure_directory(DATA, repair_contents=True)
    with microphone_gain_managed(mic_name) as gain:
        return _measure_at_found_level(
            sink_name, mic_name, channel, channels, mic_cal_file, level_sink, sweeps, recording, gain)


def nonlinear_probe(search):
    return (search.get("linearity") or {}).get("verdict") in ("compressed", "expanded")


def confirm_weak_probe(search, run_probe):
    """Distinguish a noisy first probe from compression at the chosen level."""
    # A converged search proposes a level next to the one it last played, so
    # repeat the nearest clean probe rather than expecting an exact match.
    clean = [item["level_dbfs"] for item in search["attempts"] if not item["clipped_samples"]]
    if not clean:
        return
    loud = min(clean, key=lambda level: abs(level - search["selected_level_dbfs"]))
    quiet = loud - 6.0
    if quiet < search["level_bounds_dbfs"][0]:
        return
    measurement_progress("Checking whether the microphone follows the sweep level…")
    pair = []
    for level in (quiet, loud):
        probe = run_probe(level)
        if probe["clipped_samples"] or probe["background_rms_dbfs"] > LevelSearchPolicy().maximum_background_dbfs:
            return
        pair.append(dict(probe, level_dbfs=level))
    search["confirmation_probes"] = pair
    result = level_linearity(pair)
    if result:
        search["initial_linearity"] = search["linearity"]
        search["linearity"] = result


def check_probe_quality(search):
    """Reject processing even when the peak happens to be in the desired range."""
    peak = (search.get("confirmation_probes") or search["attempts"])[-1]["peak_dbfs"]
    if nonlinear_probe(search):
        verdict = search["linearity"]["verdict"]
        raise ValueError(
            f"Microphone peak {peak:.1f} dBFS. The signal was {verdict}. "
            "No full sweeps played. Check automatic gain and noise suppression, or lower speaker volume and retry.")
    change = search.get("microphone_gain_db", 0)
    verdict = (search.get("linearity") or {}).get("verdict", "unknown")
    measurement_progress(f"Mic peak {peak:.1f} dBFS · gain {change:+.1f} dB · response {verdict} · playing sweeps…")


def _measure_at_found_level(
    sink_name, mic_name, channel, channels, mic_cal_file, level_sink, sweeps, recording, gain
):
    level_search = find_measurement_level(
        sink_name, mic_name, channel, channels, level_sink=level_sink, gain=gain
    )
    check_probe_quality(level_search)
    sweeps = sweeps or DATA / "calibration-sweeps.wav"
    recording = recording or DATA / "measurement.wav"
    calibration = parse_mic_calibration(mic_cal_file)
    level = level_search["selected_level_dbfs"]
    # The probe is a fraction of the length of the real sweep, so a resonance
    # has less time to ring up during it.  If the full capture clips anyway,
    # one quieter retry costs less than a rejected measurement.
    for attempt in range(2):
        measurement_spec = SweepSpec(level_dbfs=level)
        program, schedule = build_measurement_signal(measurement_spec)
        write_pcm16_wave(sweeps, program, RATE)
        record_while_playing(
            sink_name, mic_name, channels, sweeps, recording, RECORD_LEAD_SECONDS, 0.75,
            level_sink=level_sink,
        )
        measurement = analyze_recording(
            recording,
            channel,
            schedule,
            measurement_spec,
            internal_mic=is_internal_microphone(mic_name),
            calibration=calibration,
            full_response=is_asahi_speaker(level_sink or sink_name),
        )
        metrics = measurement["quality"]["metrics"]
        if metrics["clipped_samples"] == 0 or attempt == 1:
            break
        retry = level_after_clipping(
            level, metrics["maximum_accepted_peak_dbfs"], level_search["level_bounds_dbfs"][0]
        )
        if retry >= level:
            break
        level_search = dict(level_search, selected_level_dbfs=round(retry, 2),
                            status="retried-after-clipping", confirmed=False)
        level = retry
    attach_level_search(measurement, level_search)
    return measurement


def attach_level_search(measurement, level_search):
    """Record the level search and surface an unsettled search as guidance."""
    if not level_search:
        return
    measurement["level_search"] = level_search
    warnings, guidance = level_search_advice(level_search)
    lowered = -(level_search.get("microphone_gain_db") or 0)
    if level_search.get("microphone_gain_at_maximum") and guidance:
        guidance = ["The microphone is at its highest gain and the test sound at its loudest. "
                    "Move the microphone closer to the speakers, then measure again."]
    if lowered > 0:
        attempts = level_search.get("attempts") or [{}]
        # The input level comes down in whole steps, so the loudest sweep can
        # end a few decibels under the target.  That is a good level, and
        # advice to raise the microphone's gain, straight after lowering it,
        # is not advice.
        if (level_search.get("status") == "limited-by-maximum-level"
                and float(attempts[-1].get("peak_dbfs", -120.0)) >= MIC_GAIN_GOOD_PEAK_DBFS):
            warnings, guidance = [], []
        guidance = list(guidance) + [
            f"The microphone's input level was too high to measure with, so it was lowered by "
            f"{lowered} dB for this measurement and put back afterwards."]
    quality = measurement["quality"]
    quality["warnings"] = list(dict.fromkeys(quality["warnings"] + warnings))
    quality["guidance"] = list(dict.fromkeys(quality["guidance"] + guidance))
    if quality["accepted"]:
        quality["verdict"] = "warning" if quality["warnings"] else "pass"


VOICING_LABELS = {"neutral": "flat", "warm": "warm"}
LOUDNESS_LABELS = {"protected": "protected", "balanced": "balanced", "matched": "matched"}
BASS_LABELS = {"normal": "normal bass", "full": "full bass"}
MICROPHONE_KIND_LABELS = {"internal": "internal mic", "external": "external mic"}


def profile_from_measurement(
    sink, mic, channel, voicing, measurement, loudness="protected", bass="normal",
    channel_trim="off", *, persist=True,
):
    load_dsp()
    quality = measurement["quality"]
    internal_mic = is_internal_microphone(mic["name"])
    fit_payload = None
    if quality["accepted"]:
        fit_payload = optimize_peq(
            measurement,
            voicing,
            internal_mic=internal_mic,
            loudness=loudness,
            bass=bass,
            channel_trim=channel_trim,
        )
    profile = {
        "schema_version": 5,
        "plugin_version": plugin_version(),
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "speaker": {"name": sink["name"], "description": label(sink)},
        "microphone": {
            "name": mic["name"],
            "description": label(mic),
            "channel": channel,
            "internal": internal_mic,
            "calibration_file": measurement["microphone_calibration"]["path"]
                if measurement["microphone_calibration"] else None,
        },
        "voicing": voicing,
        "loudness": loudness,
        "bass": bass,
        "channel_trim": channel_trim,
        # Carried across refits so switching voicing does not lose them.
        "deep_bass": (load_profile(PROFILE) or {}).get("deep_bass", DEEP_BASS_DEFAULT),
        "loudness_compensation":
            (load_profile(PROFILE) or {}).get("loudness_compensation", LOUDNESS_COMPENSATION_DEFAULT),
        "safety": {
            "eq_max_db": fit_payload["maximum_allowed_boost_db"] if fit_payload else 0,
            "eq_min_db": fit_payload["cut_limit_db"] if fit_payload else 0,
            "per_filter_min_db": fit_payload["per_filter_cut_limit_db"] if fit_payload else 0,
            "highpass_hz": fit_payload["highpass_hz"] if fit_payload else DEFAULT_HIGHPASS_HZ,
            "highpass_stages": fit_payload["highpass_stages"] if fit_payload else 2,
            "limiter_ceiling_dbfs": -1,
            "input_trim_db": -fit_payload["headroom_db"] if fit_payload else -1,
            "makeup_gain_db": fit_payload["makeup_db"] if fit_payload else 0,
            "boost_policy": "Cuts are preferred; any boost must be broad, reliable, and improve a held-out repeat.",
            "loudness_policy": "Make-up gain pays back part of the loudness the cuts removed, never more than 6 dB; the -1 dBFS limiter absorbs the peaks.",
            "bass_policy": "Fuller bass adds up to 3 dB with reserved headroom. It eases to half of that between -3 dB and full playback volume.",
        },
        "measurement": measurement,
        "quality": quality,
        "fit": fit_payload,
    }
    if persist:
        save_proposal(profile)
    return profile


def save_proposal(profile):
    write_atomic(PROPOSAL, json.dumps(profile, indent=2) + "\n")
    archive_measurement(profile)


def microphone_kind(profile):
    """Which microphone made this: the built-in array, or a measuring one."""
    return "internal" if (profile.get("microphone") or {}).get("internal") else "external"


def archive_measurement(profile):
    """Keep this measurement so the two microphones can be put side by side.

    Only the curve is kept, not the recording: a few kilobytes rather than
    megabytes, and the comparison is about shape.  Each kind of microphone has
    one slot, so measuring again with the same kind replaces it.
    """
    import numpy as np

    measurement = profile.get("measurement") or {}
    frequencies = measurement.get("frequency_hz") or []
    channels = measurement.get("channels") or []
    if len(frequencies) < 2 or not channels:
        return None
    responses = np.asarray(
        [channel["response_db"] for channel in channels], dtype=float
    )
    # The median across speakers, so one bad channel cannot define the curve.
    combined = np.median(responses, axis=0)
    grid = np.asarray(frequencies, dtype=float)
    band = ((grid >= MICROPHONE_ALIGN_BAND_HZ[0])
            & (grid <= MICROPHONE_ALIGN_BAND_HZ[1]))
    if np.any(band):
        combined = combined - float(np.median(combined[band]))
    uncertainty = np.mean(
        np.asarray([channel.get("uncertainty_db") or [] for channel in channels],
                   dtype=float),
        axis=0,
    ) if all(channel.get("uncertainty_db") for channel in channels) else None

    mic = profile.get("microphone") or {}
    record = {
        "kind": microphone_kind(profile),
        "created_at": profile.get("created_at"),
        "microphone": short_label(mic.get("description")),
        # The device itself, so the panel can tell which of several
        # microphones of this kind made the record.
        "microphone_name": short_label(mic.get("name"), 200),
        "calibration_file": bool(mic.get("calibration_file")),
        "frequency_hz": [round(float(value), 2) for value in grid],
        "response_db": [round(float(value), 3) for value in combined],
        "uncertainty_db": ([round(float(value), 3) for value in uncertainty]
                           if uncertainty is not None else None),
        "verdict": safe_verdict((profile.get("quality") or {}).get("verdict")),
        # Why the verdict is what it is, so a row can say so.
        "warnings": [short_label(text, 200) or "" for text in
                     list((profile.get("quality") or {}).get("warnings") or [])[:6]
                     if isinstance(text, str)],
        "speaker": short_label((profile.get("speaker") or {}).get("description")),
    }
    try:
        write_atomic(MICROPHONE_ARCHIVE / f"{record['kind']}.json",
                     json.dumps(record) + "\n")
    except OSError:
        return None
    return record


def backfill_archive():
    """Fill an empty slot from a profile that already exists.

    The archive was added after the fact, so somebody who measured before it
    existed would otherwise have nothing to compare until they measured twice
    more.  Only slots that are missing are written, so a real measurement is
    never replaced by an older profile.
    """
    paths = [PROFILE]
    try:
        paths += [_entry_file(entry["id"]) for entry in (_read_index() or []) if entry["source"] == "measured"]
    except (OSError, SystemExit):
        pass
    for path in paths:
        profile = load_profile(path)
        if not profile or profile.get("imported"):
            continue
        kind = microphone_kind(profile)
        if (MICROPHONE_ARCHIVE / f"{kind}.json").exists():
            continue
        archive_measurement(profile)


def valid_microphone_record(record):
    """A stored curve, or None if it is not the shape this wrote.

    The file is the plugin's own, but it sits at a predictable name under the
    data directory, so what comes back is checked rather than trusted: two
    equal-length arrays of finite numbers, no more points than the analysis
    grid could ever hold, and labels cut to a row.
    """
    if not isinstance(record, dict):
        return None
    frequencies = record.get("frequency_hz")
    response = record.get("response_db")
    if not isinstance(frequencies, list) or not isinstance(response, list):
        return None
    if not 2 <= len(frequencies) <= MICROPHONE_CURVE_LIMIT:
        return None
    if len(response) != len(frequencies):
        return None
    for series in (frequencies, response):
        for value in series:
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return None
            if value != value or value in (float("inf"), float("-inf")):
                return None
    record["microphone"] = short_label(record.get("microphone"))
    record["speaker"] = short_label(record.get("speaker"))
    record["verdict"] = safe_verdict(record.get("verdict"))
    return record


def microphone_comparison():
    """Both archived measurements, and where they disagree.

    A built-in microphone sits inside the case, inches from one driver and
    behind whatever the lid is made of; a measuring microphone sits where the
    listener does.  Where the two disagree, the built-in one is describing its
    own position rather than the sound arriving at the ear.
    """
    backfill_archive()
    records = {}
    for kind in ("internal", "external"):
        try:
            raw = read_text_bounded(MICROPHONE_ARCHIVE / f"{kind}.json")
        except OSError:
            raw = None
        if raw:
            try:
                records[kind] = valid_microphone_record(parse_json(raw))
            except ValueError:
                pass
    records = {kind: record for kind, record in records.items() if record}
    payload = {
        "internal": records.get("internal"),
        "external": records.get("external"),
        "bands": [],
        "available": len(records) == 2,
    }
    if not payload["available"]:
        return payload

    import numpy as np

    grid = np.asarray(records["external"]["frequency_hz"], dtype=float)
    external = np.asarray(records["external"]["response_db"], dtype=float)
    internal = np.interp(
        grid,
        np.asarray(records["internal"]["frequency_hz"], dtype=float),
        np.asarray(records["internal"]["response_db"], dtype=float),
    )
    difference = internal - external
    for label, low, high in (("bass", 80.0, 250.0), ("midrange", 250.0, 2000.0),
                             ("presence", 2000.0, 6000.0), ("treble", 6000.0, 16000.0)):
        window = (grid >= low) & (grid < high)
        if not np.any(window):
            continue
        payload["bands"].append({
            "band": label,
            "low_hz": low,
            "high_hz": high,
            "difference_db": round(float(np.mean(difference[window])), 2),
        })
    worst = max(payload["bands"], key=lambda entry: abs(entry["difference_db"]),
                default=None)
    payload["worst"] = worst
    payload["rms_difference_db"] = round(float(np.sqrt(np.mean(difference ** 2))), 2)
    return payload


def build_profile(
    sink, mic, channel, voicing, mic_cal_file=None, loudness="protected", bass="normal",
    channel_trim="off",
):
    if not is_physical_sink(sink["name"]):
        raise SystemExit(
            "A calibration must measure a real speaker output, never the calibrated "
            "one, or the correction would be fitted on top of itself."
        )
    with correction_silenced() as silenced:
        measurement = capture_measurement(
            sink["name"], mic["name"], channel, mic_cal_file
        )
    measurement["measured_through"] = {
        "sink": sink["name"],
        "corrected": False,
        "correction_silenced_during_measurement": bool(silenced),
    }
    return profile_from_measurement(
        sink, mic, channel, voicing, measurement, loudness, bass, channel_trim
    )


def reanalyze_saved_capture(
    voicing=None, channel_override=None, loudness=None, bass=None, channel_trim=None
):
    """Re-run current analysis and optimization on the last capture, without sound."""
    load_dsp()
    recording = DATA / "measurement.wav"
    if not PROPOSAL.exists():
        raise SystemExit("No saved capture and proposal are available to reanalyze.")
    previous = parse_json(read_text_bounded(PROPOSAL) or '')
    sink = previous["speaker"]
    mic = previous["microphone"]
    channel = parse_channel_selection(
        channel_override if channel_override is not None else mic.get("channel", 0)
    )
    # The saved capture was recorded at whatever level the search chose, so
    # the level must come from the saved measurement, not from the sink type.
    previous_measurement = previous.get("measurement", {})
    if (previous_measurement.get("measured_through") or {}).get("corrected"):
        raise SystemExit(
            "The saved capture was recorded through the correction, so it cannot be "
            "refitted. Calibrate again."
        )
    if previous_measurement.get("positions"):
        # The single-position WAV may belong to a completely different device.
        if channel != mic["channel"]:
            raise SystemExit("Measure all three positions again to change microphone channel.")
        return profile_from_measurement(
            sink, mic, channel, voicing or previous["voicing"], previous_measurement,
            loudness or previous["loudness"], bass or previous["bass"],
            channel_trim or previous["channel_trim"],
        )
    if not recording.exists():
        raise SystemExit("No saved capture and proposal are available to reanalyze.")
    saved_level = previous_measurement.get("sweep", {}).get("level_dbfs")
    measurement_spec = SweepSpec(
        level_dbfs=float(saved_level) if saved_level is not None
        else default_sweep_level(sink["name"])
    )
    _, schedule = build_measurement_signal(measurement_spec)
    calibration_path = mic.get("calibration_file")
    calibration = parse_mic_calibration(calibration_path) if calibration_path else None
    measurement = analyze_recording(
        recording,
        channel,
        schedule,
        measurement_spec,
        internal_mic=is_internal_microphone(mic["name"]),
        calibration=calibration,
        full_response=is_asahi_speaker(sink["name"]),
    )
    attach_level_search(measurement, previous_measurement.get("level_search"))
    # A refit re-reads the raw capture, so anything learned from a check has to
    # be put back or changing the voicing would silently undo it.
    refinement = previous_measurement.get("refinement")
    if refinement and refinement.get("residual_db"):
        measurement = apply_refinement(
            measurement,
            np.interp(
                np.log(np.asarray(measurement["frequency_hz"], dtype=float)),
                np.log(np.asarray(previous_measurement["frequency_hz"], dtype=float)),
                np.asarray(refinement["residual_db"], dtype=float),
            ),
        )
        measurement["refinement"] = refinement
    return profile_from_measurement(
        sink, mic, channel, voicing or previous.get("voicing", "neutral"), measurement,
        loudness or previous.get("loudness", "protected"),
        bass or previous.get("bass", "normal"),
        channel_trim or previous.get("channel_trim", "off"),
    )


def parse_channel_selection(value):
    if isinstance(value, str) and value.lower() == "all":
        return "all"
    try:
        return int(value)
    except (TypeError, ValueError) as error:
        raise SystemExit("Microphone channel must be a zero-based number or 'all'.") from error


# The helper's exit code when a failure comes with something to offer, as one
# JSON document on standard output: {"error": ..., "offer": {...}}.
OFFER_EXIT_CODE = 3


def channel_for_microphone(channel, mic):
    """The channel selection applied to a specific microphone, or None.

    The panel validates against the microphone it offered, but the fallback
    below may continue on a different one: 'all' only makes sense on a
    built-in array, and a channel number past the device's count means the
    first channel.
    """
    channels = channel_count(mic)
    if channel == "all":
        return "all" if is_internal_microphone(mic["name"]) else None
    if 0 <= channel < channels:
        return channel
    return 0


POSITIONS = ("center", "left", "right")


def load_position_state():
    try:
        state = parse_json(read_text_bounded(DATA / "positions.json") or "{}")
    except (OSError, ValueError):
        return None
    # A session as measure_position writes it, or none: anything else ends
    # the session instead of stopping the next position halfway.
    if (not isinstance(state, dict) or not isinstance(state.get("token"), str)
            or not isinstance(state.get("settings"), list)
            or not isinstance(state.get("measurements"), list)
            or not 1 <= len(state["measurements"]) < len(POSITIONS)
            or not all(isinstance(item, dict) and "microphone_calibration" in item
                       and isinstance(item.get("quality"), dict) and item["quality"].get("accepted") is True
                       and all(isinstance(item.get(key), list) and item[key]
                               for key in ("frequency_hz", "channels", "level_dbfs", "validation_curves"))
                       for item in state["measurements"])):
        return None
    return state


def position_session(token):
    state = load_position_state()
    if not token or not state or state.get("token") != token:
        raise SystemExit("This three-position session has ended. Start again at the center.")
    return state


def measure_position(sink, mic, channel, voicing, mic_cal_file, loudness, bass, channel_trim,
                     position, token):
    """Advance exactly one requested position. Only a complete series creates a proposal."""
    if not is_physical_sink(sink["name"]) or is_internal_microphone(mic["name"]):
        raise SystemExit("Three positions require a physical speaker and a movable external microphone.")
    load_dsp()
    path = DATA / "positions.json"
    settings = [sink["name"], mic["name"], channel, voicing, mic_cal_file, loudness, bass,
                channel_trim]
    if position == "center":
        if token:
            raise SystemExit("Start a new center measurement without a session token.")
        state = {"token": secrets.token_hex(16), "settings": settings, "measurements": []}
    else:
        state = position_session(token)
        if state["settings"] != settings or len(state["measurements"]) != POSITIONS.index(position):
            raise SystemExit("Keep the same devices and settings. Measure center, left, then right.")
        if state["measurements"][0]["microphone_calibration"] != parse_mic_calibration(mic_cal_file):
            raise SystemExit("The microphone calibration changed. Start again at the center.")

    with tempfile.TemporaryDirectory(dir=DATA) as folder, correction_silenced() as silenced:
        measurement = capture_measurement(sink["name"], mic["name"], channel, mic_cal_file,
                                          recording=Path(folder) / "position.wav")
    if not measurement["quality"]["accepted"]:
        raise SystemExit("Retry the " + position + " position. " + " ".join(measurement["quality"]["failures"]))
    measurement["measured_through"] = {
        "sink": sink["name"], "corrected": False,
        "correction_silenced_during_measurement": bool(silenced),
    }
    captures = state["measurements"]
    captures.append(measurement)
    if len(captures) < len(POSITIONS):
        write_atomic(path, json.dumps(state))
        return {"session": state["token"], "next_position": POSITIONS[len(captures)]}
    try:
        combined = combine_position_measurements(captures)
    except (KeyError, IndexError, TypeError):
        # Positions saved earlier that are not what this helper wrote.
        path.unlink(missing_ok=True)
        raise SystemExit("The earlier positions could not be read. Start again at the center.") from None
    result = profile_from_measurement(sink, mic, channel, voicing, combined, loudness, bass, channel_trim)
    path.unlink(missing_ok=True)
    return result


def calibrate_noninteractive(
    sink_name, mic_name, channel, voicing, mic_cal_file=None, loudness="protected",
    bass="normal", channel_trim="off", *, position=None, session=None,
):
    sink = next((item for item in physical_sinks() if item["name"] == sink_name), None)
    available = microphones()
    mic = next((item for item in available if item["name"] == mic_name), None)
    if sink is None or mic is None:
        raise SystemExit("Selected audio device is no longer available.")
    channel = parse_channel_selection(channel)
    channels = channel_count(mic)
    internal_mic = is_internal_microphone(mic["name"])
    if channel == "all" and not internal_mic:
        raise SystemExit("All-channel mode is available only for built-in microphone arrays.")
    if channel != "all" and (channel < 0 or channel >= channels):
        raise SystemExit(f"Microphone channel must be between 1 and {channels}.")
    if position:
        try:
            return measure_position(sink, mic, channel, voicing, mic_cal_file, loudness, bass,
                                    channel_trim, position, session)
        except ValueError as error:
            raise SystemExit(str(error)) from error
    if session:
        raise SystemExit("Specify the next microphone position.")
    # A selected microphone that hears nothing is not always a silent room:
    # on machines with several capture devices one of them is often a jack
    # with nothing plugged in.  Rather than failing the whole measurement on
    # that guess, fall through to the laptop's other built-in microphones and
    # let the first live one answer.
    #
    # Only built-in ones, and only for a built-in choice.  A webcam across the
    # desk or a headset is a different kind of measurement with different
    # limits, and someone who picked an external microphone meant that one.
    others = [
        item for item in available
        if item["name"] != mic_name and is_internal_microphone(item["name"])
        and source_plugged_in(item) and not silenced_reason(item)
    ] if internal_mic else []
    # A jack PipeWire reports empty is not probed when another microphone can
    # answer: the probe for a deaf one climbs to the loudest level allowed.
    skipped = bool(others) and not source_plugged_in(mic)
    candidates = ([] if skipped else [mic]) + others
    deaf = [label(mic)] if skipped else []
    unheard = None
    for candidate in candidates:
        resolved = channel if candidate is mic else channel_for_microphone(channel, candidate)
        if resolved is None:
            continue
        try:
            profile = build_profile(
                sink, candidate, resolved, voicing,
                # A microphone calibration file describes one microphone, so
                # it does not follow the measurement to a different one.
                mic_cal_file if candidate is mic else None,
                loudness, bass, channel_trim,
            )
        except NoSignal as error:
            deaf.append(label(candidate))
            unheard = error
            continue
        except ValueError as error:
            raise SystemExit(str(error)) from error
        if candidate is not mic:
            profile["microphone_fallback"] = {
                "requested": mic_name,
                "used": candidate["name"],
                "reason": "not-plugged-in" if skipped else "no-signal",
            }
            # Said where the panel shows it, because a calibration made with
            # another microphone than the one picked must not be a surprise.
            quality = profile.get("quality")
            if isinstance(quality, dict):
                why = ("has nothing plugged in" if skipped
                       else "did not pick up the level probe")
                note = (f"{short_label(label(mic))} {why}, so this was measured with "
                        f"{short_label(label(candidate))}, the laptop's other built-in microphone.")
                quality["guidance"] = list(dict.fromkeys(list(quality.get("guidance") or []) + [note]))
        return profile
    if not internal_mic and unheard is not None:
        # An external microphone that was picked is never replaced behind
        # anyone's back: a built-in one is another kind of measurement.  But
        # when one is there, the failure offers it, and one press takes it.
        offered = next((
            item for item in available
            if is_internal_microphone(item["name"]) and source_plugged_in(item)
            and not silenced_reason(item)), None)
        if offered is not None:
            message = (f"{short_label(label(mic))} did not pick up the level probe, even at the loudest "
                       "allowed sweep level. Check its mute switch, its gain and its cable. The "
                       f"laptop's own microphone ({short_label(label(offered))}) is available: measuring "
                       "with it gives a rougher, relative result, but it needs nothing plugged in.")
            print(json.dumps({"error": message, "offer": {
                "microphone": offered["name"],
                "description": short_label(label(offered)),
                "channel": "all" if channel_count(offered) > 1 else 0,
            }}))
            print(message, file=sys.stderr)
            raise SystemExit(OFFER_EXIT_CODE)
    if len(deaf) < 2:
        # One microphone, one answer: the level search's own words, which also
        # say what else is playing.
        raise SystemExit(str(unheard) if unheard else "The selected microphone has nothing plugged in.")
    raise SystemExit(
        "None of the built-in microphones picked up the level probe, even at the loudest "
        "allowed sweep level (" + ", ".join(short_label(name) for name in deaf) + "). Check "
        "that the speakers are unmuted and raise the hardware volume, then measure again."
    )


def install_proposal():
    if not PROPOSAL.exists():
        raise SystemExit("No measured proposal is available.")
    profile = parse_json(read_text_bounded(PROPOSAL) or '')
    return install_now(profile)


def install_now(profile):
    if not profile.get("quality", {}).get("accepted") or not profile.get("fit"):
        raise SystemExit("This measurement failed its quality checks and cannot be installed.")
    profile["activation"] = install_profile(profile)
    profile["installed"] = True
    # The tracker follows the profile that is now playing, or only keeps the
    # calibrated output's volume right when that asks for no compensation.
    if needs_volume_tracker(profile):
        start_loudness_tracker()
    else:
        idle_loudness_tracker()
    return profile


def install_if_accepted(profile):
    """Install a fresh profile when it passed, otherwise return it unchanged."""
    if profile.get("quality", {}).get("accepted") and profile.get("fit"):
        return install_now(profile)
    profile["installed"] = False
    return profile


def verification_matches(report, profile):
    """Relevel keeps the timestamp but changes the filter or its gain."""
    if not profile or not profile.get("created_at") or report.get("stale"):
        return False
    if report.get("profile_created_at") != profile["created_at"]:
        return False
    if "profile_bass" not in report:
        # Older checks recorded the two settings only in the summary.
        label = report.get("profile_label")
        return not label or label == profile_summary_of(profile)["label"]
    return (report["profile_bass"] == profile.get("bass", "normal")
            and report.get("profile_loudness") == profile.get("loudness", "protected"))


def load_verification():
    """The stored verification, marked stale when the profile has moved on."""
    try:
        report = parse_json(read_text_bounded(VERIFICATION) or '')
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict):
        return None
    profile = load_profile(PROFILE)
    report["stale"] = not verification_matches(report, profile)
    # The panel puts this one in a section heading, which the shell draws.
    report["verdict"] = safe_verdict(report.get("verdict"))
    return report


def deep_bass_toggle():
    """Switch deep bass on or off, live, without refitting."""
    status = harmonic_bass_status()
    profile = load_profile(PROFILE)
    if profile is None:
        raise SystemExit("Calibrate the speakers first; there is nothing to add bass to.")
    wanted = "off" if profile.get("deep_bass") == "on" else "on"
    profile["deep_bass"] = wanted
    method = activate_profile(profile)
    write_atomic(PROFILE, json.dumps(profile, indent=2) + "\n")
    return {**status, "started": False, "deep_bass": wanted, "method": method,
            "message": ("Deep bass on" if wanted == "on" else "Deep bass off")}


# The fields of a fit that the bass and loudness switches decide.  A fit made
# by this version carries them for every combination; older fits get them
# worked out on the fly by the same arithmetic.
LEVEL_VARIANT_FIELDS = (
    "bass_mode", "loudness_mode", "bass_shelf", "headroom_db", "boost_budget",
    "loudness_loss_db", "makeup_db", "net_input_gain_db", "input_gain_linear",
    "predicted_response_db", "correction_response_db", "weighted_rmse_after_db",
    "cross_validation_rmse_after_db",
)


def level_variants_for(profile):
    """Every bass and loudness combination of a fit, stored once.

    A fit made by this version carries them.  An older one gets all six worked
    out on the fly, which means loading the DSP stack once; they are kept with
    the profile from then on, so the next switch is a lookup.
    """
    fit = profile["fit"]
    if fit.get("variants"):
        return fit["variants"]
    load_dsp()
    from calibration_optimizer import (
        BASS_OPTIONS, LOUDNESS_OPTIONS, level_variant, _lowshelf_response_db,
    )
    measurement = profile.get("measurement") or {}
    frequencies = np.asarray(measurement["frequency_hz"], dtype=float)
    measured_smooth = np.asarray(fit["measured_smoothed_db"], dtype=float)
    correction = np.asarray(fit["correction_response_db"], dtype=float)
    shelf = fit.get("bass_shelf") or fit.get("low_shelf")
    if shelf:
        # Stored with its shelf in; the shelf is the one thing that moves.
        correction = correction - _lowshelf_response_db(
            frequencies, shelf["frequency_hz"], shelf["q"], shelf["gain_db"], measurement["rate_hz"],
        )
    fit["variants"] = {
        f"{bass_option}/{loudness_option}": level_variant(
            frequencies, measured_smooth, correction,
            safe_boost_floor=fit.get("safe_boost_floor_hz", fit["highpass"]["frequency_hz"]),
            highpass_hz=fit["highpass"]["frequency_hz"], rate_hz=measurement["rate_hz"],
            bass=bass_option, loudness=loudness_option,
            bass_cap_db=(fit.get("bass_protection") or {}).get("shelf_cap_db", 3.0),
        )[0]
        for bass_option in BASS_OPTIONS for loudness_option in LOUDNESS_OPTIONS
    }
    return fit["variants"]


def level_variant_for(profile, bass, loudness):
    return level_variants_for(profile)[f"{bass}/{loudness}"]


def apply_level_variant(profile, bass, loudness):
    """Move a profile to another bass and loudness setting, in place."""
    variant = level_variant_for(profile, bass, loudness)
    fit = profile["fit"]
    for field in LEVEL_VARIANT_FIELDS:
        if field in variant:
            fit[field] = variant[field]
    fit.pop("low_shelf", None)
    profile["bass"] = bass
    profile["loudness"] = loudness
    safety = profile.setdefault("safety", {})
    safety["input_trim_db"] = -fit["headroom_db"]
    safety["makeup_gain_db"] = fit["makeup_db"]
    return profile


def relevel(bass=None, loudness=None):
    """The Loudness and Make-it-louder switches: no refit, applied live.

    The fit does not depend on either, so nothing is measured or optimized
    again; the stored variant is put in place and the running graph updated.
    The proposal follows when it is this same measurement, so a later refit
    starts from the settings that are playing.
    """
    profile = load_profile(PROFILE)
    if profile is None:
        raise SystemExit("Calibrate the speakers first; there is nothing to switch.")
    bass = bass or profile.get("bass", "normal")
    loudness = loudness or profile.get("loudness", "protected")
    if bass not in BASS_LABELS or loudness not in LOUDNESS_LABELS:
        raise SystemExit("Unknown bass or loudness setting.")
    was_tracking = needs_volume_tracker(profile)
    apply_level_variant(profile, bass, loudness)
    # Heard first; written down after.
    method = activate_profile(profile)
    write_atomic(PROFILE, json.dumps(profile, indent=2) + "\n")
    tracking = needs_volume_tracker(profile)
    if method != "live" or tracking != was_tracking:
        if tracking:
            start_loudness_tracker()
        else:
            idle_loudness_tracker()
    proposal = load_profile(PROPOSAL)
    if (proposal and not proposal.get("imported")
            and proposal.get("created_at") == profile.get("created_at")):
        apply_level_variant(proposal, bass, loudness)
        write_atomic(PROPOSAL, json.dumps(proposal, indent=2) + "\n")
    else:
        proposal = None
    return {
        "profile": profile, "proposal": proposal, "method": method,
        "bass": bass, "loudness": loudness,
        "message": f"{BASS_LABELS[bass]} · {LOUDNESS_LABELS[loudness]}"
                   + SWITCH_WORDS.get(method, " · tuning restarted"),
    }


def fit_at_shelf_fraction(profile, fraction):
    """Predict the shelf that was audible during a check, keeping the stored fit intact."""
    fit = profile["fit"]
    shelf = fit.get("bass_shelf")
    if fraction == 1 or not shelf or not fit.get("bass_protection"):
        return fit
    from calibration_optimizer import _lowshelf_response_db
    measurement = profile["measurement"]
    grid = np.asarray(measurement["frequency_hz"], dtype=float)

    def response(gain):
        return _lowshelf_response_db(grid, shelf["frequency_hz"], shelf["q"],
                                     gain, measurement["rate_hz"])

    difference = response(shelf["gain_db"] * fraction) - response(shelf["gain_db"])
    return {**fit, **{key: np.asarray(fit[key]) + difference
                      for key in ("predicted_response_db", "correction_response_db")}}


def fit_as_checked(profile, fraction):
    """The fit a check is judged against.

    With the shelf that was audible, and predicted from the raw measurement
    the way the check reads its own recording: corrected first and smoothed
    after.  The fit's stored prediction is the other way round, which is off
    by more than a decibel beside a deep cut.  A profile that does not carry
    its raw measurement keeps the stored prediction.
    """
    fit = fit_at_shelf_fraction(profile, fraction)
    measurement = profile["measurement"]
    positions = measurement.get("positions")
    # A center check needs the original center response as its baseline.
    level = positions["center_level_dbfs"] if positions else measurement.get("level_dbfs")
    grid = np.asarray(measurement["frequency_hz"], dtype=float)
    correction = np.asarray(fit["correction_response_db"], dtype=float)
    level = np.asarray(level if level is not None else [], dtype=float)
    if level.shape != grid.shape or correction.shape != grid.shape or not np.isfinite(level).all():
        return fit
    from calibration_dsp import perceptual_smooth
    from calibration_optimizer import heard_response_db
    checked = dict(fit, predicted_response_db=heard_response_db(grid, level, correction))
    if positions:
        checked["measured_smoothed_db"] = perceptual_smooth(grid, level)
    return checked


def refine_from_check(*, persist=True):
    """Fold what the check measured back into the raw estimate and fit again."""
    load_dsp()
    profile = load_profile(PROFILE)
    if profile is None:
        raise SystemExit("No calibration is installed to improve.")
    if (profile.get("measurement") or {}).get("positions"):
        raise SystemExit("A center check cannot refine all three positions. Repeat the series to adjust it.")
    check = load_verification()
    if check is None:
        raise SystemExit("Check the calibration first; there is nothing to learn from yet.")
    if check.get("stale"):
        raise SystemExit(
            "The last check was of a different profile. Check this one first."
        )
    if check.get("verdict") == "inconclusive" or not check.get("measurement_quality", {}).get("accepted"):
        raise SystemExit(
            "The last check did not measure cleanly, so it cannot be used to improve "
            "anything. Run it again in a quiet room."
        )
    measurement = profile["measurement"]
    frequencies = np.asarray(measurement["frequency_hz"], dtype=float)
    residual = refinement_residual(check, frequencies)
    previous = measurement.get("refinement") or {}
    accumulated = np.asarray(previous.get("residual_db") or np.zeros(frequencies.size), dtype=float)
    mic = profile["microphone"]
    best = None
    best_error = math.inf
    # Compare both fits to the same acoustic check before changing any files.
    for fraction in (0.5, 1.0):
        step = fraction * residual
        refined = apply_refinement(measurement, step)
        trial = profile_from_measurement(
            profile["speaker"], mic, mic.get("channel", 0), profile.get("voicing", "neutral"),
            refined, profile.get("loudness", "protected"), profile.get("bass", "normal"),
            profile.get("channel_trim", "off"), persist=False,
        )
        if not trial["fit"] or not trial["fit"]["optimizer_success"]:
            continue
        shelf_fraction = check.get("shelf_fraction", 1.0)
        forecast = forecast_refinement(check, frequencies, fit_at_shelf_fraction(profile, shelf_fraction),
                                       fit_at_shelf_fraction(trial, shelf_fraction))
        if not forecast or forecast["projected_db"] >= best_error:
            continue
        best_error = forecast["projected_db"]
        refined["refinement"] = {
            "iterations": int(previous.get("iterations", 0)) + 1,
            "residual_db": np.round(accumulated + step, 3).tolist(),
            "last_step_db": np.round(step, 3).tolist(),
            "largest_step_db": round(float(np.max(np.abs(step))), 2),
            "from_check_at": check.get("checked_at"),
            "step_fraction": fraction,
            "forecast": forecast,
        }
        best = trial
    if best is None:
        return {"unchanged": True, "installed": False,
                "message": "Kept your calibration. Neither adjustment predicted a reliable improvement."}
    if persist:
        save_proposal(best)
    return best


def comparable_profiles(previous, candidate):
    """Only compare locally measured profiles of the same path and listening setup."""
    if not previous or not candidate or previous.get("imported") or candidate.get("imported"):
        return False
    old_mic, new_mic = previous.get("microphone") or {}, candidate.get("microphone") or {}
    return bool(
        previous["speaker"]["name"] == candidate["speaker"]["name"]
        and old_mic.get("name") and all(old_mic.get(k) == new_mic.get(k)
                                       for k in ("name", "channel", "calibration_file"))
        and all(previous.get(k) == candidate.get(k)
                for k in ("voicing", "bass", "loudness", "channel_trim"))
        and bool(previous.get("measurement", {}).get("positions"))
            == bool(candidate.get("measurement", {}).get("positions"))
    )


def finish_check(profile, report):
    """Only the first reliable check of a new install may restore its predecessor."""
    pending = DATA / "pending-comparison.json"
    try:
        record = parse_json(read_text_bounded(pending) or "{}")
    except (OSError, ValueError):
        record = {}
    if (isinstance(record, dict) and record.get("candidate") == profile_identity(profile)
            and record.get("installed") == profile.get("library_played_at")
            and isinstance(record.get("check"), dict)
            and isinstance(record.get("previous"), str) and LIBRARY_ID.fullmatch(record["previous"])):
        old = load_profile(_entry_file(record["previous"]))
        baseline = record["check"]
        if (comparable_profiles(old, profile) and verification_matches(baseline, old)
                and any(e["id"] == record["previous"] for e in library_entries())):
            comparison = compare_checks(baseline, report)
            if comparison and comparison["worse"]:
                library_play(record["previous"])
                pending.unlink(missing_ok=True)
                write_atomic(VERIFICATION, json.dumps(baseline, indent=2) + "\n")
                return dict(baseline, restored=True, comparison=comparison,
                            message="Restored the previous calibration. The new check showed a regression.")
        if report["verdict"] != "inconclusive":
            pending.unlink(missing_ok=True)
    write_atomic(VERIFICATION, json.dumps(report, indent=2) + "\n")
    return report


def verified_refinement():
    """Audition a candidate in the live graph before changing any saved profile."""
    candidate = refine_from_check(persist=False)
    if candidate.get("unchanged"):
        return candidate
    original = load_profile(PROFILE)
    with speakers_at_base([listening_sink(original), VIRTUAL_SINK]):
        comparison, trial = audition(original, candidate)
    if not comparison or not comparison["improved"]:
        message = "Kept your calibration. The new check did not confirm an improvement."
        if comparison:
            message += (f" Target error {comparison['before_db']:.2f} → "
                        f"{comparison['measured_db']:.2f} dB.")
        return {"unchanged": True, "installed": False, "message": message,
                "comparison": comparison}
    candidate["measurement"]["refinement"]["verified"] = comparison
    save_proposal(candidate)
    install_now(candidate)
    write_atomic(VERIFICATION, json.dumps(trial, indent=2) + "\n")
    (DATA / "pending-comparison.json").unlink(missing_ok=True)
    return candidate


def audition(original, candidate):
    """Check the candidate's filters in the running graph, then put the old ones back."""
    previous = load_verification()
    if (not comparable_profiles(original, candidate) or not previous or previous["stale"]
            or compare_state()["bypass"] or graph_kind() != "calibrator" or not service_active()
            or running_target() != candidate["speaker"]["name"]):
        raise SystemExit("Switch on the checked calibration and use the same speaker and microphone.")
    volume = sink_volume_db(listening_sink(original))
    if previous.get("speaker_volume_db") is None or abs(previous["speaker_volume_db"] - volume) > 0.5:
        raise SystemExit("The last check was made at another volume. Check this calibration again first.")
    refuse_playing_speakers([original["speaker"]["name"]])
    # The check measures linear filters only. Keep both sound effects off throughout.
    controls = graph_controls(candidate["fit"], sink_volume_db=volume)
    node = tuning_node_id()
    live = live_controls(node) if node is not None else {}
    if not controls.keys() <= live.keys():
        raise SystemExit("Cannot read the active EQ. The current calibration was kept.")
    saved = {k: live[k] for k in controls}
    try:
        if not apply_controls_live(controls):
            raise SystemExit("Could not test the proposed filters.")
        measurement_progress("Checking the proposed filters with the same microphone…")
        trial = measure_check(candidate)
    finally:
        if tuning_node_id() != node or not apply_controls_live(saved):
            activate_profile(original)
    return compare_checks(previous, trial), trial


def verify_calibration():
    profile = load_profile(PROFILE)
    if profile is None:
        raise SystemExit("No calibration is installed, so there is nothing to check.")
    return finish_check(profile, measure_check(profile))


@contextlib.contextmanager
def shelf_at_volume(fit, volume_db):
    """Set the bass shelf for the volume being measured at, as the tracker would.

    The tracker waits for the state lock while a check runs.  Yields the
    fraction of the shelf that is audible, or None without a moving shelf.
    """
    wanted = dynamic_bass_controls(fit, volume_db)
    if not wanted:
        yield None
        return
    node = tuning_node_id()
    live = live_controls(node) if node is not None else {}
    if not wanted.keys() <= live.keys() or not apply_controls_live(wanted):
        raise SystemExit("Cannot set the bass for the check. Try the check again.")
    try:
        yield wanted["bs_l:Gain"] / fit["bass_shelf"]["gain_db"]
    finally:
        apply_controls_live({name: live[name] for name in wanted})


def measure_check(profile):
    """Check the calibration from the same base volume as every measurement."""
    refuse_unready_check(profile)
    with speakers_at_base([listening_sink(profile), VIRTUAL_SINK]):
        return _measure_check(profile)


def refuse_unready_check(profile):
    """What a check needs, asked before a volume is touched or a sound is made."""
    if not service_active():
        raise SystemExit("The tuning is not running; switch the calibration on first.")
    if graph_kind() != "calibrator" or running_target() != profile["speaker"]["name"]:
        raise SystemExit("Switch back to this calibration on its original speakers before checking.")
    if compare_state()["bypass"]:
        raise SystemExit(
            "The calibration is switched off, so a check would measure the plain "
            "speakers. Switch it on and try again."
        )
    if not any(item.get("name") == VIRTUAL_SINK for item in pactl_json("sinks")):
        raise SystemExit("The calibrated output is not present; switch the calibration on first.")
    mic = profile["microphone"]
    if not any(item["name"] == mic["name"] for item in microphones()):
        raise SystemExit(
            "The check needs the microphone this calibration was made with "
            f"({label(mic)}), and it is not connected."
        )


def _measure_check(profile):
    """Measure through the corrected output and compare it with the fit.

    Always with the microphone the calibration was made with, on the same
    channels and through the same correction file.  A check with another
    microphone measures the difference between two microphones, not between
    the speakers and the plan, so there is no way to ask for one.
    """
    load_dsp()
    volume = sink_volume_db(listening_sink(profile))
    mic = profile["microphone"]
    channel = parse_channel_selection(mic.get("channel", 0))
    calibration_file = mic.get("calibration_file")
    # The one measurement that is deliberately made through the correction,
    # but never through the add-on that invents frequencies.
    shelf_fraction = 1.0
    if dynamic_bass_controls(profile["fit"], 0):
        node = tuning_node_id()
        live = live_controls(node) if node is not None else {}
        gain = live.get("bs_l:Gain")
        if gain is None or gain != live.get("bs_r:Gain"):
            raise SystemExit("Cannot read the current bass setting. Try the check again.")
        shelf_fraction = min(1.0, max(0.0, gain / profile["fit"]["bass_shelf"]["gain_db"]))
    with shelf_at_volume(profile["fit"], volume) as at_volume, added_sound_silenced() as muted:
        shelf_fraction = at_volume if at_volume is not None else shelf_fraction
        node_before = tuning_node_id()
        measurement = capture_measurement(
            VIRTUAL_SINK, mic["name"], channel, calibration_file,
            # The level default belongs to the real speakers behind the filter.
            level_sink=profile["speaker"]["name"],
            sweeps=VERIFICATION_SWEEPS, recording=VERIFICATION_RECORDING,
        )
        if node_before is None or tuning_node_id() != node_before:
            raise ValueError("The audio output changed during the check. Retry with the same speakers.")
    measurement["measured_through"] = {
        "sink": VIRTUAL_SINK, "corrected": True, "bass_enhancer_muted": bool(muted),
    }
    quality = measurement["quality"]
    channels = measurement.get("channels", [])
    snr = (
        np.min(np.vstack([
            np.asarray(item["snr_db"], dtype=float) for item in channels if "snr_db" in item
        ]), axis=0).tolist()
        if channels and all("snr_db" in item for item in channels) else None
    )
    checked_fit = fit_as_checked(profile, shelf_fraction)
    positions = profile["measurement"].get("positions")
    report = verification_report(
        measurement["frequency_hz"],
        measurement["level_dbfs"],
        snr,
        checked_fit,
        profile["measurement"]["frequency_hz"],
    )
    report.update({
        "bass_enhancer_muted": measurement["measured_through"]["bass_enhancer_muted"],
        "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "profile_created_at": profile.get("created_at"),
        "shelf_fraction": shelf_fraction,
        "profile_bass": profile.get("bass", "normal"),
        "profile_loudness": profile.get("loudness", "protected"),
        "speaker_volume_db": volume,
        "profile_label": profile_summary_of(profile)["label"],
        "plugin_version": plugin_version(),
        "measurement_quality": quality,
        "level_search": measurement.get("level_search"),
        "stale": False,
    })
    if positions:
        report["position"] = "center"
    if not quality["accepted"]:
        report["verdict"] = "inconclusive"
        report["notes"] = [
            "The check itself did not measure cleanly, so it says nothing about the "
            "calibration."
        ] + list(quality["failures"])
    if report["verdict"] != "inconclusive":
        report["score"] = share.local_score(profile, report)
    return report


def archived_microphones():
    """Which kinds of microphone have a measurement kept, without the curves.

    The status is read on every panel refresh, so this stays a couple of names
    and dates; the curves themselves are asked for only when they are drawn.
    """
    found = {}
    for kind in ("internal", "external"):
        try:
            raw = read_text_bounded(MICROPHONE_ARCHIVE / f"{kind}.json")
        except OSError:
            continue
        if not raw:
            continue
        try:
            record = parse_json(raw)
        except ValueError:
            continue
        found[kind] = {
            "microphone": short_label(record.get("microphone")),
            # Empty for a record from before the name was kept; the panel
            # then falls back to the label.
            "name": short_label(record.get("microphone_name") or "", 200) or "",
            "created_at": short_label(record.get("created_at"), 40),
            "verdict": safe_verdict(record.get("verdict")),
            "warnings": [short_label(text, 200) or "" for text in
                         list(record.get("warnings") or [])[:4] if isinstance(text, str)],
            "calibrated": bool(record.get("calibration_file")),
        }
    return found


# ---- sharing a calibration ---------------------------------------------------
# A calibration is specific to one model's speakers.  An export therefore
# carries the machine it was made on, in the DMI fields Omarchy's own speaker
# tunings are keyed on, and the speaker device; a load says so plainly when
# they differ from this machine's, and never silently.
SHARE_FORMAT = "omarchy-speaker-calibration/1"
SHARE_SUFFIX = ".speaker-calibration.json"
SHARE_LIMIT_BYTES = 1 << 20
SHARE_PROFILE_LIMIT_BYTES = 200_000
SHARE_DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}(T[0-9:.]{5,15}([+-]\d{2}:\d{2}|Z)?)?")
SHARE_LIST_LIMIT = 12
SHARE_SCAN_LIMIT = 5000
SHARE_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,150}")
DMI_FIELDS = ("sys_vendor", "product_name", "product_version", "product_sku", "board_name")
DMI_PLACEHOLDERS = {
    "", "to be filled by o.e.m.", "default string", "system product name",
    "system version", "system manufacturer", "not specified", "not applicable",
    "none", "n/a", "unknown", "type1productconfigid", "0123456789",
}
# The envelope every shared filter has to fit in, whatever the file says about
# its own limits: the protection the optimizer works under, with a margin.
SHARE_FILTER_LIMIT = 12
SHARE_GAIN_DB = (-18.0, 6.0)
SHARE_FREQUENCY_HZ = (20.0, 20000.0)
SHARE_Q = (0.1, 20.0)
SHARE_HIGHPASS_HZ = (10.0, 400.0)
SHARE_HIGHPASS_Q = (0.3, 2.0)
SHARE_TRIM_DB = 6.0
SHARE_INPUT_GAIN = (0.05, 2.0)
SHARE_ARRAY_LIMIT = 4096
SHARE_TEXT_LIMIT = 400
SHARE_DEPTH_LIMIT = 10
SHARE_KEYS_LIMIT = 200
SHARE_FILTER_TYPES = ("peaking", "lowshelf", "highshelf")


def share_directory():
    """Where exports go and where shared files are looked for: Downloads."""
    for candidate in (os.environ.get("XDG_DOWNLOAD_DIR"), str(Path.home() / "Downloads")):
        if candidate and Path(candidate).is_dir():
            return Path(candidate)
    return DATA / "shared"


# ---- the public registry -----------------------------------------------------------
# Calibrations people chose to share, filed by machine model in a public
# repository.  Two rules hold everything here together.  Nothing goes out or
# comes in without a press that says so: looking up needs a yes that was given
# once, sharing needs the Share button.  And what comes in is data: one fixed
# HTTPS origin, no credentials, no redirects, a size limit on every read, and
# the same validation as a file someone handed over.
REGISTRY_STATE = DATA / "registry.json"
REGISTRY_CACHE = DATA / "registry-cache.json"
REGISTRY_FETCH_LIMIT = 300_000
REGISTRY_TIMEOUT_SECONDS = 8.0
REGISTRY_CACHE_SECONDS = 24 * 3600
REGISTRY_ROWS_LIMIT = 50
REGISTRY_PATH = re.compile(r"(?:index/[a-z0-9-]{1,60}/[a-z0-9-]{1,60}\.json"
                           r"|profiles/[a-z0-9-]{1,60}/[a-z0-9-]{1,60}/[0-9a-z-]{1,80}\.json)")
REGISTRY_ID = re.compile(r"\d{4}-\d{2}-\d{2}-(?:builtin|external|calibrated)-[0-9a-f]{10}")
REGISTRY_KINDS = ("built-in microphone", "external microphone", "calibrated measuring microphone")
GH = "/usr/bin/gh"
GH_TIMEOUT_SECONDS = 30
ISSUE_URL = re.compile(rf"https://github\.com/{re.escape(share.REGISTRY_REPOSITORY)}/issues/(\d{{1,9}})")


def registry_state():
    try:
        state = json.loads(read_text_bounded(REGISTRY_STATE, 16384, missing_ok=True) or "{}")
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(state, dict):
        return {}
    kept = {"lookup": state.get("lookup") if state.get("lookup") in ("allowed", "declined") else None,
            "uploads": {}}
    uploads = state.get("uploads") if isinstance(state.get("uploads"), dict) else {}
    for identifier, url in list(uploads.items())[:20]:
        if isinstance(identifier, str) and REGISTRY_ID.fullmatch(identifier) and isinstance(url, str) \
                and ISSUE_URL.fullmatch(url):
            kept["uploads"][identifier] = url
    # Which calibration in the list each upload was shared from, so the panel
    # can offer the registry's copy back once that calibration is gone.
    sources = state.get("upload_sources") if isinstance(state.get("upload_sources"), dict) else {}
    kept["upload_sources"] = {identifier: source for identifier, source in sources.items()
                              if identifier in kept["uploads"] and isinstance(source, str)
                              and LIBRARY_ID.fullmatch(source)}
    return kept


def uploads_listed(state):
    """One's own uploads whose calibration is still in the list.

    An upload recorded before its source was kept counts as listed, which is
    how every upload was treated before.
    """
    try:
        listed = {entry["id"] for entry in library_entries()}
    except (OSError, SystemExit):
        return list(state.get("uploads", {}))
    sources = state.get("upload_sources", {})
    return [identifier for identifier in state.get("uploads", {})
            if identifier not in sources or sources[identifier] in listed]


def write_registry_state(**changes):
    state = {**registry_state(), **changes}
    secure_directory(DATA)
    write_atomic(REGISTRY_STATE, json.dumps(state) + "\n")
    return state


def registry_fetch(path):
    """One file of the registry: its text, or None when there is no such file.

    HTTPS to the one origin compiled into the plugin, without credentials,
    cookies or a proxy from the environment, refusing every redirect, with one
    deadline for the whole transfer and a size limit read one byte past.
    """
    import ssl
    import urllib.error
    import urllib.request

    if not REGISTRY_PATH.fullmatch(path):
        raise SystemExit("That is not a path in the registry.")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect,
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    request = urllib.request.Request(share.REGISTRY_ORIGIN + path, headers={
        "User-Agent": f"omarchy-speaker-calibrator/{plugin_version()}", "Accept": "application/json"})
    import threading
    outcome = {}

    def transfer():
        try:
            with opener.open(request, timeout=REGISTRY_TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    outcome["data"] = None
                    return
                data = bytearray()
                while len(data) <= REGISTRY_FETCH_LIMIT:
                    # read1 returns what has arrived; read would wait for the whole count.
                    chunk = response.read1(min(65536, REGISTRY_FETCH_LIMIT + 1 - len(data)))
                    if not chunk:
                        break
                    data += chunk
                outcome["data"] = data
        except urllib.error.HTTPError as error:
            if error.code == 404:
                outcome["data"] = None
            else:
                outcome["error"] = f"The registry answered with an error ({int(error.code)})."
        except Exception as error:       # noqa: BLE001 - whatever went wrong, it is not "no such file"
            outcome["error"] = f"The registry could not be reached ({type(error).__name__})."

    # A socket timeout is per operation and does not cover looking the name
    # up, so a slow resolver or a peer that trickles would hold this open for
    # as long as it liked.  The transfer runs beside a clock instead: when the
    # time is up the answer is no, and the thread ends with this process.
    worker = threading.Thread(target=transfer, daemon=True)
    worker.start()
    worker.join(REGISTRY_TIMEOUT_SECONDS)
    if worker.is_alive():
        raise SystemExit("The registry took too long to answer.")
    if "error" in outcome:
        raise SystemExit(outcome["error"])
    if "data" not in outcome:
        raise SystemExit("The registry could not be reached.")
    data = outcome["data"]
    if data is None:
        return None
    if len(data) > REGISTRY_FETCH_LIMIT:
        raise SystemExit("The registry sent more than any of its files should hold.")
    return data.decode("utf-8", "replace")


def _number_or_none(value):
    return value if _finite(value) else None


def valid_index_rows(document, ours):
    """The rows of a machine's index that can be trusted to be shown, best first."""
    rows = document.get("profiles") if isinstance(document, dict) else None
    kept = []
    for row in rows[:REGISTRY_ROWS_LIMIT] if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        identifier = row.get("id")
        if not isinstance(identifier, str) or not REGISTRY_ID.fullmatch(identifier):
            continue
        if row.get("microphone_kind") not in REGISTRY_KINDS:
            continue
        hardware = row.get("hardware") if isinstance(row.get("hardware"), dict) else {}
        hardware = {field: share.hardware_text(hardware.get(field)) for field in share.HARDWARE_FIELDS}
        tier = share.match_tier(hardware, ours)
        if tier < 2:
            continue                 # another product's calibration has no business in this machine's index
        checked = row.get("verification") if isinstance(row.get("verification"), dict) else None
        score = row.get("score")
        votes = row.get("votes")
        issue = row.get("issue")
        kept.append({
            "id": identifier, "microphone_kind": row["microphone_kind"], "tier": tier,
            "created_at": row.get("created_at") if isinstance(row.get("created_at"), str)
            and share.DATE.fullmatch(row["created_at"]) else "",
            "score": int(score) if _finite(score) and 0 <= score <= 100 else 0,
            "votes": int(votes) if _finite(votes) and 0 <= votes <= 100000 else 0,
            "issue": int(issue) if _finite(issue) and 0 < issue < 10 ** 9 else None,
            "filters": int(row["filters"]) if _finite(row.get("filters")) and 0 <= row["filters"] <= 64 else None,
            "error_before_db": _number_or_none(row.get("error_before_db")),
            "error_after_db": _number_or_none(row.get("error_after_db")),
            "checked": checked.get("verdict") if checked and checked.get("verdict") in ("pass", "warning", "fail") else None,
            "checked_before_db": _number_or_none(checked.get("target_error_before_db")) if checked else None,
            "checked_after_db": _number_or_none(checked.get("target_error_after_db")) if checked else None,
            "sku": hardware["product_sku"],
        })
    kept.sort(key=lambda row: (-row["tier"], -row["score"]))
    return kept


def registry_lookup(refresh=False):
    """Calibrations shared for this machine's model.  Asks the registry at most once a day."""
    state = registry_state()
    ours = hardware_id()
    model = "/".join(share.hardware_key(ours))
    if state.get("lookup") != "allowed":
        return {"consent": state.get("lookup"), "model": model, "profiles": [], "checked_at": None}
    cached = None
    try:
        cached = json.loads(read_text_bounded(REGISTRY_CACHE, REGISTRY_FETCH_LIMIT, missing_ok=True) or "null")
    except (OSError, ValueError, RecursionError):
        cached = None
    fresh = (isinstance(cached, dict) and cached.get("model") == model
             and _finite(cached.get("checked_at")) and 0 <= time.time() - cached["checked_at"] < REGISTRY_CACHE_SECONDS)
    if not fresh or refresh:
        text = registry_fetch(share.index_path(ours))
        try:
            document = json.loads(text) if text else {}
        except (ValueError, RecursionError):
            raise SystemExit("The registry's list for this machine cannot be read.")
        cached = {"model": model, "checked_at": time.time(), "document": document}
        secure_directory(DATA)
        write_atomic(REGISTRY_CACHE, json.dumps(cached) + "\n")
    return {"consent": "allowed", "model": model, "label": ours["label"],
            "profiles": valid_index_rows(cached.get("document"), ours),
            "checked_at": cached.get("checked_at"), "uploads": state.get("uploads", {}),
            "uploads_listed": uploads_listed(state)}


def registry_cached():
    """What the last lookup found, without asking anyone: for the status the panel polls."""
    state = registry_state()
    found = {"consent": state.get("lookup"), "profiles": [],
             "uploads": state.get("uploads", {}), "uploads_listed": uploads_listed(state)}
    if state.get("lookup") != "allowed":
        return found
    try:
        cached = json.loads(read_text_bounded(REGISTRY_CACHE, REGISTRY_FETCH_LIMIT, missing_ok=True) or "null")
    except (OSError, ValueError, RecursionError):
        return found
    ours = hardware_id()
    if isinstance(cached, dict) and cached.get("model") == "/".join(share.hardware_key(ours)):
        found["profiles"] = valid_index_rows(cached.get("document"), ours)
        found["checked_at"] = cached.get("checked_at") if _finite(cached.get("checked_at")) else None
    return found


def registry_load(identifier):
    """Fetch one shared calibration for this machine's model and play it."""
    if not isinstance(identifier, str) or not REGISTRY_ID.fullmatch(identifier):
        raise SystemExit("That is not the name of a calibration in the registry.")
    if registry_state().get("lookup") != "allowed":
        raise SystemExit("Looking online has not been allowed on this machine.")
    vendor, product = share.hardware_key(hardware_id())
    # The path is built from this machine's own model, never taken from the index.
    text = registry_fetch(f"profiles/{vendor}/{product}/{identifier}.json")
    if text is None:
        raise SystemExit("That calibration is not in the registry any more.")
    try:
        payload = valid_shared_payload(json.loads(text))
    except ValueError as error:
        raise SystemExit(f"That calibration cannot be loaded: {error}.")
    except (RecursionError, OverflowError, TypeError, AttributeError, KeyError):
        raise SystemExit("That calibration is not a shared calibration file.")
    return adopt_shared_payload(payload, f"{identifier}{SHARE_SUFFIX}", registry=identifier)


def public_profile(profile=None):
    """What Share would upload for the calibration that is playing: (payload, identifier, text).

    The profile is read once, here or by the caller, so the measurements and
    the check that travels with them are of one and the same calibration.
    """
    if profile is None:
        profile = load_profile(PROFILE)
    if profile is None:
        raise SystemExit("No calibration is installed, so there is nothing to share.")
    payload, _, _ = shared_payload(profile)
    verification = None
    try:
        checked = json.loads(read_text_bounded(VERIFICATION, 1 << 20, missing_ok=True) or "null")
    except (OSError, ValueError, RecursionError):
        checked = None
    if isinstance(checked, dict) and verification_matches(checked, profile):
        verification = checked
    try:
        public = share.public_payload(payload, verification)
        return public, share.profile_id(public), share.encode_submission(public)
    except share.NotAPublicProfile as error:
        raise SystemExit(f"This calibration cannot be shared: {error}.")


GH_OUTPUT_LIMIT_BYTES = 65536
# What the GitHub tool is started with, and nothing else.  It holds the user's
# token, so it does not inherit a PATH, a GH_HOST, a GH_TOKEN, a proxy or a
# GIT_DIR from whatever started the shell: it finds its own sign-in through the
# home directory and the session keyring, and talks to github.com.
GH_ENVIRONMENT_KEPT = ("HOME", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG")


# The plugin never asks the GitHub tool for its token and the tool does not
# print it.  This is for the day a version of it, a debug setting or an error
# from a server does: whatever the tool said is shown in the panel and ends up
# in the journal, so anything shaped like a GitHub credential is blanked first.
CREDENTIAL_SHAPES = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|(?i:bearer|token|authorization:?)\s+[A-Za-z0-9._~+/=-]{20,}")


def without_credentials(text):
    return CREDENTIAL_SHAPES.sub("[credential removed]", str(text or ""))


class ToolFailed(Exception):
    pass


def gh_environment():
    env = {key: os.environ[key] for key in GH_ENVIRONMENT_KEPT if os.environ.get(key)}
    env.update(PATH="/usr/bin:/bin", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1",
               GH_HOST="github.com")
    return env


def run_bounded(argv, *, input_text=None, env=None, seconds=GH_TIMEOUT_SECONDS, limit=GH_OUTPUT_LIMIT_BYTES):
    """Run a tool under one deadline, with a ceiling on what it may say, in a group that is cleaned up.

    Returns (returncode, stdout, stderr).  Output is read as it arrives and
    counted before it is kept, so a tool that talks without end is stopped
    instead of being remembered; the deadline is for the whole run, and the
    whole process group is ended and reaped however the run ends.
    """
    import selectors
    deadline = time.monotonic() + seconds
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, close_fds=True,
                                start_new_session=True)
    except OSError as error:
        raise ToolFailed(type(error).__name__)
    kept = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    pending = memoryview((input_text or "").encode("utf-8"))
    failure = None
    try:
        with selectors.DefaultSelector() as selector:
            for stream in kept:
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ)
            if input_text is not None:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE)
            while selector.get_map():
                left = deadline - time.monotonic()
                if left <= 0:
                    failure = "it took too long"
                    break
                for key, _ in selector.select(min(left, 1.0)):
                    stream = key.fileobj
                    if stream is proc.stdin:
                        try:
                            pending = pending[os.write(stream.fileno(), pending[:65536]):]
                        except BlockingIOError:
                            continue
                        except OSError:
                            pending = pending[:0]
                        if not len(pending):
                            selector.unregister(stream)
                            stream.close()
                        continue
                    try:
                        chunk = os.read(stream.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(stream)
                        continue
                    kept[stream] += chunk
                    if sum(len(data) for data in kept.values()) > limit:
                        failure = "it said more than it should"
                        break
                if failure:
                    break
            if failure is None:
                try:
                    proc.wait(timeout=max(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    failure = "it took too long"
    finally:
        # The whole group, whatever happened: a tool that started helpers leaves none behind.
        for signal_number, grace in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 2.0)):
            if proc.poll() is not None and failure is None:
                break
            try:
                os.killpg(proc.pid, signal_number)
            except (ProcessLookupError, PermissionError):
                break
            try:
                proc.wait(timeout=grace)
                break
            except subprocess.TimeoutExpired:
                continue
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
    if failure:
        raise ToolFailed(failure)
    return proc.returncode, kept[proc.stdout].decode("utf-8", "replace"), kept[proc.stderr].decode("utf-8", "replace")


GH_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")


def gh_account():
    """The GitHub account an upload would be published under, or None when not signed in.

    A machine can hold several sign-ins, a private and a work one, and only
    one is active.  The name comes from GitHub itself, so what the user agrees
    to is the account the issue will carry.
    """
    if not Path(GH).exists():
        return None
    try:
        returncode, stdout, _ = run_bounded(
            [GH, "api", "user", "--hostname", "github.com", "--jq", ".login"], env=gh_environment())
    except ToolFailed:
        return None
    login = stdout.strip()
    return login if returncode == 0 and GH_LOGIN.fullmatch(login) else None


SHARE_DIGEST = re.compile(r"[0-9a-f]{64}")


def share_title(public):
    return f"Calibration for {public['hardware']['label']} ({public['public']['microphone_kind']})"


def share_digest(public, text):
    """A name for exactly what sharing publishes: the title and the profile, to the byte."""
    return hashlib.sha256((share_title(public) + "\n" + text).encode("utf-8")).hexdigest()


def share_submission():
    """The calibration that is playing as it would be published, read once.

    Everything a share does after this (asking, holding the answer to what
    was asked, sending, remembering) works from this one reading.  The profile
    on disk is not looked at again, so another calibration that starts playing
    meanwhile changes nothing about what goes out.
    """
    profile = load_profile(PROFILE)
    if profile is None:
        raise SystemExit("No calibration is installed, so there is nothing to share.")
    public, identifier, text = public_profile(profile)
    source = profile.get("library_id")
    return {"public": public, "id": identifier, "text": text, "title": share_title(public),
            "digest": share_digest(public, text),
            "source": source if isinstance(source, str) and LIBRARY_ID.fullmatch(source) else None}


def share_status():
    """What Share can do here, and what it would send; asks nobody anything."""
    public, identifier, text = public_profile()
    state = registry_state()
    account = gh_account()
    return {
        "id": identifier, "digest": share_digest(public, text), "name": public["name"], "bytes": len(text),
        "microphone_kind": public["public"]["microphone_kind"],
        "checked": (public["public"].get("verification") or {}).get("verdict"),
        "score": share.objective_score(public),
        "one_press": account is not None, "account": account,
        "uploaded": state.get("uploads", {}).get(identifier),
        "registry": f"https://github.com/{share.REGISTRY_REPOSITORY}",
    }


def share_upload(account, submission):
    """Submit a calibration to the registry through the user's own GitHub sign-in.

    ``submission`` is the one reading of the calibration the user was asked
    about (``share_submission``): that is what is sent, whatever is playing by
    now.  ``account`` is the one the user agreed to publish under; when
    another is signed in by now, nothing is sent.
    The `gh` tool does the signing in and holds the token; this process never
    sees it.  The profile goes to it on standard input.
    """
    public, identifier, text = submission["public"], submission["id"], submission["text"]
    state = registry_state()
    if identifier in state.get("uploads", {}):
        return {"url": state["uploads"][identifier], "id": identifier,
                "message": "This calibration is already shared."}
    current = gh_account()
    if current is None:
        raise SystemExit("The GitHub tool is not signed in here; use Share via the browser instead.")
    if current != account:
        raise SystemExit(f"The GitHub account signed in here is now {current}, so nothing was sent. "
                         "Press Share again to see and agree to that.")
    body = ("Shared from the Omarchy Speaker Calibrator panel.\n\n### Profile\n\n```text\n" + text + "\n```\n")
    # What is published is numbers and a handful of fixed words.  Should anything
    # shaped like a credential ever be in it, nothing is sent.
    if CREDENTIAL_SHAPES.search(json.dumps(public)):
        raise SystemExit("This calibration holds something shaped like a credential, so it was not sent.")
    try:
        # The host is part of the repository's name here, so no setting of the tool's can send it elsewhere.
        returncode, stdout, stderr = run_bounded(
            [GH, "issue", "create", "--repo", f"github.com/{share.REGISTRY_REPOSITORY}",
             "--title", submission["title"],
             "--body-file", "-"],
            input_text=body, env=gh_environment())
    except ToolFailed as error:
        raise SystemExit(f"The upload did not finish: {error}.")
    found = ISSUE_URL.search(stdout[-2000:])
    if returncode != 0 or not found:
        raise SystemExit("GitHub did not accept the upload: "
                         + (short_label(without_credentials(stderr[-600:])[-300:], 300) or "no reason given"))
    uploads = dict(list(state.get("uploads", {}).items())[-19:])
    uploads[identifier] = found.group(0)
    sources = {key: value for key, value in state.get("upload_sources", {}).items() if key in uploads}
    if submission["source"]:
        sources[identifier] = submission["source"]
    write_registry_state(uploads=uploads, upload_sources=sources)
    return {"url": found.group(0), "id": identifier,
            "message": "Shared. It is checked and published within a minute or two; the link shows how it went."}


def share_press(confirmed=False, account=None, digest=None):
    """Everything the Share button does, decided on the press and never before it.

    The first press answers with what would be sent and under which GitHub
    account, and sends nothing; only agreeing to exactly that shares.  The
    answer names the content by its digest, and agreeing hands that digest
    back with the account: when either is no longer what this press finds,
    nothing is sent and the question is put again, about what it finds now.
    The calibration is read once per press, and what was compared is what goes
    out.  It asks for every calibration, because each one is published for
    good and the signed-in account can have changed since the last.  With the
    GitHub tool signed in that is an upload, otherwise the profile goes to the
    clipboard for the registry's form.  Even asking the tool whether it is
    signed in reaches GitHub, which is why none of this runs when the panel
    merely opens.
    """
    submission = share_submission()
    public, identifier = submission["public"], submission["id"]
    state = registry_state()
    if identifier in state.get("uploads", {}):
        return {"state": "uploaded", "url": state["uploads"][identifier], "id": identifier,
                "message": "This calibration is already shared."}
    current = gh_account()
    one_press = current is not None
    same_account = (account or None) == current
    same_content = isinstance(digest, str) and SHARE_DIGEST.fullmatch(digest) is not None \
        and digest == submission["digest"]
    if not confirmed or not same_account or not same_content:
        question = {"state": "confirm", "one_press": one_press, "account": current, "id": identifier,
                    "digest": submission["digest"], "name": public["name"],
                    "score": share.objective_score(public), "words": share.score_words(public),
                    "band": share.score_band(share.objective_score(public)),
                    "checked": (public["public"].get("verification") or {}).get("verdict")}
        if confirmed and same_account:
            question["message"] = ("The calibration changed after you were asked, so nothing was sent. "
                                   "Agree again to share it as it is now.")
        return question
    if one_press:
        return {"state": "uploaded", **share_upload(current, submission)}
    return {"state": "browser", **share_for_browser(submission)}


def share_for_browser(submission):
    """The browser way: the profile on the clipboard and the address of the form to paste it into.

    ``submission`` is the reading the user agreed to, as for an upload.
    """
    import urllib.parse
    try:
        subprocess.run(["/usr/bin/wl-copy"], input=submission["text"], text=True, timeout=10, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise SystemExit("The profile could not be put on the clipboard.")
    return {"id": submission["id"],
            "url": f"https://github.com/{share.REGISTRY_REPOSITORY}/issues/new?"
                   + urllib.parse.urlencode({"template": "profile.yml", "title": submission["title"]}),
            "message": "The profile is on the clipboard. Paste it into the form that opens, and submit."}


def dmi_value(field):
    try:
        raw = read_text_bounded(Path("/sys/class/dmi/id") / field, 4096,
                                errors="ignore", allow_root=True)
    except (OSError, UnsafeFile):
        return ""
    value = short_label((raw or "").strip()) or ""
    return "" if value.lower() in DMI_PLACEHOLDERS else value


def hardware_id():
    """This machine, as the firmware describes it."""
    info = {field: dmi_value(field) for field in DMI_FIELDS}
    label = " ".join(part for part in (info["sys_vendor"], info["product_name"]) if part)
    return {**info, "label": label or "this machine"}


def hardware_matches(theirs, ours):
    """Same model: the SKU when both sides have one, else vendor and product."""
    theirs, ours = theirs or {}, ours or {}
    if theirs.get("product_sku") and ours.get("product_sku"):
        return theirs["product_sku"] == ours["product_sku"]
    if not theirs.get("product_name"):
        return False
    key = lambda info: ((info.get("sys_vendor") or "").lower(), (info.get("product_name") or "").lower())
    return key(theirs) == key(ours)


def write_shared(name, text, subdirectory=None):
    """Publish a shareable file in Downloads without touching the folder itself.

    ``write_atomic`` tightens its directory to 0700, which is right for the
    plugin's own state and wrong for a folder the user shares with a browser,
    so this does the same exclusive-temporary-then-rename dance by hand and
    leaves the folder's mode alone.  The file is 0644: it is meant to be
    handed around.
    """
    directory = share_directory()
    if directory == DATA / "shared":
        destination = directory / subdirectory / name if subdirectory else directory / name
        write_atomic(destination, text, mode=0o644)
        return destination
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(dfd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise UnsafeFile(f"refusing to write into {directory}: not a directory of ours")
        if subdirectory:
            # One level down, created if missing and checked on its descriptor
            # like the folder above it; never followed through a symlink.
            try:
                os.mkdir(subdirectory, 0o755, dir_fd=dfd)
            except FileExistsError:
                pass
            sub = os.open(subdirectory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
            os.close(dfd)
            dfd = sub
            directory = directory / subdirectory
            info = os.fstat(dfd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                raise UnsafeFile(f"refusing to write into {directory}: not a directory of ours")
        temporary = f".{name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o644, dir_fd=dfd)
        try:
            os.fchmod(fd, 0o644)
            view = memoryview(text.encode("utf-8"))
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
            os.rename(temporary, name, src_dir_fd=dfd, dst_dir_fd=dfd)
            os.fsync(dfd)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=dfd)
            except OSError:
                pass
            raise
        finally:
            os.close(fd)
    finally:
        os.close(dfd)
    return directory / name


def export_profile():
    """The calibration that is playing, as one file to hand to someone, with its graph."""
    payload, name, slug = shared_payload()
    hardware = payload["hardware"]
    path = write_shared(f"{slug or 'calibration'}{SHARE_SUFFIX}", json.dumps(payload, indent=1) + "\n")
    graph = None
    try:
        # Drawn from the public form, so the picture shows what a stranger would get.
        graph = write_shared(f"{slug or 'calibration'}.svg", share.render_svg(share.public_payload(payload)))
    except share.NotAPublicProfile:
        pass
    return {
        "file": path.name, "graph": graph.name if graph else None, "directory": str(path.parent), "name": name,
        "hardware": {key: hardware.get(key) for key in DMI_FIELDS + ("label",)},
        "message": f"Saved {path.name}" + (" and its graph" if graph else "") + f" in {path.parent}. Hand that "
                   "file to someone with the same machine; dropped into their Downloads folder, it shows up "
                   "in their panel.",
    }


def shared_payload(profile=None):
    """The calibration that is playing as a shared document: (payload, name, slug)."""
    if profile is None:
        profile = load_profile(PROFILE)
    if profile is None:
        raise SystemExit("No calibration is installed, so there is nothing to share.")
    hardware = hardware_id()
    kind = MICROPHONE_KIND_LABELS[microphone_kind(profile)]
    day = str(profile.get("created_at", ""))[:10] or dt.date.today().isoformat()
    name = f"{hardware['label']} · {kind} · {day}"
    shared = dict(profile)
    # Where it sits in this machine's list is this machine's business: an id
    # carried along would make the file pass for the entry it came from.
    for key in ("activation", "installed", "imported") + LIBRARY_KEYS:
        shared.pop(key, None)
    mic = dict(shared.get("microphone") or {})
    # The correction file is a path on the exporting machine; only whether
    # there was one travels.
    mic["calibration_file"] = bool(mic.get("calibration_file"))
    # A USB device's node name carries its serial number; the description says
    # what kind of microphone it was, which is all the other side needs.
    mic.pop("name", None)
    shared["microphone"] = mic
    # The measurement remembers the same correction file by its full path.
    measurement = dict(shared.get("measurement") or {})
    if isinstance(measurement.get("microphone_calibration"), dict):
        measurement["microphone_calibration"] = {
            key: value for key, value in measurement["microphone_calibration"].items() if key != "path"
        }
    if measurement:
        shared["measurement"] = measurement
    speaker = profile.get("speaker") or {}
    payload = {
        "format": SHARE_FORMAT,
        "name": name,
        "exported_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "plugin_version": plugin_version(),
        "hardware": {**hardware, "speaker": speaker.get("name"),
                     "speaker_description": short_label(speaker.get("description"))},
        "profile": shared,
    }
    slug = re.sub(r"[^a-z0-9]+", "-", f"{hardware['label']} {kind} {day}".lower()).strip("-")[:80]
    return payload, name, slug


def _finite(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer of four hundred digits
        return False


def _within(value, bounds):
    return _finite(value) and bounds[0] <= float(value) <= bounds[1]


def bounded_copy(value, depth=0):
    """A copy of a document with every string, number, list and dict bounded."""
    if depth > SHARE_DEPTH_LIMIT:
        raise ValueError("nested too deeply")
    if isinstance(value, dict):
        if len(value) > SHARE_KEYS_LIMIT:
            raise ValueError("too many keys")
        return {str(key)[:64]: bounded_copy(item, depth + 1)
                for key, item in value.items() if isinstance(key, str)}
    if isinstance(value, list):
        if len(value) > SHARE_ARRAY_LIMIT:
            raise ValueError("an array is too long")
        return [bounded_copy(item, depth + 1) for item in value]
    if isinstance(value, str):
        return short_label(value, SHARE_TEXT_LIMIT) or ""
    if value is None or isinstance(value, bool) or _finite(value):
        return value
    raise ValueError("a number is not finite")


def _check_section(section, what, gain_bounds=SHARE_GAIN_DB):
    if not isinstance(section, dict):
        raise ValueError(f"{what} is not a filter")
    if not _within(section.get("frequency_hz"), SHARE_FREQUENCY_HZ):
        raise ValueError(f"{what} has a frequency outside {SHARE_FREQUENCY_HZ}")
    if not _within(section.get("q", 0.707), SHARE_Q):
        raise ValueError(f"{what} has a Q outside {SHARE_Q}")
    if not _within(section.get("gain_db", 0.0), gain_bounds):
        raise ValueError(f"{what} has a gain outside {gain_bounds} dB")


def _stage_count(value):
    """One or two as a JSON integer: not true, not 2.0, not "2"."""
    return type(value) is int and value in (1, 2)


def valid_shared_payload(payload):
    """The document a shared file must be, or ValueError saying why not.

    Everything is bounded first, then every value that reaches the filter
    chain is held to the same envelope the optimizer works in.  A file that
    fails is refused, not repaired: a calibration with one value out of range
    is not one to install with that value clamped.
    """
    if not isinstance(payload, dict) or payload.get("format") != SHARE_FORMAT:
        raise ValueError("not a shared calibration file")
    payload = bounded_copy(payload)
    hardware = payload.get("hardware")
    if hardware is None:
        hardware = payload["hardware"] = {}
    if not isinstance(hardware, dict) or not isinstance(hardware.get("speaker"), (str, type(None))):
        raise ValueError("the hardware record is not one this plugin writes")
    profile = payload.get("profile")
    if not isinstance(profile, dict):
        raise ValueError("no calibration inside")
    # The date ends up in an exported vendor tuning, which Omarchy sources as
    # shell, so it is a date or the file is refused.
    if not isinstance(profile.get("created_at"), str) or not SHARE_DATE_PATTERN.fullmatch(profile["created_at"]):
        raise ValueError("the measurement date is not a date")
    # The proposal travels inside every status reply, which the panel caps.
    if len(json.dumps(profile, indent=2)) > SHARE_PROFILE_LIMIT_BYTES:
        raise ValueError("the calibration inside is larger than any this plugin writes")
    # Whatever speaker record the file carries names the exporter's device;
    # the importer decides the speaker from this machine's own list.
    profile.pop("speaker", None)
    fit = profile.get("fit")
    if not isinstance(fit, dict):
        raise ValueError("no filter set")
    filters = fit.get("filters")
    if not isinstance(filters, list) or not 1 <= len(filters) <= SHARE_FILTER_LIMIT:
        raise ValueError(f"between 1 and {SHARE_FILTER_LIMIT} filters are expected")
    for index, item in enumerate(filters, 1):
        if not isinstance(item, dict) or item.get("type", "peaking") not in SHARE_FILTER_TYPES:
            raise ValueError(f"filter {index} has an unknown type")
        _check_section(item, f"filter {index}")
    protection = fit.get("bass_protection")
    if protection is not None and (
        not isinstance(protection, dict)
        or not _within(protection.get("shelf_cap_db"), (0.0, 3.0))
        or not _within(protection.get("taper_start_db"), (-9.0, -1.0))
        or not _within(protection.get("taper_floor", 0.0), (0.0, 1.0))
    ):
        raise ValueError("the bass protection settings are out of range")
    for key in ("bass_shelf", "low_shelf", "high_shelf"):
        if fit.get(key):
            _check_section(fit[key], key)
    highpass = fit.get("highpass")
    if highpass is not None:
        if not isinstance(highpass, dict) or not _within(highpass.get("frequency_hz"), SHARE_HIGHPASS_HZ):
            raise ValueError(f"the high-pass corner is outside {SHARE_HIGHPASS_HZ} Hz")
        if not _within(highpass.get("q", 0.707), SHARE_HIGHPASS_Q):
            raise ValueError("the high-pass Q is out of range")
        if not _stage_count(highpass.get("stages", 1)):
            raise ValueError("the high-pass must have one or two stages")
    if "highpass_hz" in fit and not _within(fit["highpass_hz"], SHARE_HIGHPASS_HZ):
        raise ValueError(f"the high-pass corner is outside {SHARE_HIGHPASS_HZ} Hz")
    # The older spelling of the stage count, read when there is no highpass
    # object: held to the same one or two.
    if "highpass_stages" in fit and not _stage_count(fit["highpass_stages"]):
        raise ValueError("the high-pass must have one or two stages")
    trim = fit.get("channel_trim")
    if trim:
        if not isinstance(trim, dict) or not all(
                _within(trim.get(side, 0.0), (-SHARE_TRIM_DB, SHARE_TRIM_DB)) for side in ("left_db", "right_db")):
            raise ValueError(f"channel trim beyond ±{SHARE_TRIM_DB:.0f} dB")
    if not _within(fit.get("input_gain_linear"), SHARE_INPUT_GAIN):
        raise ValueError("the input gain is missing or out of range")
    quality = profile.get("quality")
    if not isinstance(quality, dict) or quality.get("accepted") is not True:
        raise ValueError("the measurement did not pass its own quality checks")
    quality["verdict"] = safe_verdict(quality.get("verdict"))
    for key, labels, default in (("voicing", VOICING_LABELS, "neutral"), ("bass", BASS_LABELS, "normal"),
                                 ("loudness", LOUDNESS_LABELS, "protected")):
        if profile.get(key) not in labels:
            profile[key] = default
    mic = profile.get("microphone")
    if not isinstance(mic, dict):
        raise ValueError("no microphone record")
    mic["internal"] = bool(mic.get("internal"))
    mic["calibration_file"] = None
    return payload


def local_speaker():
    """The speaker output a loaded calibration is applied to here."""
    current = load_profile(PROFILE)
    if current and (current.get("speaker") or {}).get("name"):
        return current["speaker"]
    # The same list the panel offers: on Apple Silicon the raw speaker device
    # sits behind the sink that carries the speaker protection and must never
    # be played to directly.  The laptop's own speakers come first.
    sinks = sorted(physical_sinks(), key=lambda item: not is_internal_speaker(item.get("name", "")))
    if not sinks:
        raise SystemExit("No speaker output was found on this machine.")
    return {"name": sinks[0]["name"], "description": label(sinks[0])}


def shared_summary(path, ours, sinks, known=None):
    """One row for the panel: what the file is and whether it fits this machine.

    ``known`` is what the list holds: its ids and its entries' filters.  A
    file it already holds, because it was loaded or because it is an export
    of one of its own entries, is marked so the panel can leave it out.
    """
    try:
        raw = read_text_bounded(path, SHARE_LIMIT_BYTES, missing_ok=False)
        payload = valid_shared_payload(json.loads(raw or ""))
    except (OSError, UnsafeFile, ValueError) as error:
        return {"file": path.name, "valid": False,
                "reason": short_label(str(error), SHARE_TEXT_LIMIT) or "cannot be read"}
    except (RecursionError, OverflowError, TypeError, AttributeError, KeyError):
        # A file built to break the parser sits in Downloads until someone
        # deletes it; it must not take the panel's status down with it.
        return {"file": path.name, "valid": False, "reason": "not a shared calibration file"}
    theirs = payload.get("hardware") or {}
    profile = payload["profile"]
    return {
        "file": path.name, "valid": True,
        "name": short_label(payload.get("name")) or path.name,
        "hardware": short_label(theirs.get("label")) or "unknown hardware",
        "created_at": short_label(profile.get("created_at"), 40),
        "microphone": MICROPHONE_KIND_LABELS[microphone_kind(profile)],
        "matches": {"machine": hardware_matches(theirs, ours), "speakers": theirs.get("speaker") in sinks},
        "in_library": _known_to_library(payload, known),
    }


# What makes two calibrations sound different apart from the level switches,
# which are carried over from the playing one on import.
LIBRARY_FINGERPRINT_FIELDS = ("filters", "highpass", "highpass_hz", "channel_trim")


def _library_fingerprint(profile):
    fit = profile.get("fit") or {}
    return json.dumps({field: fit.get(field) for field in LIBRARY_FINGERPRINT_FIELDS}, sort_keys=True, default=str)


def _library_known():
    """The ids in the list and the filters of its entries, for shared_summary.

    A list that cannot be read knows nothing, and the files in Downloads are
    still listed: the status reports the list's trouble on its own.
    """
    ids, filters = set(), set()
    try:
        entries = _read_index() or []
    except (OSError, SystemExit):
        entries = []
    for entry in entries:
        ids.add(entry["id"])
        try:
            profile = load_profile(_entry_file(entry["id"]))
        except (SystemExit, AttributeError):
            profile = None
        if profile is not None:
            filters.add(_library_fingerprint(profile))
    return ids, filters


def _known_to_library(payload, known):
    if not known:
        return False
    ids, filters = known
    profile = payload.get("profile") or {}
    # The id an import of this file gets: see profile_identity.
    identity = profile_identity({"fit": profile.get("fit"),
                                 "imported": {"exported_at": short_label(payload.get("exported_at"), 40)}})
    return identity in ids or _library_fingerprint(profile) in filters


def shared_profiles():
    """Shared calibrations sitting in Downloads, newest first, a dozen at most."""
    directory = share_directory()
    candidates = []
    try:
        with os.scandir(directory) as entries:
            for count, entry in enumerate(entries):
                if count >= SHARE_SCAN_LIMIT:
                    break
                # Only names the import would accept: a row that cannot be loaded is noise.
                if (entry.name.endswith(SHARE_SUFFIX) and SHARE_NAME_PATTERN.fullmatch(entry.name)
                        and entry.is_file(follow_symlinks=False)):
                    candidates.append((entry.stat(follow_symlinks=False).st_mtime, entry.name))
    except OSError:
        return []
    candidates.sort(reverse=True)
    if not candidates:
        return []
    ours = hardware_id()
    sinks = {item.get("name") for item in physical_sinks()}
    known = _library_known()
    return [shared_summary(directory / name, ours, sinks, known) for _, name in candidates[:SHARE_LIST_LIMIT]]


def import_profile(name=None, path=None):
    """Play a shared calibration file and add it to the list.

    What played before stays in the list, one click away.  The last
    measurement is left alone: a refit works on this machine's own recording,
    and has nothing to do with somebody else's calibration.  When the
    hardware differs from this machine the result says so, and when the
    exporting machine's speaker device does not exist here the calibration is
    pointed at this machine's speakers instead.
    """
    if path:
        source = Path(path)
    else:
        if (not name or "/" in name or name in (".", "..") or not name.endswith(SHARE_SUFFIX)
                or not SHARE_NAME_PATTERN.fullmatch(name)):
            raise SystemExit("That is not the name of a shared calibration file.")
        source = share_directory() / name
    try:
        raw = read_text_bounded(source, SHARE_LIMIT_BYTES, missing_ok=False)
        payload = valid_shared_payload(json.loads(raw or ""))
    except FileNotFoundError:
        raise SystemExit(f"{source.name} is not there any more.")
    except (OSError, UnsafeFile) as error:
        raise SystemExit(f"{source.name} cannot be read: {error}")
    except ValueError as error:
        raise SystemExit(f"{source.name} cannot be loaded: {error}.")
    except (RecursionError, OverflowError, TypeError, AttributeError, KeyError):
        raise SystemExit(f"{source.name} is not a shared calibration file.")
    return adopt_shared_payload(payload, source.name)


def adopt_shared_payload(payload, source_name, registry=None):
    """Play a validated shared calibration, pointed at this machine's speakers."""
    ours = hardware_id()
    theirs = payload.get("hardware") or {}
    # The speaker comes from this machine's own list, the one the panel
    # offers, and never from the file: the exporter's device when this machine
    # has one of that name, else this machine's speakers.  The list leaves out
    # the raw device behind a protected speaker sink.
    here = {item.get("name"): item for item in physical_sinks()}
    matches = {"machine": hardware_matches(theirs, ours), "speakers": theirs.get("speaker") in here}
    profile = payload["profile"]
    for key in LIBRARY_KEYS:
        profile.pop(key, None)
    if matches["speakers"]:
        found = here[theirs["speaker"]]
        profile["speaker"] = {"name": checked_sink_name(found["name"]), "description": label(found)}
    else:
        profile["speaker"] = local_speaker()
    # The switches are this machine's, not the exporter's.
    current = load_profile(PROFILE) or {}
    profile["deep_bass"] = current.get("deep_bass", DEEP_BASS_DEFAULT)
    profile["loudness_compensation"] = current.get("loudness_compensation", LOUDNESS_COMPENSATION_DEFAULT)
    profile["imported"] = {
        "file": source_name, "registry": registry, "name": short_label(payload.get("name")),
        "exported_at": short_label(payload.get("exported_at"), 40),
        "hardware": {key: short_label(theirs.get(key)) for key in DMI_FIELDS + ("label", "speaker_description")},
        "this_machine": ours["label"], "matches": matches,
    }
    warning = None if matches["machine"] else (
        f"It was made on {theirs.get('label') or 'another machine'}; this is {ours['label']}. "
        "Speakers differ between models, so it may sound wrong here."
    )
    profile = install_now(profile)
    method = profile.get("activation")
    return {
        "profile": profile, "matches": matches, "warning": warning,
        "message": f"Playing {profile['imported']['name'] or source_name}"
                   + SWITCH_WORDS.get(method, " · tuning restarted")
                   + ". What played before is one click away in the list."
                   + (f" {warning}" if warning else ""),
    }


# ---- an Omarchy vendor tuning --------------------------------------------------
# Omarchy ships speaker tunings for known laptops under
# default/audio/tunings/<vendor>-<model>/ as a tuning.conf and a
# filter-chain.conf, matched by DMI at first run.  A calibration made here is
# most of such a tuning already: the same host, the same sink name, the same
# kind of sections and the same limiter.  This renders it in that layout, with
# the four figures Omarchy asks a tuning to report, so that it can be offered
# as a pull request.  What Omarchy does not ship stays out: the bass add-on,
# the loudness compensator and the volume following.
VENDOR_LIMITER_THRESHOLD_DB = -1.0
VENDOR_SIMULATION_SECONDS = 20.0
VENDOR_REFERENCE_SECONDS = 60.0
VENDOR_RATE_HZ = 48000


def vendor_slug(hardware):
    text = f"{hardware.get('sys_vendor') or 'laptop'} {hardware.get('product_name') or 'speakers'}"
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "laptop-speakers"


def vendor_sections(fit):
    """The fit as (kind, frequency, q, gain) sections in Omarchy's order.

    High-pass stages first, then the shelves and peaking sections by
    frequency, then the high shelf; sections that do nothing are left out.
    """
    corner, q, stages = highpass_settings(fit)
    sections = [("highpass", float(corner), float(q), 0.0)] * stages
    peaking, low_shelf, high_shelf, bass = fit_sections(fit)
    for shelf in (low_shelf, bass):
        if shelf and abs(float(shelf.get("gain_db", 0.0))) > 0.005:
            sections.append(("lowshelf", float(shelf["frequency_hz"]),
                             float(shelf.get("q", 0.707)), float(shelf["gain_db"])))
    for frequency, q_value, gain in sorted(peaking, key=lambda item: float(item[0])):
        if abs(float(gain)) > 0.005:
            sections.append(("peaking", float(frequency), float(q_value), float(gain)))
    if high_shelf and abs(float(high_shelf.get("gain_db", 0.0))) > 0.005:
        sections.append(("highshelf", float(high_shelf["frequency_hz"]),
                         float(high_shelf.get("q", 0.707)), float(high_shelf["gain_db"])))
    return sections


def _plain(value):
    return f"{round(float(value), 3):g}"


def vendor_harmonics(profile):
    """Deep bass for a chain without the add-on: bankstown's own recipe.

    The add-on takes what lies below the knee, saturates it, keeps the
    harmonics between the knee and three times the knee, and adds them back
    ahead of the EQ.  Every step is a filter, a tanh and a sum, and a tanh is
    exp, log and a few linear stages, so the whole of it is expressible in
    PipeWire's built-in nodes and Omarchy can ship it without the add-on.
    Only when the profile has deep bass on; the numbers are the plugin's.
    """
    if profile.get("deep_bass") != "on":
        return None
    return harmonic_settings(highpass_settings(profile["fit"])[0])


def vendor_chain(sections, trim_db, input_gain, header, harmonics=None):
    """filter-chain.conf in the layout Omarchy ships."""
    nodes, links, inputs = [], [], []
    for side in ("l", "r"):
        names = []
        if harmonics:
            hb_nodes, hb_links, _, _ = harmonic_nodes(
                side, harmonics, 2.0 * harmonics["scale"] * harmonics["amount"])
            nodes.extend(hb_nodes)
            links.extend(hb_links)
            names.append(f"hb_mix_{side}")
        for index, (kind, frequency, q, gain) in enumerate(sections):
            name = f"s{index}_{side}"
            control = f'"Freq" = {_plain(frequency)} "Q" = {_plain(q)}'
            if kind != "highpass":
                control += f' "Gain" = {_plain(gain)}'
            nodes.append(f'{{ type = builtin name = {name:<8} label = bq_{kind:<10} control = {{ {control} }} }}')
            names.append(name)
        gain_db = float(trim_db.get(side, 0.0))
        if abs(gain_db) > 0.005:
            name = f"s{len(sections)}_{side}"
            nodes.append(f'{{ type = builtin name = {name:<8} label = linear        control = {{ "Mult" = {10.0 ** (gain_db / 20.0):.6f} "Add" = 0 }} }}')
            names.append(name)
        nodes.append("")
        for before, after in zip(names, names[1:]):
            links.append(f'{{ output = "{before}:Out" input = "{after}:In" }}')
        links.append(f'{{ output = "{names[-1]}:Out" input = "limiter:in_{side}" }}')
        inputs.append(f'"hb_in_{side}:In"' if harmonics else f'"{names[0]}:In"')
    nodes.append(f'''{{ type   = lv2
            name   = limiter
            plugin = "http://lsp-plug.in/plugins/lv2/limiter_stereo"
            control = {{
              # Both default to enabled: "alr" regulates level toward the
              # threshold and "boost" normalises the threshold up to full
              # scale. A fixed tuning must switch them off or its tone drifts
              # with programme level.
              "alr"   = 0
              "boost" = 0
              "g_in"  = {float(input_gain):.4f}
              "th"    = 0.891
              # On its default 5 ms the limiter's gain follows a bass cycle
              # and modulates everything played with it; at 15 ms it does not.
              "lk"    = {LIMITER_LOOKAHEAD_MS:.1f}
              "at"    = {LIMITER_ATTACK_MS:.1f}
            }}
          }}''')
    joined_nodes = "\n          ".join(nodes).rstrip()
    joined_links = "\n          ".join(links)
    return f'''{header}
context.modules = [
  {{ name = libpipewire-module-filter-chain
    args = {{
      node.description = "Laptop Speakers"
      media.name       = "Laptop Speakers"

      filter.graph = {{
        nodes = [
          {joined_nodes}
        ]

        links = [
          {joined_links}
        ]

        inputs  = [ {" ".join(inputs)} ]
        outputs = [ "limiter:out_l" "limiter:out_r" ]
      }}

      audio.channels = 2
      audio.position = [ FL FR ]

      capture.props = {{
        node.name   = "{VIRTUAL_SINK}"
        media.class = Audio/Sink
      }}
      playback.props = {{
        node.name     = "{VIRTUAL_SINK}_output"
        node.passive  = true
        target.object = "@SPEAKER_SINK@"
        # The filter's output is a movable sink input like any other; pinned so
        # that rerouting "all streams" cannot drag the processing along.
        node.dont-move = true
        # Wait for the named target rather than linking to whatever default
        # exists while the speaker sink is still being discovered.
        node.dont-fallback = true
        node.linger = true
      }}
    }}
  }}
]
'''


def _pink_noise(seconds, rate, seed):
    samples = int(seconds * rate)
    spectrum = np.fft.rfft(np.random.default_rng(seed).standard_normal(samples))
    frequencies = np.fft.rfftfreq(samples, 1.0 / rate)
    spectrum[1:] /= np.sqrt(frequencies[1:])
    spectrum[0] = 0.0
    noise = np.fft.irfft(spectrum, samples)
    return noise / np.max(np.abs(noise))


# Twenty seconds of sound, decoded or measured; ffmpeg needs a second or two.
FFMPEG_SECONDS = 120.0


def vendor_test_signal(reference, rate):
    """A hot master to run through the chain: a track, or pink noise."""
    if reference:
        try:
            proc = subprocess.run(
                ["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-i", str(reference), "-t", str(VENDOR_REFERENCE_SECONDS),
                 "-ac", "2", "-ar", str(rate), "-f", "f32le", "-"],
                capture_output=True, check=False, timeout=FFMPEG_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise SystemExit(f"ffmpeg took too long to read {reference}.")
        if proc.returncode != 0 or not proc.stdout:
            raise SystemExit(f"ffmpeg could not read {reference}: {proc.stderr.decode('utf-8', 'ignore')[:200]}")
        signal = np.frombuffer(proc.stdout, dtype=np.float32).astype(float)
        signal = signal[: signal.size - signal.size % 2].reshape(-1, 2)
        return signal, f"{Path(reference).name}, first {VENDOR_REFERENCE_SECONDS:.0f} s"
    left = _pink_noise(VENDOR_SIMULATION_SECONDS, rate, 1)
    right = _pink_noise(VENDOR_SIMULATION_SECONDS, rate, 2)
    peak = 10.0 ** (-0.1 / 20.0)
    return np.stack([left, right], axis=1) * peak, f"pink noise, {VENDOR_SIMULATION_SECONDS:.0f} s, peaks at -0.1 dBFS"


def ebur128_lra(signal, rate):
    """Loudness range in LU as ffmpeg's ebur128 reports it, or None."""
    if not shutil.which("ffmpeg"):
        return None
    pcm = np.clip(signal, -1.0, 1.0).astype(np.float32).tobytes()
    try:
        proc = subprocess.run(
            ["/usr/bin/ffmpeg", "-nostdin", "-v", "info", "-f", "f32le", "-ar", str(rate), "-ac", "2", "-i", "-",
             "-af", "ebur128=framelog=quiet", "-f", "null", "-"],
            input=pcm, capture_output=True, check=False, timeout=FFMPEG_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None
    match = re.search(r"LRA:\s*(-?\d+(?:\.\d+)?)\s*LU", proc.stderr.decode("utf-8", "ignore"))
    return float(match.group(1)) if match else None


def vendor_metrics(sections, input_gain, rate, reference=None, harmonics=None):
    """The four figures Omarchy asks a tuning to report, less the fit's own."""
    load_dsp(playing=False)
    from calibration_optimizer import group_delay_swing_ms, chain_sos
    import scipy.signal
    swing = group_delay_swing_ms(sections, rate)
    signal, label = vendor_test_signal(reference, rate)
    if harmonics:
        # The same recipe the chain carries, sample for sample.
        h = harmonics
        band = chain_sos([("highpass", h["floor_hz"], 0.707, 0.0), ("lowpass", h["ceil_hz"], 0.707, 0.0)], rate)
        after = chain_sos([("highpass", h["final_hp_hz"], 0.707, 0.0), ("lowpass", 3.0 * h["ceil_hz"], 0.707, 0.0)], rate)
        clipped = np.clip(signal, -10.0, 10.0)
        added = np.stack([
            scipy.signal.sosfilt(after, h["scale"] * h["amount"] * np.tanh(
                h["drive"] * scipy.signal.sosfilt(band, clipped[:, channel])))
            for channel in range(2)], axis=1)
        signal = clipped + added
    sos = chain_sos(sections, rate)
    if sos.size:
        processed = np.stack([scipy.signal.sosfilt(sos, signal[:, channel]) for channel in range(2)], axis=1)
    else:
        processed = signal.copy()
    processed = processed * float(input_gain)
    peak_dbfs = 20.0 * math.log10(max(float(np.max(np.abs(processed))), 1e-9))
    before, after = ebur128_lra(signal, rate), ebur128_lra(processed, rate)
    return {
        "bass_group_delay_swing_ms": round(swing, 1),
        "limiter_headroom_db": round(VENDOR_LIMITER_THRESHOLD_DB - peak_dbfs, 1),
        "peak_dbfs": round(peak_dbfs, 2),
        "dynamic_range_delta_lu": round(after - before, 1) if before is not None and after is not None else None,
        "signal": label,
    }


VENDOR_ORIGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,:#-]{0,119}")


def render_vendor_tuning(reference=None, *, profile=None, hardware=None, today=None, origin=None):
    """A calibration as an Omarchy vendor tuning, as texts.

    The playing calibration on this machine, unless a profile and the hardware
    it was made on are handed in: the registry renders the best calibration
    for a machine that way.  ``today`` and ``origin`` keep such a rendering
    reproducible and say where it came from; both end up in a file that
    Omarchy sources as shell, so they are held to a plain character set.
    """
    handed_in = profile is not None
    if profile is None:
        profile = load_profile(PROFILE)
        if profile is None:
            raise SystemExit("No calibration is installed, so there is nothing to render.")
        hardware = hardware_id()
    if not isinstance(hardware, dict) or not isinstance(profile.get("fit"), dict):
        raise SystemExit("There is no fit or no hardware to render a tuning from.")
    if origin is not None and not VENDOR_ORIGIN.fullmatch(str(origin)):
        raise SystemExit("That origin is not plain text; refusing to write it into a tuning.")
    if today is not None and not share.DATE.fullmatch(str(today)):
        raise SystemExit("That date is not a date; refusing to write it into a tuning.")
    if handed_in:
        # Somebody else's hardware record, written between shell quotes below.
        hardware = {key: value if key == "speaker" else share.hardware_text(value) for key, value in hardware.items()}
        hardware["label"] = hardware.get("label") or share.hardware_text(
            " ".join(part for part in (hardware.get("sys_vendor"), hardware.get("product_name")) if part))
    if not hardware.get("label"):
        raise SystemExit("The hardware has no name to match a tuning on.")
    fit = profile["fit"]
    slug = vendor_slug(hardware)
    sections = vendor_sections(fit)
    trim = fit.get("channel_trim") or {}
    trim_db = {"l": float(trim.get("left_db", 0.0)), "r": float(trim.get("right_db", 0.0))}
    input_gain = float(fit.get("input_gain_linear", 1.0))
    harmonics = vendor_harmonics(profile)
    metrics = vendor_metrics(sections, input_gain, VENDOR_RATE_HZ, reference, harmonics)
    mic = profile.get("microphone") or {}
    kind = "the built-in microphones" if mic.get("internal") else "an external measuring microphone at the listening position"
    when = str(profile.get("created_at", ""))[:10]
    if not share.DATE.fullmatch(when):
        raise SystemExit("The measurement date is not a date; refusing to write it into a tuning.")
    today = str(today) if today is not None else dt.date.today().isoformat()
    label = hardware["label"]
    sku = hardware.get("product_sku") or ""
    sink_name = (profile.get("speaker") or {}).get("name") or hardware.get("speaker") or ""
    if not is_internal_speaker(sink_name):
        raise SystemExit("A vendor tuning is for a laptop's own speakers, and this calibration is for another output.")
    voicing = VOICING_LABELS.get(profile.get("voicing"), "flat")
    header = f'''# {label} speaker tuning.
#
# Fitted by the Omarchy Speaker Calibrator {plugin_version()} from a swept-sine
# measurement of the internal speakers with {kind}, on {when}: {len(sections)}
# sections and a lookahead limiter. Cuts are preferred; boosts are allowed
# only where a held-out repeat confirmed them and are paid for by the input
# gain, so peaks never exceed what the limiter is told to expect. The
# high-pass sits at the measured knee below which these drivers make no
# usable output. Target voicing: {voicing}.
#
# Measures {fit.get("weighted_rmse_after_db", 0.0):.2f} dB RMS against the calibrator's target
# (perceptually weighted over its own error metric). See tuning.conf.
#
# Channels are wired explicitly because the limiter is a stereo plugin; a mono
# graph is duplicated per channel and would limit each side independently,
# shifting the stereo image on bass transients.'''
    if harmonics:
        header += f'''
#
# The hb_* nodes ahead of the EQ are deep bass: what lies below the knee
# ({harmonics["ceil_hz"]:.0f} Hz), which these drivers cannot play, is saturated
# ({harmonics["scale"]:.3f} * {harmonics["amount"]} * tanh({harmonics["drive"]} * x), the tanh written as
# 2/(1 + e^-2u) with exp and log, less a constant the high-pass removes) and
# its harmonics between the knee and three times the knee are added back, so
# the ear hears the note the speaker never made. It is the bankstown add-on's
# own recipe, in built-in nodes, verified against it to 0.1 dB.'''
    chain = vendor_chain(sections, trim_db, input_gain, header, harmonics)
    match_line = (f'match_sku=("{sku}")' if sku
                  else f'match_dmi=("{hardware.get("product_name", "")}")   ## no DMI SKU on this machine; substring of the product name')
    lra = metrics["dynamic_range_delta_lu"]
    tuning = f'''## {label} internal speakers.
##
## Fitted by the Omarchy Speaker Calibrator from a swept-sine measurement of
## the speakers with {kind}. The sections and the limiter are in
## filter-chain.conf; the bass add-on, loudness compensation and volume
## following the plugin can add are deliberately not part of this tuning.

description="{label} speakers"
{'## Deep bass is included: harmonics of the bass below the knee, made from built-in nodes.' if harmonics else '## No deep bass: the calibration was exported with that switch off.'}
## Matched on the DMI product SKU, compared as a whole value.
{match_line}
## The internal speaker sink, as PipeWire names it on this machine.  Plain
## dots on purpose: Omarchy hands this to awk -v, which eats backslashes.
sink_pattern='^{checked_sink_name(sink_name)}$'

## Provenance.
derived_from="Omarchy Speaker Calibrator {plugin_version()}: sweep measurement with {kind}, {voicing} target, measured {when}{f'; {origin}' if origin else ''}"
validated_by=""   ## your name, once you have listened on the hardware named below
validated_on="{today}"
validated_hardware="{label}{f' ({sku})' if sku else ''}"

## Measurements.
magnitude_rms_db="{fit.get("weighted_rmse_after_db", 0.0):.2f}"   ## against the calibrator's target, perceptually weighted
bass_group_delay_swing_ms="{metrics["bass_group_delay_swing_ms"]}"   ## from the biquad coefficients, 30-300 Hz
limiter_headroom_db="{metrics["limiter_headroom_db"]}"   ## threshold (-1 dBFS) minus the peak of {metrics["signal"]} after the chain and input gain
dynamic_range_delta_lu="{lra if lra is not None else ''}"   ## LRA after minus before on the same signal, ffmpeg ebur128{'' if lra is not None else ' (ffmpeg was not available)'}
'''
    readme = f'''This is a speaker tuning for Omarchy, rendered by the Omarchy Speaker Calibrator.

To offer it to Omarchy: copy this directory into a checkout of
https://github.com/omacom/omarchy as default/audio/tunings/{slug}/, listen to it
on the hardware, fill in validated_by in tuning.conf, and open a pull request.
Omarchy's docs/audio-tuning.md describes what a tuning must report.

Files:
  tuning.conf        description, hardware match, provenance, measurements
  filter-chain.conf  the graph, @SPEAKER_SINK@ substituted by Omarchy on install
'''
    return {"slug": slug, "label": label, "tuning": tuning, "chain": chain, "readme": readme,
            "metrics": metrics, "sections": len(sections)}


def render_registry_tuning(public, *, identifier, score, today):
    """The vendor tuning of a public profile from the registry, as texts.

    Deep bass is the listener's switch and does not travel with a profile, so
    the tuning is rendered with the plugin's default: what somebody who loads
    this profile from the registry hears.
    """
    eligible, reason = share.vendor_eligible(public, score)
    if not eligible:
        raise SystemExit(f"Not rendered as a tuning: {reason}.")
    profile = dict(public["profile"], deep_bass=DEEP_BASS_DEFAULT)
    profile["microphone"] = dict(profile.get("microphone") or {})
    return render_vendor_tuning(
        profile=profile, hardware=dict(public["hardware"]), today=today,
        origin=f"registry profile {identifier}, score {int(score)}")


def write_vendor_export(rendered):
    """The rendered tuning as files in Downloads, ready to hand over."""
    subdirectory = f"omarchy-tuning-{rendered['slug']}"
    written = [write_shared("tuning.conf", rendered["tuning"], subdirectory=subdirectory),
               write_shared("filter-chain.conf", rendered["chain"], subdirectory=subdirectory),
               write_shared("README.txt", rendered["readme"], subdirectory=subdirectory)]
    metrics = rendered["metrics"]
    return {
        "directory": str(written[0].parent), "files": [path.name for path in written],
        "slug": rendered["slug"], "sections": rendered["sections"], "metrics": metrics,
        "message": f"Written to {written[0].parent}: tuning.conf, filter-chain.conf and a README. "
                   f"{rendered['sections']} sections, group delay swing {metrics['bass_group_delay_swing_ms']} ms, "
                   f"limiter headroom {metrics['limiter_headroom_db']} dB. Listen, fill in validated_by, "
                   f"and offer it as default/audio/tunings/{rendered['slug']}/ in a pull request to Omarchy.",
    }


def vendor_tuning(reference=None):
    """Write the playing calibration as an Omarchy vendor tuning."""
    return write_vendor_export(render_vendor_tuning(reference))


# ---- hearing the vendor tuning the way Omarchy installs it -------------------
# Omarchy's own installer, omarchy-audio-tuning, reads its tunings from
# $OMARCHY_PATH/default/audio/tunings and writes the same three files this
# plugin writes, under the same names.  Pointing it at a private copy of the
# Omarchy tree with the rendered tuning added runs the real thing, with its
# own matching and verification, and without root.  The calibration is
# stopped for the duration and put back afterwards.
VENDOR_TRIAL = DATA / "vendor-trial.json"
VENDOR_OVERLAY = DATA / "omarchy-path"
OMARCHY_SHARE = Path(os.environ.get("OMARCHY_PATH") or "/usr/share/omarchy")
VENDOR_HEADER = "Fitted by the Omarchy Speaker Calibrator"
CALIBRATOR_HEADER = "# Generated by Omarchy Speaker Calibrator"
# The gapless way to hear the rendered tuning: a second host beside the
# calibration, with its own sink, and the playing streams moved across.  A
# PipeWire stream moves between sinks without a break, so nothing stops and
# nothing restarts; the calibration keeps running for anything new.
TRIAL_SINK = "omarchy_speaker_trial"
TRIAL_SERVICE = "omarchy-speaker-trial.service"
TRIAL_HOST = CONFIG / "pipewire/omarchy-speaker-trial.conf"
TRIAL_FRAGMENT = CONFIG / "pipewire/omarchy-speaker-trial.conf.d/90-trial.conf"
TRIAL_UNIT = CONFIG / "systemd/user" / TRIAL_SERVICE
TRIAL_UNIT_TEXT = (UNIT_TEXT
                   .replace("omarchy-speaker-tuning.conf", "omarchy-speaker-trial.conf")
                   .replace("Omarchy speaker tuning filter-chain", "Omarchy speaker calibrator: exported tuning on trial"))
def trial_graph(chain, speaker):
    """The rendered chain as a second sink: its own names, the real target."""
    return (chain.replace("@SPEAKER_SINK@", checked_sink_name(speaker))
            .replace(f'"{VIRTUAL_SINK}_output"', f'"{TRIAL_SINK}_output"')
            .replace(f'"{VIRTUAL_SINK}"', f'"{TRIAL_SINK}"')
            .replace('"Laptop Speakers"', '"Exported tuning (trial)"'))


def trial_sink_present():
    return any(item.get("name") == TRIAL_SINK for item in pactl_json("sinks"))


def trial_service_active():
    return run(["systemctl", "--user", "is-active", TRIAL_SERVICE], check=False, capture=True).stdout.strip() == "active"


def calibration_sink_present():
    return any(item.get("name") == VIRTUAL_SINK for item in pactl_json("sinks"))


def stop_trial_host():
    run(["systemctl", "--user", "stop", TRIAL_SERVICE], check=False, capture=True)
    for path in (TRIAL_FRAGMENT, TRIAL_HOST, TRIAL_UNIT):
        try:
            path.unlink()
        except OSError:
            pass
    run(["systemctl", "--user", "daemon-reload"], check=False, capture=True)


def graph_kind():
    """Whose graph the tuning host is running from: ours, a trial, another, none."""
    try:
        # The whole file, within the usual bound: the reader refuses anything
        # over its limit rather than handing back a prefix.
        text = read_text_bounded(FRAGMENT, errors="ignore")
    except (OSError, UnsafeFile):
        return "none"
    if not text:
        return "none"
    if text.startswith(CALIBRATOR_HEADER):
        return "calibrator"
    if VENDOR_HEADER in text[:600]:
        return "vendor-trial"
    return "other"


def vendor_export_status():
    """Where the last rendered tuning is, when there is one."""
    slug = vendor_slug(hardware_id())
    directory = share_directory() / f"omarchy-tuning-{slug}"
    if (directory / "tuning.conf").is_file() and (directory / "filter-chain.conf").is_file():
        return {"slug": slug, "directory": str(directory)}
    return None


def vendor_trial_active():
    try:
        marker = parse_json(read_text_bounded(VENDOR_TRIAL) or "")
    except (OSError, UnsafeFile, ValueError):
        return False
    return bool(marker) and (graph_kind() == "vendor-trial" or trial_sink_present())


def build_vendor_overlay(rendered):
    """A private Omarchy tree: links to the real one, plus the rendered tuning.

    Only the tunings directory is real, and it holds nothing but a copy of
    what was just rendered: Omarchy's script sources tuning.conf as shell, so
    what it reads is written here from memory, never taken from a folder
    another program can write to.
    """
    if VENDOR_OVERLAY.is_symlink():
        raise UnsafeFile(f"refusing to use {VENDOR_OVERLAY}: it is a symlink")
    if VENDOR_OVERLAY.exists():
        shutil.rmtree(VENDOR_OVERLAY)
    secure_directory(DATA)
    VENDOR_OVERLAY.mkdir(0o700)
    for entry in OMARCHY_SHARE.iterdir():
        if entry.name != "default":
            os.symlink(entry, VENDOR_OVERLAY / entry.name)
    default = VENDOR_OVERLAY / "default"
    default.mkdir(0o700)
    for entry in (OMARCHY_SHARE / "default").iterdir():
        if entry.name != "audio":
            os.symlink(entry, default / entry.name)
    audio = default / "audio"
    audio.mkdir(0o700)
    for entry in (OMARCHY_SHARE / "default" / "audio").iterdir():
        if entry.name != "tunings":
            os.symlink(entry, audio / entry.name)
    tuning_dir = audio / "tunings" / rendered["slug"]
    tuning_dir.mkdir(0o700, parents=True)
    write_atomic(tuning_dir / "tuning.conf", rendered["tuning"])
    write_atomic(tuning_dir / "filter-chain.conf", rendered["chain"])
    return VENDOR_OVERLAY


def omarchy_audio_tuning(action, overlay=None):
    environment = dict(os.environ)
    if overlay is not None:
        environment["OMARCHY_PATH"] = str(overlay)
    try:
        proc = subprocess.run(
            ["omarchy-audio-tuning", action] + (["--force"] if action == "on" else []),
            capture_output=True, text=True, check=False, timeout=120, env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, "", str(error)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def reinstall_profile(profile):
    """Put the plugin's own files back and play the profile: what install does,
    without a new list entry, because nothing new was measured.  The graph is
    written by activate_profile, which reads the running one's speaker first."""
    for path in (HOST, FRAGMENT, UNIT):
        secure_directory(path.parent)
    write_atomic(HOST, HOST_TEXT)
    write_unit(UNIT, UNIT_TEXT)
    method = activate_profile(profile)
    start_loudness_tracker()
    return method


def vendor_try(reference=None, installer=False):
    """Hear the rendered tuning: beside the calibration, or through Omarchy's installer.

    The default starts a second tuning host with the rendered chain and moves
    the playing streams onto its sink, which a PipeWire stream survives
    without a break.  ``installer`` instead runs Omarchy's own installer
    against a private copy of its tree, which is the faithful check of the
    files but restarts the one tuning host and so interrupts playback.
    """
    rendered = render_vendor_tuning(reference)
    export = write_vendor_export(rendered)
    if not installer:
        return vendor_try_beside(rendered, export)
    overlay = build_vendor_overlay(rendered)
    forget_loudness_tracker()
    run(["systemctl", "--user", "disable", "--now", SERVICE], check=False, capture=True)
    write_atomic(VENDOR_TRIAL, json.dumps({
        "slug": rendered["slug"], "directory": export["directory"],
        "since": dt.datetime.now(dt.timezone.utc).isoformat(),
    }) + "\n")
    code, out, err = omarchy_audio_tuning("on", overlay)
    if code != 0 or graph_kind() != "vendor-trial":
        try:
            VENDOR_TRIAL.unlink()
        except OSError:
            pass
        profile = load_profile(PROFILE)
        if profile:
            reinstall_profile(profile)
        raise SystemExit(
            "Omarchy's installer did not take the tuning, so the calibration is back. "
            + short_label((err or out or "no output").splitlines()[-1], SHARE_TEXT_LIMIT)
        )
    return {
        "trial": True, "export": export, "installer": out.splitlines()[-1] if out else "",
        "message": "Omarchy's own installer is playing the exported tuning: the plain chain, "
                   "no deep bass, no compensation, no volume following, exactly what a user "
                   "of the tuning gets. The calibration is stopped; press Back to the "
                   "calibration to return.",
    }


def vendor_try_beside(rendered, export):
    """A second sink with the rendered chain, and the music moved onto it."""
    speaker = local_speaker()["name"]
    graph = trial_graph(rendered["chain"], speaker)
    if trial_service_active():
        # Re-rendering while a trial plays: bring the streams home first, so
        # the trial host's restart is not heard as a gap on them.
        move_apps(VIRTUAL_SINK if calibration_sink_present() else speaker)
        stop_trial_host()
    for path in (TRIAL_HOST, TRIAL_FRAGMENT, TRIAL_UNIT):
        secure_directory(path.parent)
    write_atomic(TRIAL_HOST, HOST_TEXT)
    write_atomic(TRIAL_FRAGMENT, graph)
    write_atomic(TRIAL_UNIT, TRIAL_UNIT_TEXT)
    run(["systemctl", "--user", "daemon-reload"], check=False, capture=True)
    run(["systemctl", "--user", "reset-failed", TRIAL_SERVICE], check=False, capture=True)
    run(["systemctl", "--user", "start", TRIAL_SERVICE], check=False, capture=True)
    for _ in range(40):
        if trial_sink_present():
            break
        time.sleep(0.25)
    else:
        stop_trial_host()
        raise SystemExit(
            "The exported tuning did not come up as a sink, so nothing was moved. "
            f"See: journalctl --user -u {TRIAL_SERVICE}"
        )
    time.sleep(0.3)
    move_apps(TRIAL_SINK)
    write_atomic(VENDOR_TRIAL, json.dumps({
        "mode": "beside", "slug": rendered["slug"], "directory": export["directory"],
        "since": dt.datetime.now(dt.timezone.utc).isoformat(),
    }) + "\n")
    return {
        "trial": True, "mode": "beside", "export": export,
        "message": "Your music now plays through the exported tuning, beside the calibration: "
                   "the plain chain with its built-in deep bass, no compensation, no volume "
                   "following. Nothing was restarted. Back to the calibration moves it back.",
    }


def vendor_restore():
    """Bring the music back to the calibration, whichever trial was playing."""
    if graph_kind() != "vendor-trial":
        # A trial beside the calibration: move the streams home and drop the
        # second host; the calibration never stopped.
        target = VIRTUAL_SINK if calibration_sink_present() else local_speaker()["name"]
        move_apps(target)
        stop_trial_host()
        try:
            VENDOR_TRIAL.unlink()
        except OSError:
            pass
        return {"trial": False, "message": "Back to the calibration; the exported tuning's sink is gone."}
    code, out, err = omarchy_audio_tuning("off")
    try:
        VENDOR_TRIAL.unlink()
    except OSError:
        pass
    profile = load_profile(PROFILE)
    if profile is None:
        return {"trial": False, "message": "Omarchy's tuning is off; there is no calibration to bring back."}
    method = reinstall_profile(profile)
    return {"trial": False, "method": method,
            "message": "Back to the calibration" + (" (tuning restarted)." if method == "restart" else ".")}


def cached_status():
    """The last status this plugin wrote, for drawing the panel immediately.

    Read here rather than in the panel: the panel is the shell, and a file at
    a predictable name under the data directory is something any process
    running as this user can replace with a symlink or a pipe.  Anything
    unreadable, oversized or not the shape written is simply absent, because
    a stale panel is better than a wrong one.
    """
    try:
        payload = parse_json(read_text_bounded(STATUS_CACHE) or "")
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) and payload.get("service") else {}


def status_registry():
    try:
        found = registry_cached()
    except Exception:            # the status must never fail over a cache file
        return {"consent": None, "profiles": []}
    found.update(shared_url=None, share_score=None, share_band=None, share_checked=None, share_replaces=False,
                 share_digest=None)
    try:
        profile = load_profile(PROFILE)
        if profile is not None:
            public, identifier, text = public_profile(profile)
            # Which content a share would be of right now: a question the panel
            # still shows about another content is no longer being asked.
            found["share_digest"] = share_digest(public, text)
            found["shared_url"] = (found.get("uploads") or {}).get(identifier)
            found["share_score"] = share.objective_score(public)
            found["share_band"] = share.score_band(found["share_score"])
            found["share_checked"] = (public["public"].get("verification") or {}).get("verdict")
            # The registry keeps one per machine and kind of microphone, so a new upload
            # replaces only an earlier one of the same kind.  The kind is in the identifier.
            kind = identifier[11:].split("-", 1)[0]
            found["share_replaces"] = found["shared_url"] is None and any(
                earlier[11:].split("-", 1)[0] == kind for earlier in found.get("uploads") or {})
    except (SystemExit, Exception):
        pass
    return found


def status_payload():
    library_error = None
    try:
        # The first status after an update fills the list from the old slots,
        # which writes PROFILE again; read it after that.
        library_entries()
    except LibraryUnreadable as error:
        # Said in the panel, or an empty list would look like every
        # calibration and pin gone.
        library_error = str(error)
    except (OSError, SystemExit):
        pass
    profile = load_profile(PROFILE)
    proposal = load_profile(PROPOSAL)
    active = run(["systemctl", "--user", "is-active", SERVICE], check=False, capture=True).stdout.strip()
    default = default_sink()
    compare = compare_payload(profile)
    speaker = listening_sink(profile)
    try:
        away = bool(profile) and speaker != VIRTUAL_SINK and speakers_away(pactl_json("sinks"), speaker)
    except (subprocess.CalledProcessError, ValueError, OSError):
        away = False
    payload = {"service": active or "inactive", "defaultSink": default or "unknown",
            # The fallback is a node name, which the device also chooses.
            "defaultSinkDescription": (short_label(sink_description(default))
                                       or short_label(default)
                                       or "the calibrated output"),
            "calibratedSink": VIRTUAL_SINK,
            "profile": profile, "proposal": proposal,
            "enabled": active == "active" and default == VIRTUAL_SINK and graph_kind() == "calibrator",
            # Gone, or switched to headphones: there is no way back to the
            # calibration to offer until they return.
            "speakersAway": away,
            # Whose graph the host is running, and whether a rendered tuning
            # is being heard through Omarchy's installer.
            "graph": graph_kind(),
            "vendorTrial": vendor_trial_active(),
            "vendorExport": vendor_export_status(),
            "bypass": compare["bypass"],
            "compare": compare,
            "verification": load_verification(),
            "bassEnhancer": harmonic_bass_status(),
            "deepBass": (profile or {}).get("deep_bass", "off"),
            # Every calibration that can be played from the list, playing one marked.
            "library": library_status(profile),
            "libraryError": library_error,
            "loudnessCompensation": (profile or {}).get("loudness_compensation", "off"),
            "loudnessTracker": "running" if loudness_running() else "stopped",
            "microphones": archived_microphones(),
            "hardware": hardware_id(),
            "sharedProfiles": shared_profiles(),
            # What the last lookup found, read from its cache: the status asks nobody.
            "registry": status_registry(),
            "unusableMicrophones": [short_label(name) for name in unusable_microphones()],
            "asahiArrayHidden": asahi_array_hidden(),
            "measurementSupport": measurement_support()}
    try:
        write_atomic(STATUS_CACHE, json.dumps(payload) + "\n")
    except OSError:
        pass
    return payload


def choose_mic():
    all_mics = microphones()
    print("\nMicrophone type:\n  1. Built-in microphone\n  2. External/USB calibration microphone\n  3. Show all microphones")
    kind = input("Select 1-3: ").strip()
    if kind == "1":
        predicate = lambda item: is_internal_microphone(item["name"])
    elif kind == "2":
        predicate = lambda item: item["name"].startswith("alsa_input.usb-")
    else:
        predicate = None
    return select(all_mics, "Recording microphone", predicate)


def wizard():
    print("Omarchy Speaker Calibrator\n===========================")
    print("This prioritizes cuts. Small boosts require a broad, reliable deficit and matching input headroom.")
    sink = select(physical_sinks(), "Physical speaker output")
    mic = choose_mic()
    channels = channel_count(mic)
    channel = 0
    if channels > 1:
        if is_internal_microphone(mic["name"]):
            answer = input(
                f"Use [a]ll {channels} built-in microphones (recommended), "
                f"or choose 1-{channels}? [a]: "
            ).strip().lower()
            if answer.isdigit() and 1 <= int(answer) <= channels:
                channel = int(answer) - 1
            else:
                channel = "all"
        else:
            answer = input(f"Microphone channel 1-{channels} [1]: ").strip()
            if answer.isdigit() and 1 <= int(answer) <= channels:
                channel = int(answer) - 1
    print("\nVoicing:\n  Flat: balanced with more clarity; may sound a little brighter."
          "\n  Warm: softer and less sharp; comfortable for long listening.")
    answer = input("Choose [f]lat (recommended) or [w]arm? [f]: ").strip().lower()
    voicing = "warm" if answer.startswith("w") else "neutral"
    print("\nBass:\n  Normal: the measured correction only."
          "\n  Full: up to +3 dB at the speaker's knee, easing back near maximum volume.")
    answer = input("Choose [n]ormal (recommended) or [f]ull? [n]: ").strip().lower()
    bass = "full" if answer.startswith("f") else "normal"
    print("\nLoudness:\n  Protected: cleanest; the cuts make the speaker a little quieter."
          "\n  Balanced: half of the lost loudness is added back."
          "\n  Matched: as loud as before; the limiter works harder at high volume.")
    answer = input("Choose [p]rotected (recommended), [b]alanced, or [m]atched? [p]: ").strip().lower()
    loudness = "matched" if answer.startswith("m") else (
        "balanced" if answer.startswith("b") else "protected"
    )
    mic_cal_file = None
    if not is_internal_microphone(mic["name"]):
        mic_cal_file = input("Microphone calibration file (optional): ").strip() or None
    print("\nPlacement:")
    if is_internal_microphone(mic["name"]):
        print("  Leave the laptop open on a hard surface and do not move it.")
    else:
        print("  Place the mic on-axis at normal listening distance, centered between speakers.")
    print("  Pause music/video, keep the room quiet, and use 50-70% hardware volume.")
    print("  A short level check runs first and sets the sweep level automatically.")
    input("Press Enter when ready. The level check and repeated left/right sweeps take about 30 seconds...")
    try:
        profile = build_profile(sink, mic, channel, voicing, mic_cal_file, loudness, bass)
    except ValueError as error:
        raise SystemExit(str(error)) from error
    quality = profile["quality"]
    metrics = quality["metrics"]
    print(f"\nMeasurement quality: {quality['verdict'].upper()}")
    level_search = profile["measurement"].get("level_search")
    if level_search:
        print(f"  Sweep level: {level_search['selected_level_dbfs']:+.1f} dBFS "
              f"after {len(level_search['attempts'])} probe(s), {level_search['status']}")
    print(f"  Broadband prominence: {metrics['minimum_broadband_prominence_db']:.1f} dB")
    print(f"  Repeatability: {metrics['worst_repeatability_db']:.1f} dB")
    print(f"  Stable broad response: {metrics['minimum_stable_band_percent']:.0f}%")
    print(f"  Clock drift: {metrics['clock_drift_ppm']:+.0f} ppm")
    for issue in quality["failures"] + quality["warnings"]:
        print(f"  - {issue}")
    if not quality["accepted"]:
        for advice in quality["guidance"]:
            print(f"  Retry: {advice}")
        print("\nNo installable profile was generated.")
        return
    fit_payload = profile["fit"]
    gains = fit_payload["gains_db"]
    print("\nProposed protected filters:")
    for item in fit_payload["filters"]:
        print(f"  {item['type']:9s} {item['frequency_hz']:7.1f} Hz  Q {item['q']:4.2f}  "
              f"{item['gain_db']:6.2f} dB")
    highpass = fit_payload.get("highpass") or {}
    if highpass:
        knee = highpass.get("knee_hz")
        print(f"  High-pass: {highpass['frequency_hz']:.0f} Hz, "
              f"{'2nd' if highpass['stages'] == 1 else '4th'} order"
              + (f" (measured knee {knee:.0f} Hz)" if knee else " (no knee found)"))
    if fit_payload.get("bass_shelf"):
        shelf = fit_payload["bass_shelf"]
        print(f"  Bass shelf: {shelf['gain_db']:+.1f} dB below {shelf['frequency_hz']:.0f} Hz")
    print(f"  Input headroom: {fit_payload['headroom_db']:.2f} dB")
    print(f"  Loudness lost to cuts: {fit_payload['loudness_loss_db']:.1f} dB; "
          f"make-up {fit_payload['makeup_db']:+.1f} dB ({fit_payload['loudness_mode']})")
    print(f"  Target-fit error: {fit_payload['weighted_rmse_before_db']:.2f} → "
          f"{fit_payload['weighted_rmse_after_db']:.2f} dB")
    print(f"  Background level: {metrics['background_dbfs']:.1f} dBFS")
    if input("Install and enable this profile? [Y/n]: ").strip().lower() not in ("n", "no"):
        install_profile(profile)
        print("\nProfile installed. The calibrated sink is now the default output.")
    else:
        print("Profile was measured but not installed.")


def status():
    payload = status_payload()
    profile = payload["profile"]
    print(f"Service: {payload['service']}\nDefault output: {payload['defaultSink']}")
    check = payload.get("verification")
    if check:
        errors = check["target_error_db"]
        if not check.get("stale") and check.get("score") is not None:
            print(f"Calibration score: {check['score']}/100")
        print(f"Last check: {check['verdict'].upper()}"
              + (" (stale, the profile changed since)" if check.get("stale") else "")
              + f" · off plan by {check['model_error_db']['rms']:.1f} dB"
              + f" · target error {errors['before']:.1f} → {errors['measured']:.1f} dB")
    if payload.get("bypass"):
        print("Calibration is switched off (bypassed); run 'bypass-toggle' to switch it on.")
    if payload.get("libraryError"):
        print(payload["libraryError"])
    rows = payload.get("library") or []
    if rows:
        print("Calibrations (* plays; 'library-play-json --id <id>' plays another):")
        for row in rows:
            print(f"  {'*' if row['playing'] else ' '} {row['id']}  {row['name'] or row['label'] or 'calibration'}"
                  + ("  · pinned" if row["pinned"] else ""))
    if profile:
        print(f"Speaker: {profile['speaker']['description']}\nMicrophone: {profile['microphone']['description']}")
        gains = profile.get("fit", {}).get("gains_db") if profile.get("fit") else None
        voicing = VOICING_LABELS.get(profile.get("voicing"), "neutral")
        loudness = LOUDNESS_LABELS.get(profile.get("loudness"), "protected")
        bass = BASS_LABELS.get(profile.get("bass"), "normal bass")
        print(f"Voicing: {voicing}\nBass: {bass}\nLoudness: {loudness}\n"
              f"Gains: {gains or 'not installable'}")
    else:
        print("No saved calibration profile.")


def disable():
    profile = load_profile(PROFILE)
    target = profile["speaker"]["name"] if profile else None
    if target:
        move_apps(target)
    forget_loudness_tracker()
    stop_trial_host()
    run(["systemctl", "--user", "disable", "--now", SERVICE], check=False)
    print("Speaker calibration disabled." + (f" Output restored to {target}." if target else ""))


def exit_on_terminate(signum, frame):
    """Turn the panel's SIGTERM into a normal exit, so every finally block runs.

    Python's default is to die at once, which left the recorder and the playback
    running with the microphone still held (issue #1).
    """
    raise SystemExit(128 + signum)


def main():
    signal.signal(signal.SIGTERM, exit_on_terminate)
    if MIC_PROCESSING_STATE.exists():
        # A bypassed measurement was killed before it could put the
        # microphone's processing switches back.
        restore_microphone_processing()
    if MIC_GAIN_STATE.exists():
        # A measurement was killed before it could put the microphone's input
        # level back.
        restore_microphone_volume()
    if SPEAKER_VOLUME_STATE.exists():
        # And the same for the speakers' volume.
        restore_speaker_volume()
    if OWED_VOLUME_STATE.exists():
        # A device that was pulled out during a measurement may be back.
        restore_owed_volumes()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")
    for name in ("wizard", "status", "status-json", "status-cache-json",
                 "microphone-comparison-json", "use-calibrated-output",
                 "devices-json", "install-proposal",
                 "disable", "bypass-toggle"):
        sub.add_parser(name)
    for name in ("deep-bass-toggle",
                 "install-measurement-support", "loudness-toggle"):
        sub.add_parser(name)
    sub.add_parser("verify-json").add_argument("--progress", action="store_true")
    lookup = sub.add_parser("registry-lookup-json", help="calibrations shared for this machine's model")
    lookup.add_argument("--refresh", action="store_true")
    lookup.add_argument("--quiet", action="store_true",
                        help="when the registry cannot be reached, answer from the cache instead of failing")
    consent = sub.add_parser("registry-consent-json", help="allow or decline looking online for shared calibrations")
    consent.add_argument("--answer", choices=("allowed", "declined"), required=True)
    load = sub.add_parser("registry-load-json", help="play one shared calibration and add it to the list")
    load.add_argument("--id", required=True)
    pressed = sub.add_parser("share-json", help="what the panel's Share button does")
    pressed.add_argument("--confirmed", action="store_true", help="what it sends has been shown and agreed to")
    pressed.add_argument("--account", help="the GitHub account that was shown and agreed to")
    pressed.add_argument("--digest", help="the digest of the content that was shown and agreed to")
    sub.add_parser("share-status-json", help="what sharing the playing calibration would send, and how")
    remember = sub.add_parser("remember-selection-json",
                              help="keep the speaker and microphone picked by hand across restarts")
    remember.add_argument("--sink")
    remember.add_argument("--mic")
    remember.add_argument("--channel")
    sub.add_parser("export-json")
    play = sub.add_parser("library-play-json", help="play a calibration from the list")
    play.add_argument("--id", required=True)
    pin = sub.add_parser("library-pin-json", help="keep a calibration in the list until it is unpinned")
    pin.add_argument("--id", required=True)
    pin.add_argument("--pinned", choices=("on", "off"), required=True)
    forget = sub.add_parser("library-delete-json", help="delete a calibration from the list")
    forget.add_argument("--id", required=True)
    vendor = sub.add_parser("vendor-tuning-json")
    vendor.add_argument("--reference", help="a track to run through the chain for the headroom and LRA figures")
    trial = sub.add_parser("vendor-try-json")
    trial.add_argument("--reference")
    trial.add_argument("--installer", action="store_true",
                       help="through Omarchy's own installer instead of beside the calibration (restarts the tuning host)")
    sub.add_parser("vendor-restore-json")
    relevel_parser = sub.add_parser("relevel-json")
    relevel_parser.add_argument("--bass", choices=("normal", "full"))
    relevel_parser.add_argument("--loudness", choices=("protected", "balanced", "matched"))
    imported = sub.add_parser("import-json")
    imported.add_argument("--file", help="a shared file in the Downloads folder, by name")
    imported.add_argument("--path", help="a shared file anywhere, for use from a terminal")
    refine = sub.add_parser("refine-json")
    refine.add_argument("--progress", action="store_true")
    refine.add_argument("--install", action="store_true",
                        help="play test sweeps and install only a measured improvement")
    linearity = sub.add_parser(
        "microphone-linearity-json",
        help="check whether the microphone path compresses, with a few quiet probes")
    linearity.add_argument("--sink", required=True)
    linearity.add_argument("--mic", required=True)
    linearity.add_argument("--channel", default="0")
    linearity.add_argument("--bypass", action="store_true",
                           help="probe again with the processing switches off, then restore them")
    cancel = sub.add_parser("cancel-positions-json")
    cancel.add_argument("--session", required=True)
    calibrate = sub.add_parser("calibrate-json")
    calibrate.add_argument("--position", choices=POSITIONS)
    calibrate.add_argument("--session")
    calibrate.add_argument("--progress", action="store_true")
    calibrate.add_argument("--sink", required=True)
    calibrate.add_argument("--mic", required=True)
    calibrate.add_argument("--channel", default="0")
    calibrate.add_argument("--voicing", choices=("warm", "neutral"), default="neutral")
    calibrate.add_argument("--loudness", choices=("protected", "balanced", "matched"),
                           default="protected")
    calibrate.add_argument("--bass", choices=("normal", "full"), default="normal")
    calibrate.add_argument("--channel-trim", choices=("off", "auto"), default="off")
    calibrate.add_argument("--mic-cal-file")
    calibrate.add_argument("--install", action="store_true",
                           help="install and play the result when it passes")
    reanalyze = sub.add_parser("reanalyze-saved-json")
    reanalyze.add_argument("--voicing", choices=("warm", "neutral"))
    reanalyze.add_argument("--loudness", choices=("protected", "balanced", "matched"))
    reanalyze.add_argument("--bass", choices=("normal", "full"))
    reanalyze.add_argument("--channel-trim", choices=("off", "auto"))
    reanalyze.add_argument("--channel")
    reanalyze.add_argument("--install", action="store_true",
                           help="install and play the result when it passes")
    args = parser.parse_args()
    command = args.command or "wizard"
    if command in READ_ONLY_COMMANDS:
        dispatch(args, command)
        return
    with state_lock(COMMAND_LOCK_WAIT_SECONDS):
        dispatch(args, command)


# Longer than the volume tracker's longest ramp, far shorter than a measurement.
COMMAND_LOCK_WAIT_SECONDS = 1.5


# Commands that change nothing a second run could trip over, and so run
# beside anything else.  Everything else takes the state lock.
READ_ONLY_COMMANDS = frozenset((
    "status", "status-json", "status-cache-json", "devices-json", "microphone-comparison-json",
    "registry-lookup-json", "share-status-json", "remember-selection-json",
))


def dispatch(args, command):
    if command == "registry-lookup-json":
        try:
            print(json.dumps(registry_lookup(args.refresh)))
        except SystemExit as stop:
            # The panel looks by itself when it opens.  Being offline is not a
            # failure to put on the screen in red every time.
            if not args.quiet or isinstance(stop.code, int):
                raise
            print(json.dumps({**registry_cached(), "unreachable": short_label(str(stop.code), 200)}))
    elif command == "registry-consent-json":
        write_registry_state(lookup=args.answer)
        print(json.dumps(registry_lookup(True) if args.answer == "allowed" else registry_cached()))
    elif command == "registry-load-json":
        print(json.dumps(registry_load(args.id)))
    elif command == "share-json":
        print(json.dumps(share_press(args.confirmed, args.account, args.digest)))
    elif command == "share-status-json":
        print(json.dumps(share_status()))
    elif command == "remember-selection-json":
        print(json.dumps(remember_selection(args.sink, args.mic, args.channel)))
    elif command == "devices-json":
        print(json.dumps(devices_payload()))
    elif command == "status-json":
        # The slots of before first: the tracker reads the playing profile as it starts.
        with contextlib.suppress(OSError, SystemExit):
            library_entries()
        keep_tracker_current()
        print(json.dumps(status_payload()))
    elif command == "status-cache-json":
        print(json.dumps(cached_status()))
    elif command == "use-calibrated-output":
        print(json.dumps(use_calibrated_output()))
    elif command == "microphone-comparison-json":
        print(json.dumps(microphone_comparison()))
    elif command == "microphone-linearity-json":
        print(json.dumps(
            microphone_linearity(args.sink, args.mic, args.channel, args.bypass), indent=2))
    elif command == "cancel-positions-json":
        position_session(args.session)
        (DATA / "positions.json").unlink(missing_ok=True)
        print("{}")
    elif command == "calibrate-json":
        profile = calibrate_noninteractive(
            args.sink, args.mic, args.channel, args.voicing, args.mic_cal_file,
            args.loudness, args.bass, args.channel_trim, position=args.position, session=args.session,
        )
        if args.install and "next_position" not in profile:
            profile = install_if_accepted(profile)
        print(json.dumps(profile))
    elif command == "reanalyze-saved-json":
        profile = reanalyze_saved_capture(
            args.voicing, args.channel, args.loudness, args.bass, args.channel_trim
        )
        print(json.dumps(install_if_accepted(profile) if args.install else profile))
    elif command == "install-proposal":
        print(json.dumps(install_proposal()))
    elif command == "bypass-toggle":
        print(json.dumps(bypass_toggle()))
    elif command == "verify-json":
        try:
            print(json.dumps(verify_calibration()))
        except ValueError as error:
            # A level search that stops (a muted microphone, a loud room) is a
            # message for the panel, not a traceback.
            raise SystemExit(str(error)) from error
    elif command == "relevel-json":
        print(json.dumps(relevel(bass=args.bass, loudness=args.loudness)))
    elif command == "vendor-try-json":
        print(json.dumps(vendor_try(reference=args.reference, installer=args.installer)))
    elif command == "vendor-restore-json":
        print(json.dumps(vendor_restore()))
    elif command == "vendor-tuning-json":
        print(json.dumps(vendor_tuning(reference=args.reference)))
    elif command == "library-play-json":
        print(json.dumps(library_play(args.id)))
    elif command == "library-pin-json":
        print(json.dumps(library_pin(args.id, args.pinned == "on")))
    elif command == "library-delete-json":
        print(json.dumps(library_delete(args.id)))
    elif command == "export-json":
        print(json.dumps(export_profile()))
    elif command == "import-json":
        print(json.dumps(import_profile(name=args.file, path=args.path)))
    elif command == "deep-bass-toggle":
        print(json.dumps(deep_bass_toggle()))
    elif command == "loudness-toggle":
        print(json.dumps(loudness_toggle()))
    elif command == "install-measurement-support":
        print(json.dumps(install_measurement_support()))
    elif command == "refine-json":
        try:
            print(json.dumps(verified_refinement() if args.install else refine_from_check()))
        except ValueError as error:
            raise SystemExit(str(error)) from error
    else:
        {"wizard": wizard, "status": status, "disable": disable}[command]()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled.")
        raise SystemExit(130)
