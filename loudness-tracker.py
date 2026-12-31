#!/usr/bin/python3
"""Tell the loudness compensator what level the speakers are playing at.

The ear loses bass as the level drops, so quiet music sounds thin.  The
compensator in the filter graph can undo that, but only if it is told the
listening level, and only the output device knows it.  This watches the
volume and passes it on.

The volume it watches is the physical device's, not the filter's.  The volume
keys resolve through a DSP sink to the device behind it so that they move real
loudness and the processing keeps seeing full-scale input, which means the
filter's own volume sits at full however quiet the room is.

Except while headphones have taken the speaker output away: the keys then turn
the filter itself down or mute it, and it would stay that way once the speakers
are back.  So this also keeps the filter itself out of the way, whether or not
there is a contour to follow: it lets headphones have the sound while they
play in the speakers' place, and it hands a volume or mute left on the filter
to the speakers.

It holds one subscription open for the life of the service rather than
resubscribing after every change: restarting it each time leaves a window in
which a volume move is missed, and a missed move leaves the wrong contour
applied until the next one.

It also eases the optional bass shelf back near full volume, even when
loudness compensation is off. It writes the compensator's controls and one gain downstream of it, the
limiter's input gain, which pays back the attenuation the contour comes with.
That gain is never invented here: it is the calibrated value from the profile
multiplied by the make-up, so the worst a failure can do is leave the wrong
loudness, never the wrong correction.  On the way out it switches the
compensation off and puts that gain back, which is the safe state: leaving a
low-volume contour applied while the volume is high would be heard as far too
much bass, and leaving its make-up behind would be heard as too loud.
"""

import importlib.util
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

# Loading the helper compiles it, and the bytecode must not land in the plugin
# directory: Omarchy's shell reloads the plugin on any change there. Same rule,
# same place as in the helper itself.
sys.dont_write_bytecode = True

HELPER = Path(__file__).resolve().parent / "speaker-calibrate.py"
# Below this the change is inaudible and not worth a round of control writes.
VOLUME_EPSILON_DB = 0.4
RETRY_SECONDS = 2.0
# How often a wait for the next try looks whether it was asked to stop.
STOP_CHECK_SECONDS = 0.05
# Between the writes of one ramp; a write itself takes about fifteen.
RAMP_INTERVAL_SECONDS = 0.02
# A held volume key fires a change every forty milliseconds or so. Applying
# each one is heard as a crackle, so a burst is followed to its end and the
# level it ended at is applied once; the limit keeps a slider drag responsive.
SETTLE_SECONDS = 0.12
SETTLE_LIMIT_SECONDS = 0.6
# pactl does not say when its subscription is up. Speakers that came back just
# before it was would go unnoticed, so by then the volumes are read once more.
SUBSCRIBE_SECONDS = 1.0
# How long the filter's own volume has to stand still before it is handed to
# the speakers.  Handing it on puts a slider back at 100%, and one that is
# still being dragged would be handed on again with every step, each on top
# of the last.  A follower that has only just started waits as long: the
# outputs it finds may still be arriving, and speakers read a moment before
# the sound server gave them their volume back would get the filter's share
# of the wrong volume.  Speakers that have only just come back wait as long,
# for the same reason; until then the two volumes still multiply to what was
# heard before.
STEADY_SECONDS = 1.0
# The filter's own volume before the first look at it.
UNSEEN = object()


def load_helper():
    spec = importlib.util.spec_from_file_location("speaker_calibrate", HELPER)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(HELPER.parent))
    spec.loader.exec_module(module)
    return module


class Steady:
    """Tells when a value has stood still for STEADY_SECONDS."""

    def __init__(self):
        self.value = UNSEEN
        self.since = 0.0

    def wait(self, value, now):
        """How much longer this value has to stand still; 0 when it has.

        The first value has to stand as long as any other.
        """
        if value != self.value:
            self.value, self.since = value, now
        return max(0.0, self.since + STEADY_SECONDS - now)


class Tracker:
    def __init__(self, helper):
        self.helper = helper
        self.node = None
        self.applied_db = None
        self.profile_stamp = None
        self.enabled = False
        self.compensation = True
        self.fit = {}
        self.input_gain = 1.0
        self.sink = None
        self.running = True
        self.session = None
        self.events = None
        # Missing from an older helper and from the tests' stand-ins.
        self.settle = getattr(helper, "settle_filter_volume", None)
        self.step_aside = getattr(helper, "step_aside", None)
        # Whether the filter's own volume and mute have stood still, with the
        # speakers there or away as they are now.
        self.filter_rest = Steady()
        # Whether the filter's file has been looked at.
        self.filter_file_seen = False
        # When to look again without a change of any sink to prompt it.
        self.look_again = None
        # Whether the speakers cannot be heard now: gone, or on headphones.
        self.away = False
        self.clock = time.monotonic

    def stop(self, *_):
        self.running = False
        # run() waits on the subscription for the next change of a sink. End
        # it, or a stop is only noticed when somebody touches the volume.
        events = self.events
        if events is not None:
            try:
                events.terminate()
            except OSError:
                pass

    def pause(self):
        """Wait before the next try, but not once asked to stop.

        systemd gives a stopping service two seconds here. Sleeping the whole
        retry time ran right up to that, and the service ended as killed and
        failed about as often as it ended cleanly.
        """
        deadline = time.monotonic() + RETRY_SECONDS
        while self.running and time.monotonic() < deadline:
            time.sleep(STOP_CHECK_SECONDS)

    def find_node(self):
        """The running filter, or None.  Looked up once and kept."""
        if self.node is None:
            node = self.helper.tuning_node_id()
            if node is None:
                return None
            if "loudcomp:volume" not in self.helper.live_controls(node):
                # A graph from before the compensator existed: nothing to drive.
                return None
            self.node = node
        return self.node

    def write(self, node, controls):
        """One step of a ramp; the ramp keeps one pw-cli open across its steps.

        Without a helper that can hold a session (an older one, or the tests)
        every write stands alone as before.
        """
        session_class = getattr(self.helper, "ControlSession", None)
        if session_class is None:
            return self.helper.write_controls(node, controls)
        if self.session is None:
            self.session = session_class()
        if self.session.write(node, controls):
            return True
        self.session.close()
        self.session = None
        return False

    def apply(self, volume_db, enabled=True):
        """Push one volume to the compensator; True when it was accepted.

        The write is not read back.  It happens on every volume change, and a
        verification round trip would cost more than the write itself; a
        failed write is caught by the return code and re-resolves the node.
        """
        node = self.find_node()
        if node is None:
            return False

        def controls_at(level):
            controls = self.helper.loudness_controls(level, enabled and self.compensation, self.input_gain)
            if self.fit:
                controls.update(self.helper.dynamic_bass_controls(self.fit, level))
            return controls

        target = controls_at(volume_db)
        if enabled and self.applied_db is not None:
            # Known start, so the change can be walked rather than jumped.
            start = controls_at(self.applied_db)
            writes = self.helper.loudness_ramp(start, target)
        else:
            # The first write after a start also carries the limiter's timing:
            # a graph loaded from a file written by an older version still has
            # the limiter on the defaults that were audible on bass.
            timing = getattr(self.helper, "limiter_timing_controls", dict)()
            writes = [dict(target, **timing)]
        last = len(writes) - 1
        for index, controls in enumerate(writes):
            if index:
                time.sleep(RAMP_INTERVAL_SECONDS)
            # The steps on the way are streamed through one pw-cli, which says
            # nothing that is read.  The one that stays is written the way
            # that reports whether it was taken; it goes down the stream as
            # well, so that a stream still working through its steps does not
            # have the last word with an earlier one.
            if index < last:
                wrote = self.write(node, controls)
            else:
                if self.session is not None:
                    self.write(node, controls)
                wrote = self.helper.write_controls(node, controls)
            if not wrote:
                self.node = None
                return False
        self.applied_db = volume_db if enabled else None
        return True

    def end_session(self):
        session, self.session = self.session, None
        if session is not None:
            session.close()

    def wanted(self):
        """Whether the profile currently asks for compensation.

        Read rather than assumed, so that switching the compensation off does
        not race with an event already in flight here and turn it back on.
        The profile is only re-read when it has actually changed.
        """
        try:
            stamp = self.helper.PROFILE.stat().st_mtime
        except OSError:
            return False
        if stamp != self.profile_stamp:
            profile = self.helper.load_profile(self.helper.PROFILE) or {}
            self.compensation = profile.get("loudness_compensation") == "on"
            self.fit = profile.get("fit") or {}
            self.enabled = self.helper.needs_volume_tracker(profile)
            # Activation already loaded this profile. Never ramp from a stale one.
            self.applied_db = None
            self.node = None
            # The make-up rides on the limiter's gain, so the calibrated value
            # it builds on has to come from the same profile.
            self.input_gain = float(
                (profile.get("fit") or {}).get("input_gain_linear", 1.0))
            # The device behind the filter, not the filter, whose own volume
            # is kept at full.
            self.sink = self.helper.listening_sink(profile)
            self.profile_stamp = stamp
        return self.enabled

    def follow_volume(self):
        """Defer changes while a sweep, verification or switch owns the graph."""
        self.refresh_filter_file()
        if self.helper.compare_state()["bypass"]:
            # The transparent graph owns the limiter gain until reactivation.
            self.applied_db = None
            if self.settle is None:
                return True
            follow = self.mind_output
        else:
            follow = self._follow_volume
        try:
            with self.helper.state_lock():
                return follow()
        except SystemExit:
            return False

    def give_way(self):
        """Hand the sound over or take it back now, without waiting out a burst.

        Until it is done the headphones get the speakers' correction, or the
        speakers play without theirs, and both are heard.
        """
        if self.step_aside is None:
            return
        try:
            with self.helper.state_lock():
                self.step_aside()
        except SystemExit:
            pass

    def mind_output(self):
        """Keep the filter itself out of the way; False when that failed.

        While headphones play in the speakers' place the default output is
        handed to them at once.  A volume or mute left on the filter goes to
        the speakers once it has stood still for a moment, also when the
        follower has only just started.
        """
        helper = self.helper
        try:
            sinks = helper.pactl_json("sinks")
        except (subprocess.CalledProcessError, ValueError, OSError):
            return False
        if self.step_aside is not None and not self.step_aside(sinks):
            return False
        self.away = helper.speakers_away(sinks, helper.listening_sink())
        ours = next((item for item in sinks if item.get("name") == helper.VIRTUAL_SINK), None)
        seen = None if ours is None else (
            tuple(helper.sink_volume_values(sinks, helper.VIRTUAL_SINK) or ()), ours.get("mute") is True,
            self.away)
        now = self.clock()
        wait = self.filter_rest.wait(seen, now)
        if wait > 0:
            self.look_again = now + wait
            return True
        return self.settle(sinks)

    def _follow_volume(self):
        # First, so that the level read below is the one that is heard.
        if self.settle is not None and not self.mind_output():
            return False
        if not self.wanted():
            return self.apply(0.0, enabled=False) if self.applied_db is not None else True
        if self.away:
            # The volume there is the headphones' now, or nobody's.  The
            # contour stays as the speakers left it, for when they are back.
            return True
        volume = self.helper.sink_volume_db(self.sink or self.helper.VIRTUAL_SINK)
        if self.applied_db is not None and abs(volume - self.applied_db) < VOLUME_EPSILON_DB:
            return True
        return self.apply(volume)

    def refresh_filter_file(self):
        """Once: a filter file from an older version gets what it lacks.

        Left for the next look while a measurement or a switch holds the state.
        """
        if self.filter_file_seen:
            return
        refresh = getattr(self.helper, "refresh_filter_file", None)
        try:
            if refresh is not None:
                with self.helper.state_lock():
                    refresh()
            self.filter_file_seen = True
        except SystemExit:
            pass

    def run(self):
        if not self.wanted() and self.profile_stamp is None:
            # No calibration at all, so no speakers to keep right either.
            return
        self.refresh_filter_file()
        while self.running:
            if not self.follow_volume():
                self.pause()
                continue
            if not self.watch():
                self.pause()

    def wait_out_burst(self, out):
        """Let a burst of changes end before acting on it; False when the subscription ended."""
        deadline = time.monotonic() + SETTLE_LIMIT_SECONDS
        while time.monotonic() < deadline:
            ready, _, _ = select.select([out], [], [], SETTLE_SECONDS)
            if not ready:
                break
            line = out.readline()
            if not line:
                return False
            if b"'new' on sink" in line:
                # A headphone output that replaces the speakers' own arrives
                # after theirs has gone.
                self.give_way()
        return True

    def watch(self):
        """Follow every sink change for as long as the subscription lives."""
        try:
            # Unbuffered, so that select() below sees exactly what is unread.
            events = subprocess.Popen(
                ["pactl", "subscribe"], stdout=subprocess.PIPE, bufsize=0,
                env={**os.environ, "LC_ALL": "C"}
            )
        except OSError:
            return False
        self.events = events
        try:
            out = events.stdout
            second_look = self.clock() + SUBSCRIBE_SECONDS
            if self.look_again is None or self.look_again > second_look:
                self.look_again = second_look
            # Checked before every wait: a stop that arrived while the volume
            # was being followed found no subscription to end.
            while self.running:
                if self.look_again is not None:
                    ready, _, _ = select.select([out], [], [], max(0.0, self.look_again - self.clock()))
                    if not ready:
                        self.look_again = None
                        if not self.follow_volume():
                            return False
                        continue
                line = out.readline()
                if not line:
                    return False
                if not self.running:
                    return True
                if b"on sink" not in line:
                    continue
                self.look_again = None
                self.give_way()
                alive = self.wait_out_burst(out)
                if not self.follow_volume() or not alive:
                    return False
            return True
        finally:
            self.events = None
            events.terminate()
            try:
                events.wait(timeout=2)
            except subprocess.TimeoutExpired:
                events.kill()
                events.wait()
            events.stdout.close()


def main():
    helper = load_helper()
    tracker = Tracker(helper)
    signal.signal(signal.SIGTERM, tracker.stop)
    signal.signal(signal.SIGINT, tracker.stop)
    try:
        tracker.run()
    finally:
        # Whatever went wrong, do not leave a quiet-level contour running.
        # Only when something was actually applied, though: the reset writes
        # the calibrated gain back, and that value is only known once the
        # profile has been read.
        if tracker.applied_db is not None and not helper.compare_state()["bypass"]:
            # A switch may already have replaced our graph and its input gain.
            if tracker.wanted() and tracker.applied_db is not None:
                tracker.apply(0.0, enabled=False)
        tracker.end_session()


if __name__ == "__main__":
    main()
