import QtQuick
import Quickshell.Io

Item {
  id: root
  property string helperPath: ""
  property var sinks: []
  property var microphones: []
  property var status: ({ service: "unknown", enabled: false, profile: null, bypass: false })
  property var proposal: null
  property var positionSession: null
  property var _positionArguments: []
  // Asked for only when the comparison is on screen: it carries two full
  // curves, which have no business in every status refresh.
  property var micComparison: null
  property bool busy: process.running
  // A switch that lands in a fraction of a second is not a wait, and the
  // panel should not collapse or dim for it.  These are the quick phases;
  // everything else (measuring, fitting, checking, installing, rendering)
  // takes long enough that the panel says so while it runs.
  readonly property var _quickPhases: ["relevel", "deepbass", "loudness", "bypass", "library",
                                        "status", "devices", "cache", "mics", "output",
                                        "export", "vendor"]
  // What the last export wrote and where, shown next to the buttons that did it.
  property string exportNote: ""
  readonly property bool working: busy && _quickPhases.indexOf(phase) < 0
  // The proposal is reassigned only when its content changed, so the rows
  // drawn from it are not rebuilt for a refresh that brought the same thing.
  property string _proposalKey: ""
  function setProposal(next) {
    var value = (next === undefined) ? null : next
    var key = JSON.stringify(value)
    if (key === _proposalKey) return
    _proposalKey = key
    proposal = value
  }
  property string phase: ""
  property string error: ""
  property string message: ""
  // What a failure offers to do instead, when it offers anything:
  // { microphone, description, channel }.  Gone as soon as something else runs.
  property var offer: null
  // Calibrations other people shared for this machine's model, as the last
  // lookup found them: { consent, profiles, checked_at, uploads, uploads_listed }.  Looking
  // needs a yes given once; until then nothing is asked of anyone.
  property var registry: ({ consent: null, profiles: [] })
  // What the last press on Share answered: { state: "confirm" | "uploaded" | "browser", ... }.
  // Nothing about sharing is asked of anyone before a press, the GitHub tool's sign-in included.
  // A question ("confirm") names the account and, by its digest, the exact content it is about.
  property var shareStatus: null
  property string shareNote: ""
  // Which calibration that answer describes; another one playing makes it stale.
  property string _shareFor: ""
  // The speaker and microphone picked by hand, as the helper keeps them
  // across a restart of the shell: { sink, mic, channel }.
  property var chosen: ({})
  property string _stdout: ""
  property string _stderr: ""
  // The helper is ours, but its output is still input to this process: the
  // shell hosts every widget, so a run that never stops printing must not be
  // allowed to grow without bound here.  Collected in chunks against a budget
  // rather than whole, and the run is killed the moment it goes over.
  readonly property int _maxOutput: 262144
  readonly property int _maxError: 8192
  property bool _overflowed: false
  // The end of the error stream that is not a whole line yet.
  property string _errorLine: ""

  // What the panel starts by itself: opening it, refreshing, remembering a
  // pick.  None of these is an answer to a failure, so none of them may take
  // the failure off the screen; only something the user starts does that.
  readonly property var _ownPhases: ["status", "devices", "cache", "mics", "remember", "registry"]
  function start(operation, arguments) {
    if (busy || helperPath === "") return
    if (["measure", "verify", "refit", "refine", "relevel", "library", "deepbass", "loudness"].indexOf(operation) >= 0) {
      shareStatus = null
      shareNote = ""
    }
    phase = operation
    if (_ownPhases.indexOf(operation) < 0) {
      error = ""
      offer = null
    }
    message = operation === "measure"
      ? "Setting microphone level before the sweeps. Keep quiet…"
      : operation === "library" ? "Switching…"
      : operation === "bypass" ? "Switching…"
      : operation === "verify" ? "Setting microphone level before checking the calibration…"
      : operation === "refine" ? "Improving from the last check…"
      : operation === "deepbass" ? "Switching deep bass…"
      : operation === "loudness" ? "Switching loudness compensation…"
      : operation === "relevel" ? "Switching…"
      : operation === "export" ? "Exporting the calibration…"
      : operation === "vendor" ? "Rendering the Omarchy tuning…"
      : operation === "vendortry" ? "Installing the exported tuning through Omarchy's own installer…"
      : operation === "vendorrestore" ? "Bringing the calibration back…"
      : operation === "import" ? "Loading the shared calibration…"
      : operation === "refit" ? "Applying…"
      : operation === "remember" || operation === "registry" || operation === "status" ? message
      : operation === "registryload" ? "Loading the shared calibration…"
      : operation === "share" ? "Sharing the calibration…" : "Working…"
    _stdout = ""
    _stderr = ""
    _errorLine = ""
    _overflowed = false
    killTimer.stop()
    // Keep mise/user-site packages from shadowing Arch's matched NumPy/SciPy
    // pair.  -s disables only the user site; /usr/lib Python packages remain.
    process.command = ["/usr/bin/env", "-u", "PYTHONHOME", "-u", "PYTHONPATH",
                       "/usr/bin/python3", "-B", "-s", helperPath].concat(arguments)
    process.running = true
  }

  // Plain-language label for a profile: what the two simple toggles are set to.
  function simpleLabel(profile) {
    if (!profile) return ""
    var parts = []
    if ((profile.measurement || {}).positions) parts.push("3 positions")
    parts.push(profile.bass === "full" ? "Fuller bass on" : "Fuller bass off")
    var loudness = profile.loudness || "protected"
    parts.push(loudness === "matched" ? "Louder on"
      : loudness === "balanced" ? "Louder halfway" : "Louder off")
    if (profile.loudness_compensation === "on") parts.push("Loudness on")
    if (profile.voicing === "warm") parts.push("warm voicing")
    return parts.join(" · ")
  }
  // Technical label: "warm · full bass · matched".
  function optionsLabel(profile) {
    if (!profile) return ""
    var voicing = profile.voicing === "neutral" ? "flat" : "warm"
    var bass = profile.bass === "full" ? "full bass" : "normal bass"
    var loudness = profile.loudness || "protected"
    return voicing + " · " + bass + " · " + loudness
  }
  // The row of the calibration list that is playing right now.
  function playingSummary() {
    var rows = status.library || []
    for (var index = 0; index < rows.length; index++)
      if (rows[index].playing === true) return rows[index]
    return null
  }
  function playingLabel() {
    var summary = playingSummary()
    if (summary && summary.label) return summary.label
    return status.profile ? optionsLabel(status.profile) : ""
  }
  function optionArguments(options) {
    return ["--voicing", options.voicing || "neutral",
            "--loudness", options.loudness || "protected",
            "--bass", options.bass || "normal",
            "--channel-trim", options.channelTrim || "off"]
  }

  // Draw the last known answer straight away.  The real query is already on
  // its way and lands on top of this, so a stale cache is visible for a few
  // dozen milliseconds at most and never decides anything.
  function applyCachedStatus(raw) {
    if (busy || status.service !== "unknown") return false
    try {
      var payload = JSON.parse(String(raw || ""))
      if (!payload || !payload.service) return false
      status = payload
      setProposal(payload.proposal || null)
      return true
    } catch (exception) {
      return false
    }
  }
  // Asking while something else is running used to drop the request on the
  // floor, which left the device list showing whatever it last managed to
  // fetch: a microphone plugged in since then simply never appeared.  A
  // refresh asked for now happens, even if it has to wait its turn.
  property bool _refreshPending: false
  // A finished measurement changes the archive, so a comparison already on
  // screen is out of date the moment it lands.
  property bool _micsPending: false
  // The status says when each microphone last measured.  Curves on screen
  // that predate that are fetched again, whichever run changed the archive: a
  // measurement, a reset, a restore.  Nothing is fetched until the panel has
  // asked for the curves once.
  property string _micsKey: ""
  function _archiveKey(payload) {
    var archive = (payload || {}).microphones || {}
    return String((archive.internal || {}).created_at || "") + "|"
      + String((archive.external || {}).created_at || "")
  }
  onStatusChanged: if (micComparison !== null && _archiveKey(status) !== _micsKey) loadMicrophones()
  function refresh() {
    if (busy) { _refreshPending = true; return }
    start("devices", ["devices-json"])
  }
  // Draw from the last known state before the full check answers.  The helper
  // reads that file, not the panel: it lives at a predictable name that any
  // process running as this user could replace with a symlink or a pipe, and
  // this is the shell.
  function loadCache() { if (!busy) start("cache", ["status-cache-json"]) }
  // The two microphones, side by side.
  function loadMicrophones() {
    if (busy) { _micsPending = true; return }
    start("mics", ["microphone-comparison-json"])
  }
  function refreshStatus() { start("status", ["status-json"]) }
  // The registry.  A lookup the panel makes by itself is quiet: offline is not an error on the screen.
  function registryAnswer(answer) { start("registry", ["registry-consent-json", "--answer", answer]) }
  function registryLookup(refresh) {
    if (busy) return
    start("registry", ["registry-lookup-json", "--quiet"].concat(refresh ? ["--refresh"] : []))
  }
  function registryLoad(identifier) { start("registryload", ["registry-load-json", "--id", String(identifier)]) }
  // When the question was put.  A second click that was already on its way
  // when it appeared is not an answer to it.
  property double shareAskedAt: 0
  property bool shareUploading: false
  function share(confirmed) {
    if (confirmed && Date.now() - shareAskedAt < 1000) return
    shareUploading = confirmed === true
    // Agreeing is to the account and to the content that were shown, so both go
    // along and the helper holds the share to them: anything else by then is not sent.
    var account = shareStatus ? String(shareStatus.account || "") : ""
    var digest = shareStatus ? String(shareStatus.digest || "") : ""
    start("share", ["share-json"].concat(confirmed ? ["--confirmed"] : [],
                                         confirmed && account !== "" ? ["--account", account] : [],
                                         confirmed && digest !== "" ? ["--digest", digest] : []))
  }
  function declineShare() {
    if (busy) return
    shareStatus = null
    shareNote = ""
  }
  // Only ever the registry's own pages, whatever a reply says.
  // The two pages this ever opens, each in its whole shape: a submission's
  // issue, and the registry's form with a title made of plain words.
  readonly property var _registryPages: [
    /^https:\/\/github\.com\/thefreshoffice\/omarchy-speaker-profiles\/issues\/[0-9]{1,9}$/,
    /^https:\/\/github\.com\/thefreshoffice\/omarchy-speaker-profiles\/issues\/new\?template=profile\.yml&title=[A-Za-z0-9+%._()-]{1,300}$/
  ]
  function openRegistryPage(url) {
    var address = String(url || "")
    if (address.length > 600) return
    for (var index = 0; index < _registryPages.length; index++)
      if (_registryPages[index].test(address)) { Qt.openUrlExternally(address); return }
  }
  // When the list was last asked for by itself, so that being offline does
  // not turn every status poll into another request.
  property double _registryAskedAt: 0
  // Keep a hand-picked speaker and microphone across a restart.  The newest
  // pick wins when several arrive while something else holds the process.
  property var _rememberPending: null
  function rememberSelection(sink, mic, channel) {
    var arguments = ["remember-selection-json"]
    if (sink) arguments.push("--sink", sink)
    if (mic) arguments.push("--mic", mic)
    arguments.push("--channel", String(Math.max(0, Number(channel) || 0)))
    if (busy) { _rememberPending = arguments; return }
    start("remember", arguments)
  }
  // Measure; with install=true the result is installed and played as soon as
  // it passes, so one press does the whole job.
  function measure(sink, mic, channel, options, install, threePositions) {
    if (busy || positionSession) return
    if (!threePositions) setProposal(null)
    var arguments = ["calibrate-json", "--progress", "--sink", sink, "--mic", mic,
                     "--channel", String(channel)].concat(optionArguments(options))
    if (options.micCalibrationFile && options.micCalibrationFile.length > 0)
      arguments.push("--mic-cal-file", options.micCalibrationFile)
    if (install) arguments.push("--install")
    _positionArguments = threePositions ? arguments.slice() : []
    if (threePositions) arguments.push("--position", "center")
    start("measure", arguments)
  }
  function continuePositions() {
    if (busy || !positionSession) return
    start("measure", _positionArguments.concat(["--position", positionSession.next_position,
                                                "--session", positionSession.session]))
  }
  function cancelPositions() {
    if (busy || !positionSession) return
    var token = positionSession.session
    positionSession = null
    _positionArguments = []
    start("cancelPositions", ["cancel-positions-json", "--session", token])
  }
  // Re-fit the last recorded sweeps with different options and play the
  // result; what played before stays in the list.
  function refit(options) {
    start("refit", ["reanalyze-saved-json"].concat(optionArguments(options)).concat(["--install"]))
  }
  // The calibration list: a click plays one, live or without a break; the
  // pin keeps one past the last ten; delete drops one that is not playing.
  // The id is one the helper listed, and it checks it again.
  function playEntry(identifier) { start("library", ["library-play-json", "--id", String(identifier)]) }
  function pinEntry(identifier, pinned) {
    start("library", ["library-pin-json", "--id", String(identifier), "--pinned", pinned ? "on" : "off"])
  }
  function deleteEntry(identifier) { start("library", ["library-delete-json", "--id", String(identifier)]) }
  // Bass and loudness without a refit: the fit already holds both answers.
  function relevel(options) {
    start("relevel", ["relevel-json", "--bass", options.bass || "normal",
                      "--loudness", options.loudness || "protected"])
  }
  // Hand the calibration that is playing to someone, or take theirs in.  The
  // name is one the helper listed from the Downloads folder; it checks it again.
  function exportProfile() { start("export", ["export-json"]) }
  // The same calibration in the layout Omarchy ships its own tunings in.
  function exportVendor() { start("vendor", ["vendor-tuning-json"]) }
  // Hear the rendered tuning as Omarchy installs it, and come back.
  function vendorTry() { start("vendortry", ["vendor-try-json"]) }
  function vendorRestore() { start("vendorrestore", ["vendor-restore-json"]) }
  function importProfile(name) { start("import", ["import-json", "--file", String(name)]) }
  function disable() { start("disable", ["disable"]) }
  function bypass() { start("bypass", ["bypass-toggle"]) }
  // Put the sound back through the calibration after the output moved.
  function useCalibratedOutput() { start("output", ["use-calibrated-output"]) }
  function verify() { start("verify", ["verify-json", "--progress"]) }
  function refine() { start("refine", ["refine-json", "--install", "--progress"]) }
  // One button: installs the add-on the first time, switches it after that.
  function deepBass() { start("deepbass", ["deep-bass-toggle"]) }
  // Package installation runs in a separate terminal. Recheck for two minutes.
  Timer {
    id: setupPoll
    interval: 4000
    repeat: true
    property int remaining: 0
    onTriggered: {
      if (--remaining <= 0) {
        stop()
        if (!root.busy) root.message = "Reopen the panel after completing package setup."
      } else if (!root.busy) root.refreshStatus()
    }
  }
  function installMeasurementSupport() {
    start("support", ["install-measurement-support"])
  }
  function loudnessCompensation() { start("loudness", ["loudness-toggle"]) }

  // What the check found, the improvement first.  A failed check says so first.
  function verificationSummary(check) {
    if (!check) return ""
    if (check.verdict === "inconclusive")
      return "The check could not measure cleanly, so it says nothing about the calibration."
    var errors = check.target_error_db || {}
    var off = Number((check.model_error_db || {}).rms || 0).toFixed(1)
    var before = Number(errors.before), measured = Number(errors.measured)
    var note = (check.notes && check.notes.length > 0) ? check.notes[0] : "off plan by " + off + " dB."
    if (check.verdict === "fail" || !(before > 0) || !(measured < before))
      return check.verdict === "pass" ? "Check passed · " + off + " dB from the plan"
        : "Check " + String(check.verdict) + ": " + note
    return Math.round(100 * (before - measured) / before) + "% closer to the target"
      + (check.verdict === "pass" ? " · check passed" : "\nCheck " + String(check.verdict) + ": " + note)
  }

  // Append one chunk if it fits, and stop the run if it does not.  Killing on
  // overflow is the point: truncating would leave a half-read JSON document
  // that parses into something arbitrary.
  function _collect(chunk, isError) {
    if (_overflowed) return
    var limit = isError ? _maxError : _maxOutput
    var current = isError ? _stderr : _stdout
    if (current.length + chunk.length > limit) {
      _overflowed = true
      _stdout = ""
      _stderr = ""
      process.signal(15)
      killTimer.restart()
      return
    }
    if (isError) _stderr += chunk
    else _stdout += chunk
  }

  // The error stream carries the helper's progress lines between its
  // messages, so it is taken apart into lines here.  It is read in chunks all
  // the same: a reader that splits lines itself holds a whole line in memory
  // before any limit applies to it, and a line need never end.
  function _collectError(chunk) {
    if (_overflowed) return
    var lines = (_errorLine + chunk).split("\n")
    var rest = lines.pop()
    for (var i = 0; i < lines.length; i++) _errorLineRead(lines[i])
    if (rest.length > _maxError) {
      _errorLine = ""
      _collect(rest, true)
      return
    }
    _errorLine = rest
  }

  function _errorLineRead(line) {
    if ((phase === "measure" || phase === "verify" || phase === "refine") && line.startsWith("progress "))
      // Shown in the panel's heading, which the shell draws: no markup.
      message = line.slice(9, 200).replace(/[<>&]/g, "")
    else _collect(line + "\n", true)
  }

  function _finishError() {
    var rest = _errorLine
    _errorLine = ""
    if (rest.length) _errorLineRead(rest)
  }

  // The panel starts with three reads, one after the other: the last known
  // state, the devices, the status.  The status is also what keeps the volume
  // follower on the version of the plugin that is installed, so it is asked
  // for whether or not the two before it gave an answer.
  function _continueStartup(ended) {
    if (ended === "cache") Qt.callLater(root.refresh)
    else if (ended === "devices") Qt.callLater(root.refreshStatus)
  }

  // If the term did not land, insist.
  Timer {
    id: killTimer
    interval: 2000
    onTriggered: if (process.running) process.signal(9)
  }

  // Whatever the run was, if a refresh was asked for while it held the
  // process, do it now.
  onBusyChanged: if (!busy && (_refreshPending || _micsPending || _rememberPending)) Qt.callLater(function () {
    if (root.busy) return
    if (root._rememberPending) {
      var remembered = root._rememberPending
      root._rememberPending = null
      root.start("remember", remembered)
      return
    }
    if (root._refreshPending) {
      root._refreshPending = false
      root.start("devices", ["devices-json"])
      return
    }
    if (root._micsPending) {
      root._micsPending = false
      root.start("mics", ["microphone-comparison-json"])
    }
  })

  Component.onDestruction: if (process.running) process.signal(15)

  Process {
    id: process
    running: false
    command: []
    stdout: SplitParser {
      splitMarker: ""
      onRead: function (chunk) { root._collect(chunk, false) }
    }
    stderr: SplitParser {
      splitMarker: ""
      onRead: function (chunk) { root._collectError(chunk) }
    }
    onExited: function(exitCode) {
      root._finishError()
      // It has ended.  Left running, the timer would end the next run in its place.
      killTimer.stop()
      var raw = String(root._stdout || "").trim()
      var err = String(root._stderr || "").trim()
      var ended = root.phase
      // The last known state is only there to draw from sooner: without it
      // the status that follows says the same, so its failure is not shown.
      var shown = ended !== "cache"
      if (root._overflowed) {
        if (shown) root.error = "The helper produced more output than the panel will read."
        root.message = ""
        root.phase = ""
        root._continueStartup(ended)
        return
      }
      if (exitCode !== 0) {
        // A failure that offers something arrives as one JSON document.
        try {
          var failure = JSON.parse(raw)
          if (failure && typeof failure.error === "string") {
            var offered = failure.offer
            root.offer = (offered && typeof offered.microphone === "string") ? offered : null
            root.error = failure.error
            root.message = ""
            root.phase = ""
            return
          }
        } catch (notJson) {}
        if (shown) root.error = err || raw || "Operation failed"
        root.message = ""
        root.phase = ""
        root._continueStartup(ended)
        return
      }
      try {
        if (root.phase === "devices") {
          var devices = JSON.parse(raw)
          root.chosen = devices.chosen || ({})
          root.sinks = devices.sinks || []
          root.microphones = devices.microphones || []
          root.message = ""
          root.phase = ""
          Qt.callLater(root.refreshStatus)
          return
        }
        if (root.phase === "remember") {
          root.chosen = (JSON.parse(raw) || {}).chosen || root.chosen
          root.phase = ""
          return
        }
        if (root.phase === "output") {
          var moved = JSON.parse(raw)
          root.status = moved
          root.message = moved.message || ""
          root.phase = ""
          return
        }
        if (root.phase === "support") {
          var support = JSON.parse(raw)
          root.message = support.message || ""
          if (support.started) {
            setupPoll.remaining = 30
            setupPoll.restart()
          }
          root.phase = ""
          Qt.callLater(root.refreshStatus)
          return
        }
        if (root.phase === "mics") {
          // Which archive these curves describe, so a status that says the
          // same needs no second fetch.
          root._micsKey = root._archiveKey(root.status)
          root.micComparison = JSON.parse(raw)
          root.message = ""
          root.phase = ""
          return
        }
        if (root.phase === "cache") {
          root.applyCachedStatus(raw)
          root.message = ""
          root.phase = ""
          Qt.callLater(root.refresh)
          return
        }
        if (root.phase === "status") {
          var statusPayload = JSON.parse(raw)
          root.status = statusPayload
          var packages = statusPayload.measurementSupport
          if (setupPoll.running && packages && packages.available && !(packages.recommended || []).length) {
            setupPoll.stop()
            root.message = "Setup complete. Ready to calibrate."
          }
          if (root.shareStatus && root._shareFor !== String((statusPayload.profile || {}).created_at || "")) {
            root.shareStatus = null
            root.shareNote = ""
          }
          // A question is about one exact content.  Once a share would be of
          // another (a calibration loaded, a check run, a setting switched,
          // here or anywhere else), it is no longer being asked.
          if (root.shareStatus && root.shareStatus.state === "confirm"
              && String(root.shareStatus.digest || "") !== String((statusPayload.registry || {}).share_digest || "")) {
            root.shareStatus = null
            root.shareNote = ""
          }
          if (statusPayload.registry) {
            root.registry = statusPayload.registry
            // After a yes, the list keeps itself current: the helper asks the
            // registry at most once a day, and quietly.
            var lookedAt = Number(statusPayload.registry.checked_at || 0)
            if (statusPayload.registry.consent === "allowed" && Date.now() / 1000 - lookedAt > 86400
                && Date.now() - root._registryAskedAt > 3600 * 1000) {
              root._registryAskedAt = Date.now()
              Qt.callLater(function () { root.registryLookup(false) })
            }
          }
          root.setProposal(statusPayload.proposal || null)
          // A background refresh has nothing to report; leaving "Working…" on
          // screen makes an idle panel look busy.
          if (root.message === "Working…") root.message = ""
        }
        else if (root.phase === "cancelPositions") {
          root.message = "Three-position measurement canceled"
        }
        else if (root.phase === "measure" || root.phase === "refit" || root.phase === "refine") {
          var result = JSON.parse(raw)
          if (root.phase === "measure") {
            if (result.next_position) {
              root.positionSession = result
              root.message = ""
              root.phase = ""
              return
            }
            root.positionSession = null
            root._positionArguments = []
          }
          // A measurement is archived per microphone, so whatever comparison
          // is on screen no longer describes what is stored.
          if (root.micComparison) root._micsPending = true
          if (root.phase === "refine" && result.unchanged) {
            root.message = result.message
            root.phase = ""
            return
          }
          root.setProposal(result)
          var accepted = result.quality && result.quality.accepted
          if (accepted && result.installed) {
            root.status = Object.assign({}, root.status, { enabled: true, profile: result, bypass: false, verification: null })
            var refinement = ((result.measurement || {}).refinement) || {}
            root.message = root.phase === "measure"
              ? "Calibrated and playing: " + root.simpleLabel(result)
                + (root.status.library && root.status.library.length > 0
                   ? " · the one before is in the list" : "")
                + " · now check it to see your score"
              : root.phase === "refine"
                ? "Refit verified · measured target error "
                  + Number(refinement.verified.before_db).toFixed(2) + " → "
                  + Number(refinement.verified.measured_db).toFixed(2) + " dB"
                : "Applied: " + root.simpleLabel(result)
            if (result.activation === "restart") root.message += " · tuning restarted once"
            Qt.callLater(root.refreshStatus)
          } else if (accepted) {
            var count = result.fit ? Number(result.fit.filter_count || 0) : 0
            root.message = (root.phase === "refit" ? "Refit ready: " : "Measurement accepted: ")
              + root.optionsLabel(result) + " · " + count
              + (count === 1 ? " section" : " sections")
          } else
            root.message = "The measurement was rejected — see the guidance below and try again"
        } else if (root.phase === "relevel") {
          var levelled = JSON.parse(raw)
          root.status = Object.assign({}, root.status, { profile: levelled.profile, bypass: false, verification: null })
          if (levelled.proposal) root.setProposal(levelled.proposal)
          root.message = levelled.message || ""
          Qt.callLater(root.refreshStatus)
        } else if (root.phase === "library") {
          // The helper answers with the whole status, as it is after the change.
          var listed = JSON.parse(raw)
          root.status = listed
          root.message = listed.message || ""
        } else if (root.phase === "export") {
          var exported = JSON.parse(raw)
          root.message = "Exported"
          root.exportNote = exported.message || ""
          Qt.callLater(root.refreshStatus)
        } else if (root.phase === "vendor") {
          var rendered = JSON.parse(raw)
          root.message = "Rendered"
          root.exportNote = rendered.message || ""
          Qt.callLater(root.refreshStatus)
        } else if (root.phase === "vendortry" || root.phase === "vendorrestore") {
          var trial = JSON.parse(raw)
          root.message = trial.message || ""
          Qt.callLater(root.refreshStatus)
        } else if (root.phase === "registry") {
          // An answer that came through is not unreachable, whatever the last one was.
          root.registry = Object.assign({}, root.registry, { unreachable: undefined }, JSON.parse(raw))
        } else if (root.phase === "registryload") {
          var fetched = JSON.parse(raw)
          if (fetched.profile && fetched.profile.installed)
            root.status = Object.assign({}, root.status, { enabled: true, profile: fetched.profile, bypass: false })
          root.message = fetched.message || "Loaded"
          Qt.callLater(root.refreshStatus)
        } else if (root.phase === "share") {
          var pressed = JSON.parse(raw)
          root.shareStatus = pressed
          root._shareFor = String((root.status.profile || {}).created_at || "")
          // A question comes with words only when it is put again: what was agreed to had changed.
          root.shareNote = String(pressed.message || "")
          if (pressed.state === "confirm") root.shareAskedAt = Date.now()
          if (pressed.state === "uploaded") {
            root.registry = Object.assign({}, root.registry, { shared_url: pressed.url })
            root.message = "Shared with everyone"
          } else if (pressed.state === "browser") {
            root.message = ""
            root.openRegistryPage(pressed.url)
          } else root.message = ""
        } else if (root.phase === "import") {
          var loaded = JSON.parse(raw)
          if (loaded.profile && loaded.profile.installed)
            root.status = Object.assign({}, root.status, { enabled: true, profile: loaded.profile, bypass: false })
          root.message = loaded.message || "Loaded"
          Qt.callLater(root.refreshStatus)
        } else if (root.phase === "verify") {
          var check = JSON.parse(raw)
          if (!check.restored)
            root.status = Object.assign({}, root.status, { verification: check })
          root.message = check.restored ? check.message : ""
          // A check changes what sharing would publish and how it scores;
          // the next step and the share rows read that from the status.
          Qt.callLater(root.refreshStatus)
        } else if (root.phase === "deepbass") {
          var bass = JSON.parse(raw)
          root.status = Object.assign({}, root.status, {
            bassEnhancer: bass,
            deepBass: bass.deep_bass !== undefined ? bass.deep_bass : root.status.deepBass
          })
          root.message = bass.message || ""
          Qt.callLater(root.refreshStatus)
        } else if (root.phase === "loudness") {
          var loudness = JSON.parse(raw)
          root.status = Object.assign({}, root.status, {
            loudnessCompensation: loudness.loudness_compensation,
            loudnessTracker: loudness.tracker
          })
          root.message = loudness.message || ""
          Qt.callLater(root.refreshStatus)
        } else if (root.phase === "bypass") {
          var bypassPayload = JSON.parse(raw)
          root.status = Object.assign({}, root.status, { compare: bypassPayload, bypass: bypassPayload.bypass })
          var match = Number(bypassPayload.level_match_db || 0)
          root.message = bypassPayload.bypass
            ? "Calibration off — the plain speakers"
              + (match < -0.05 ? ", turned down " + Math.abs(match).toFixed(1)
                                 + " dB to the same loudness so only the tone changes" : "")
            : "Calibration switched on"
        } else if (root.phase === "disable") {
          root.status = Object.assign({}, root.status, { service: "inactive", enabled: false })
          root.message = "Calibration stopped and removed from the output"
        }
      } catch (exception) {
        if (shown) root.error = "Invalid response from calibration helper"
        root.phase = ""
        root._continueStartup(ended)
        return
      }
      root.phase = ""
    }
  }
}
