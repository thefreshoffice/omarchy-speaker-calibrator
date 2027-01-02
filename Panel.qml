import QtQuick
import QtQuick.Controls as QQC
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Panel {
  id: root
  moduleName: "thefreshoffice.speaker-calibrator"
  ipcTarget: "thefreshoffice.speaker-calibrator.panel"
  manageIpc: false

  property var anchorItem: null
  property var hostWidget: null
  readonly property var barIdentity: hostWidget || root
  readonly property string helperPath: decodeURIComponent(
    String(Qt.resolvedUrl("speaker-calibrate.py")).replace(/^file:\/\//, ""))
  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color accent: Commons.Color.accent
  readonly property color urgent: bar ? bar.urgent : Commons.Color.urgent
  readonly property color dim: Util.alpha(foreground, 0.62)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family

  // The sound options, shared by the simple toggles and the advanced
  // selectors.  They follow the installed profile until the user changes them.
  property string voicingMode: "neutral"
  property string bassMode: "normal"
  property bool threePositions: false
  readonly property bool spatialProfile: !!((service.status.profile || {}).measurement || {}).positions
  readonly property bool canUpgradeBass: !bassProtection && localCalibration
    && !!service.proposal && service.proposal.created_at === service.status.profile.created_at
    && !!(service.proposal.quality || {}).accepted
  readonly property var bassProtection: ((service.status.profile || {}).fit || {}).bass_protection || null
  property string loudnessMode: "protected"
  property string channelTrimMode: "off"
  // The folds at the bottom, and the device pickers under Calibrate.  All
  // closed on every opening: what is used every day sits above them.
  property bool tuneOpen: false
  property bool shareOpen: false
  property bool detailsOpen: false
  property bool setupOpen: false
  // Which devices picked by hand are not connected, so a fallback stands in.
  property var missingDevices: []
  // Which share row was pressed, so its confirmation shows under that one.
  property bool shareFromStep: false
  // A score in a word: 67 reads like a poor grade and is a good profile.  The
  // same floors as the helper's score_band.
  function scoreBand(score) {
    var value = Number(score) || 0
    return value >= 80 ? "excellent" : value >= 60 ? "good" : value >= 40 ? "fair" : "rough"
  }
  // Words for one row of the calibration list.
  function librarySource(entry) {
    return entry.source === "shared" ? "shared for this model"
      : entry.source === "imported" ? "from a shared file" : "measured here"
  }
  function libraryTitle(entry) {
    if (entry.name) return String(entry.name)
    var parts = String(entry.label || "").split(" · ")
    return parts.slice(0, 2).join(" · ") || "Calibration"
  }
  function libraryDescription(entry) {
    var parts = String(entry.label || "").split(" · ")
    var bits = [root.librarySource(entry)]
    if (parts.length > 2) bits.push(parts.slice(2).join(" · "))
    if (entry.pinned === true) bits.push("pinned")
    if (entry.playing === true) bits.unshift("Playing now")
    return bits.join("  ·  ")
  }
  // One's own uploads whose calibration is still in the list.  Once the list
  // has let that calibration go, the registry's copy is the way back to it.
  function ownListed() {
    var listed = service.registry.uploads_listed
    return Array.isArray(listed) ? listed : Object.keys(service.registry.uploads || {})
  }
  // The registry's calibrations for this model that are worth offering: not
  // the ones already in the list, which play from there, and not one's own
  // uploads while the calibration they were shared from is listed.
  function registryRows() {
    if (service.registry.consent !== "allowed") return []
    var own = root.ownListed()
    return (service.registry.profiles || []).filter(function (entry) {
      return root.libraryEntryFor(entry.id) === null && own.indexOf(entry.id) < 0
    })
  }
  function registryEmptyText() {
    var model = String((service.status.hardware || {}).label || "this model")
    var profiles = service.registry.profiles || []
    if (service.registry.unreachable) return "The registry could not be reached just now."
    if (profiles.length === 0)
      return "Nobody has shared a calibration for " + model + " yet. Calibrate, check it and share it, "
        + "and you will be the first."
    var own = root.ownListed()
    if (profiles.every(function (entry) { return own.indexOf(entry.id) >= 0 }))
      return "The only calibrations shared for " + model + " are your own."
    return "Everything shared for " + model + " is already in your list above."
  }
  // A registry row that is already in the list plays from the list.
  function libraryEntryFor(registryId) {
    var rows = service.status.library || []
    for (var index = 0; index < rows.length; index++)
      if (rows[index].registry === registryId) return rows[index]
    return null
  }
  // Words for one row of the registry's list for this machine.
  function registryLabel(entry) {
    return "Load: measured with " + (entry.microphone_kind === "built-in microphone" ? "the built-in microphones"
      : entry.microphone_kind === "external microphone" ? "an external microphone" : "a calibrated measuring microphone")
      + "  ·  " + scoreBand(entry.score) + ", score " + Number(entry.score || 0)
  }
  function registryDescription(entry) {
    var parts = []
    if (entry.created_at) parts.push("measured " + String(entry.created_at))
    if (entry.checked === "pass" || entry.checked === "warning")
      parts.push("checked" + (entry.checked_before_db !== null && entry.checked_after_db !== null
        ? ": " + Number(entry.checked_before_db).toFixed(1) + " → " + Number(entry.checked_after_db).toFixed(1) + " dB from the target"
        : ""))
    else parts.push("not checked")
    if (Number(entry.votes || 0) > 0) parts.push(Number(entry.votes) + " found it good")
    parts.push(Number(entry.tier) >= 3 ? "this exact machine" : "this model, another variant")
    return parts.join("  ·  ") + ". Plays it at once; what played before stays in the list."
  }
  // The selectors follow the calibration that plays: taken over again when
  // another one starts playing, and left alone while the user changes them.
  property string _optionsAdoptedFor: ""
  // Selected device rows; -1 until the device list arrives.
  property int sinkIndex: -1
  property int micIndex: -1
  // The devices picked by hand, by name.  A row index means nothing once the
  // list is fetched again, and it is fetched every time the panel opens.
  property string chosenSink: ""
  property string chosenMic: ""
  property int chosenChannel: 0

  function open() {
    root.controller.show()
    // Start at the top: reopening halfway down the page loses the reading of
    // the calibration the panel exists to give.
    scroller.contentY = 0
    // The panel outlives its openings, so the folds are closed here.
    root.tuneOpen = false
    root.shareOpen = false
    root.detailsOpen = false
    root.setupOpen = false
    root.threePositions = false
    service.refresh()
    // A question Share asked the last time the panel was open is not still being asked.
    if (service.shareStatus !== null && service.shareStatus.state === "confirm") {
      service.shareStatus = null
      service.shareNote = ""
    }
    root.shareFromStep = false
  }
  function close() { root.controller.hide() }
  function toggle() { root.opened ? close() : open() }
  function refresh() { service.refresh() }
  function closeForPopoutSwitch() { close() }
  function switchPanel(direction) {
    if (root.bar && typeof root.bar.switchPanelFrom === "function")
      return root.bar.switchPanelFrom(root.barIdentity, direction)
    return false
  }

  // ---- devices -------------------------------------------------------------
  function channelOptions() {
    var mic = service.microphones[root.micIndex]
    var count = mic ? Math.max(1, Number(mic.channels || 1)) : 1
    var result = []
    if (mic && mic.internal === true && count > 1) {
      result.push("All " + count + " built-in microphones — recommended")
      for (var index = 0; index < count; index++)
        result.push("Microphone " + (index + 1) + " only")
    } else {
      for (index = 0; index < count; index++) result.push("Channel " + (index + 1))
    }
    return result
  }
  function selectedChannelValue() {
    var mic = service.microphones[root.micIndex]
    var count = mic ? Math.max(1, Number(mic.channels || 1)) : 1
    if (mic && mic.internal === true && count > 1)
      return channelBox.currentIndex === 0 ? "all" : channelBox.currentIndex - 1
    return channelBox.currentIndex
  }
  function multiMicAvailable() {
    var mic = service.microphones[root.micIndex]
    return !!(mic && mic.internal === true && Number(mic.channels || 1) > 1)
  }
  function selectedMicIsInternal() {
    var mic = service.microphones[root.micIndex]
    return mic ? mic.internal === true : true
  }
  function deviceIndex(list, name) {
    if (!name) return -1
    for (var index = 0; index < list.length; index++)
      if (list[index].name === name) return index
    return -1
  }
  // A headset jack is listed as a microphone whether or not anything is in
  // it, on some laptops as a built-in one.  PipeWire says when a jack is
  // empty, and an empty one is never the automatic choice.
  function firstInternal(list) {
    for (var index = 0; index < list.length; index++)
      if (list[index].internal === true && list[index].available !== false) return index
    for (var any = 0; any < list.length; any++)
      if (list[any].internal === true) return any
    return list.length > 0 ? 0 : -1
  }
  // A laptop can expose an unplugged analog jack beside its real microphone
  // array, in either order.  PipeWire's default settles which built-in one
  // works; a default that is not built in (a dock's webcam, a headset) is
  // left to be picked by hand.
  function defaultInternal(list) {
    for (var index = 0; index < list.length; index++)
      if (list[index].default === true && list[index].internal === true
          && list[index].available !== false) return index
    return -1
  }
  // Which rows are selected, decided afresh whenever the lists or the status
  // arrive: the device picked by hand while it is connected, else the one the
  // calibration in use was made with, else the laptop's own (PipeWire's
  // default microphone when it is one of them).  Re-selecting
  // the built-in devices on every refresh forgot the choice each time the
  // panel was opened.
  function selectDevices() {
    var profile = service.status.profile || {}
    // A pick made before the shell was restarted counts as a pick.
    var kept = service.chosen || {}
    if (root.chosenSink === "" && kept.sink) root.chosenSink = kept.sink
    if (root.chosenMic === "" && kept.mic) {
      root.chosenMic = kept.mic
      root.chosenChannel = Math.max(0, Number(kept.channel) || 0)
    }
    // A device picked by hand that is gone is missing even when the
    // calibration's own device can stand in for it.
    var sink = deviceIndex(service.sinks, root.chosenSink)
    var sinkMissing = sink < 0 && root.chosenSink !== ""
    if (sink < 0) sink = deviceIndex(service.sinks, (profile.speaker || {}).name)
    if (sink < 0) sink = firstInternal(service.sinks)
    root.sinkIndex = sink
    var mic = deviceIndex(service.microphones, root.chosenMic)
    var micMissing = mic < 0 && root.chosenMic !== ""
    if (mic < 0) mic = deviceIndex(service.microphones, (profile.microphone || {}).name)
    if (mic < 0) mic = defaultInternal(service.microphones)
    if (mic < 0) mic = firstInternal(service.microphones)
    // A device picked by hand that is not connected: the fallback stands in,
    // and the line under Calibrate says so rather than measuring quietly
    // with something else.
    root.missingDevices = (sinkMissing ? ["speakers"] : []).concat(micMissing ? ["microphone"] : [])
    var before = root.micIndex >= 0 && service.microphones[root.micIndex]
      ? service.microphones[root.micIndex].name : ""
    var after = mic >= 0 ? service.microphones[mic].name : ""
    root.micIndex = mic
    // A different microphone has different channels; the same one keeps its
    // channel, which the refreshed list would otherwise reset.
    if (before !== "" && before !== after) root.chosenChannel = 0
    Qt.callLater(function () {
      channelBox.currentIndex = Math.max(0, Math.min(root.chosenChannel, channelBox.count - 1))
    })
  }

  // ---- options -------------------------------------------------------------
  function options() {
    return { voicing: root.voicingMode, bass: root.bassMode, loudness: root.loudnessMode,
             channelTrim: root.channelTrimMode, micCalibrationFile: micCalPath.text.trim() }
  }
  function hasMeasurement() {
    return service.proposal !== null && service.proposal !== undefined
      && service.proposal.measurement !== undefined
  }
  // The level switches: a gain and the bass shelf, applied live.  A voicing
  // or channel balance waiting for its refit stays waiting; its own row
  // fits it, so a level switch never starts a refit nobody pressed.
  function applyOptions() {
    if (service.status.profile) service.relevel(root.options())
  }
  function adoptOptions(profile) {
    if (!profile) return
    root.voicingMode = profile.voicing === "warm" ? "warm" : "neutral"
    root.bassMode = profile.bass === "full" ? "full" : "normal"
    root.loudnessMode = profile.loudness || "protected"
    root.channelTrimMode = profile.channel_trim === "auto" ? "auto" : "off"
  }

  // One line under the Deep bass switch: what it is, or what pressing it does.
  function deepBassDescription() {
    return service.status.deepBass === "on"
      ? "On. Suggests low notes these speakers cannot play."
      : "Off. On, it suggests low notes these speakers cannot play."
  }
  // "Recalibrate" says nothing about which microphone did the one in use.
  // Each row now carries its own history: whether it has measured at all,
  // when, and whether that measurement is the calibration playing right now.
  // One record is kept per kind, so with several external microphones
  // connected it belongs to one of them: the device it names, or for a
  // record from before the device was kept, the one with its label.
  function microphoneRecord(entry) {
    var archive = (service.status.microphones || {})
    var record = entry.internal ? archive.internal : archive.external
    if (!record) return null
    var ownRecord = record.name ? record.name === entry.name
                                : record.microphone === entry.description
    return ownRecord ? record : null
  }
  function microphoneNote(entry) {
    var record = microphoneRecord(entry)
    if (!record) return "Never measured"
    // One short line that fits: a date and whether this is the calibration
    // playing.  The verdict follows as its own word, because it is a button.
    var when = Qt.formatDate(new Date(record.created_at), "d MMM yyyy")
    var active = ((service.status.profile || {}).microphone || {})
    var parts = ["Measured " + when]
    if (active.name === entry.name) parts.push("the calibration in use")
    return parts.join("  ·  ")
  }
  // A verdict other than pass, as one word; its reasons wait behind a click
  // on it, so the caption stays one line until someone asks.
  function microphoneVerdict(entry) {
    var record = microphoneRecord(entry)
    if (!record || !record.verdict || record.verdict === "pass") return ""
    return record.verdict
  }
  function microphoneReasons(entry) {
    var record = microphoneRecord(entry)
    if (!record) return ""
    var reasons = (record.warnings || []).filter(function (text) { return text })
    // An older record kept only the word.
    if (!reasons.length) return "No reasons were kept for this measurement; measure again to see them."
    return reasons.join("\n")
  }
  // A check is only a check when it is made with the microphone the
  // calibration was made with, on the same channels: another microphone
  // measures the difference between microphones, not between the speakers
  // and the plan.  The helper refuses anything else; this says so first.
  function calibrationMicrophone() {
    return ((service.status.profile || {}).microphone) || null
  }
  function calibrationMicrophoneConnected() {
    var mic = calibrationMicrophone()
    if (!mic) return false
    for (var i = 0; i < service.microphones.length; i++)
      if (service.microphones[i].name === mic.name) return true
    return false
  }
  function checkDescription() {
    var mic = calibrationMicrophone()
    if (!mic) return "Measure again through the corrected output and compare it with the plan"
    var kind = mic.internal ? "internal mic" : "external mic"
    if (!calibrationMicrophoneConnected())
      return "Needs the " + kind + " this calibration was made with ("
        + String(mic.description || mic.name) + "), which is not connected"
    if (root.spatialProfile)
      return "Return the microphone to the center. This check and score cover that position only."
    return "Measure again with the " + kind + " this calibration was made with, "
      + "through the corrected output, and compare it with the plan"
  }
  // A loaded calibration says where it came from, and whether that is here.
  function importedNote() {
    var imported = service.status.profile ? service.status.profile.imported : null
    if (!imported) return ""
    var matches = imported.matches || {}
    var file = String(imported.file || "a shared file")
    var from = String((imported.hardware || {}).label || "another machine")
    if (matches.machine === true)
      return "Loaded from " + file + ", made on this model (" + from + ")"
        + (matches.speakers === true ? "." : ", through a different speaker device; it now points at yours.")
    return "Loaded from " + file + ". It was made on " + from + "; this is "
      + String(imported.this_machine || "a different machine")
      + ". Speakers differ between models, so it may sound wrong here; "
      + "your own calibrations are one click away in the list."
  }
  function importedMismatch() {
    var imported = service.status.profile ? service.status.profile.imported : null
    return !!(imported && imported.matches && imported.matches.machine !== true)
  }
  function sharedDescription(entry) {
    if (!entry || entry.valid !== true)
      return "Cannot be loaded: " + String((entry || {}).reason || "not a calibration file")
    var matches = entry.matches || {}
    var parts = []
    if (entry.microphone) parts.push(String(entry.microphone))
    if (entry.created_at) parts.push(String(entry.created_at).slice(0, 10))
    parts.push(matches.machine === true ? "made on this model" : "made on another model, warning on load")
    return parts.join("  ·  ")
  }
  // The three folds say what is inside them while closed.
  function tuneSummary() {
    var parts = [root.voicingMode === "warm" ? "Warm" : "Flat",
                 ({ protected: "Clean", balanced: "Balanced", matched: "Loud" })[root.loudnessMode] || "Clean"]
    if (root.channelTrimMode === "auto") parts.push("balance auto")
    return parts.join("  ·  ")
  }
  function shareSummary() {
    var parts = []
    if (String((service.registry || {}).shared_url || "") !== "") parts.push("shared online")
    if (service.status.vendorTrial === true) parts.push("Omarchy tuning playing")
    return parts.join("  ·  ")
  }
  function detailsSummary() {
    var quality = service.proposal ? service.proposal.quality : null
    if (!quality) return "no measurement yet"
    var warnings = (quality.warnings || []).length
    return (quality.accepted ? "accepted" : "rejected")
      + (warnings > 0 ? "  ·  " + warnings + (warnings === 1 ? " warning" : " warnings") : "")
  }
  function loudnessNote() {
    return root.loudnessMode === "matched"
      ? "As loud as without the calibration; at full volume the limiter works harder."
      : root.loudnessMode === "balanced"
        ? "Half of the loudness the correction takes away comes back."
        : "Cleanest, a little quieter than without the calibration."
  }
  readonly property bool canMeasure: (service.status.measurementSupport || {}).available !== false
  readonly property var currentCheck: service.status.verification && service.status.verification.stale === false
    ? service.status.verification : null
  readonly property bool localCalibration: !!(service.status.profile && !service.status.profile.imported
    && service.status.enabled && !service.status.vendorTrial)
  readonly property bool checkFailed: !!(currentCheck && currentCheck.verdict === "fail")
  readonly property bool checked: !!(currentCheck && (currentCheck.verdict === "pass" || currentCheck.verdict === "warning"))
  readonly property var checkScore: currentCheck && currentCheck.verdict !== "inconclusive"
    ? (currentCheck.score !== undefined ? currentCheck.score : (service.status.registry || {}).share_score) : null

  function shareAgreeLabel() {
    var account = service.shareStatus ? String(service.shareStatus.account || "") : ""
    return account !== "" ? "I agree  ·  share as @" + account : "I agree  ·  copy it and open the form"
  }
  // Which account, that it is public and what goes along; the README has the full list.
  function shareConfirmText() {
    var account = service.shareStatus ? String(service.shareStatus.account || "") : ""
    return (root.checked ? "" : "Not checked yet. ")
      + "Public on GitHub " + (account !== "" ? "as @" + account : "under the account your browser is signed in with")
      + ", with this machine's model and measurements. No recordings or personal files."
  }
  function shareStepDescription() {
    var registry = service.registry || ({})
    var model = String((service.status.hardware || {}).label || "this machine")
    if (root.checkFailed)
      return "This check failed. Improve the calibration before sharing."
    return (root.checked ? "Publish the checked profile for " + model
        : "For " + model + "  ·  better to check it first")
      + (registry.share_replaces === true ? "  ·  replaces your earlier upload" : "")
  }
  // A refit is due when the fit's own options differ from what plays.
  function refitPending() {
    var playing = service.status.profile
    if (!playing) return false
    return (playing.voicing || "neutral") !== root.voicingMode
      || (playing.channel_trim || "off") !== root.channelTrimMode
  }
  // What the next calibration measures with.  The pickers open by themselves
  // before a first calibration or with no device to choose from; a device
  // picked by hand that is gone is named in the line under Calibrate.
  function setupForced() {
    return !service.status.profile || root.sinkIndex < 0 || root.micIndex < 0
  }
  function setupShown() { return root.setupOpen || root.setupForced() }
  function missingText() {
    return "The " + root.missingDevices.join(" and the ")
      + (root.missingDevices.length > 1 ? " you picked are" : " you picked is")
      + " not connected; until it is, the next calibration uses what is selected here."
  }
  function setupLabel() {
    var sink = root.sinkIndex >= 0 ? service.sinks[root.sinkIndex] : null
    var mic = root.micIndex >= 0 ? service.microphones[root.micIndex] : null
    return (sink ? sink.description : "No speakers") + "  ·  " + (mic ? mic.description : "no microphone")
  }
  // Under the summary line, on a line of its own that long device names cannot cut off.
  function missingNote() {
    return "The " + root.missingDevices.join(" and the ")
      + (root.missingDevices.length > 1 ? " you picked are" : " you picked is")
      + " not connected, so the next calibration uses what is named above."
  }
  // Shared files in Downloads that the list does not hold yet.
  function downloadRows() {
    return (service.status.sharedProfiles || []).filter(function (entry) { return entry.in_library !== true })
  }
  function currentOutputName() {
    return service.status.defaultSinkDescription
      || service.status.defaultSink || "another output"
  }
  // What the two microphones say, in words rather than decibels.
  function microphoneComparisonText() {
    var comparison = service.micComparison
    if (!comparison) return "Reading the stored measurements…"
    var haveInternal = !!comparison.internal
    var haveExternal = !!comparison.external
    if (!haveInternal && !haveExternal)
      return "Nothing measured yet. Calibrate once and the measurement is kept here."
    if (!haveExternal) {
      // Whether one is plugged in right now is a different question from
      // whether one has ever measured, and confusing the two reads as the
      // microphone not being detected.
      var connected = null
      for (var i = 0; i < service.microphones.length; i++)
        if (service.microphones[i].internal === false) {
          connected = service.microphones[i].description
          break
        }
      if (connected)
        return "Only the internal mic has measured so far. " + connected
          + " is connected and ready: choose it under MICROPHONE, place it where you "
          + "listen, and calibrate. Both curves then appear here together."
      return "Only the internal mic has measured so far, and no external mic is "
        + "connected. Plug a USB one in, middle-click the bar icon to pick it up, "
        + "and calibrate with it placed where you listen."
    }
    if (!haveInternal)
      return "Only the external mic has measured so far. Measure again with the "
        + "internal mic and both curves appear here together."
    var worst = comparison.worst
    if (!worst) return "Both measurements are stored."
    var amount = Math.abs(Number(worst.difference_db)).toFixed(1)
    var direction = Number(worst.difference_db) > 0 ? "more" : "less"
    return "The internal mic reads " + amount + " dB " + direction + " "
      + worst.band + " than the external mic, and the two differ by "
      + Number(comparison.rms_difference_db).toFixed(1) + " dB overall. That gap is "
      + "the microphone, not the speakers: the internal mic sits inside the case, "
      + "inches from one driver, while the external one sits where you listen."
  }
  // Draw both measured curves on one set of axes, shape only.
  function paintMicrophones(canvas, comparison) {
    var context = canvas.getContext("2d")
    context.clearRect(0, 0, canvas.width, canvas.height)
    if (!comparison) return
    var padLeft = 34, padRight = 8, padTop = 8, padBottom = 20
    var plotWidth = canvas.width - padLeft - padRight
    var plotHeight = canvas.height - padTop - padBottom
    var minFrequency = 80, maxFrequency = 16000
    // The vertical range follows the curves.  A microphone inside the case
    // and one at the listening spot can sit twenty decibels apart, and a
    // fixed window cut both off flat against its edges, which reads as no
    // graph at all.
    var lowest = -12, highest = 12
    var records = [comparison.internal, comparison.external]
    for (var r = 0; r < records.length; r++) {
      if (!records[r]) continue
      var fs = records[r].frequency_hz || [], ys = records[r].response_db || []
      var n = Math.min(fs.length, ys.length)
      for (var k = 0; k < n; k++) {
        var fq = Number(fs[k]), val = Number(ys[k])
        if (fq < minFrequency || fq > maxFrequency || !isFinite(val)) continue
        if (val < lowest) lowest = val
        if (val > highest) highest = val
      }
    }
    var step = highest - lowest > 36 ? 12 : 6
    var minDb = Math.max(-48, Math.floor(lowest / step) * step)
    var maxDb = Math.min(36, Math.ceil(highest / step) * step)
    function xFor(frequency) {
      return padLeft + (Math.log(frequency / minFrequency)
        / Math.log(maxFrequency / minFrequency)) * plotWidth
    }
    function yFor(value) {
      return padTop + ((maxDb - Math.max(minDb, Math.min(maxDb, value)))
        / (maxDb - minDb)) * plotHeight
    }
    context.lineWidth = 1
    context.strokeStyle = root.dim
    context.fillStyle = root.dim
    context.font = "9px " + root.fontFamily
    var decades = [100, 200, 500, 1000, 2000, 5000, 10000]
    for (var d = 0; d < decades.length; d++) {
      var gx = xFor(decades[d])
      context.globalAlpha = 0.25
      context.beginPath(); context.moveTo(gx, padTop)
      context.lineTo(gx, padTop + plotHeight); context.stroke()
      context.globalAlpha = 1
      context.fillText(decades[d] >= 1000 ? (decades[d] / 1000) + "k" : String(decades[d]),
                       gx - 8, canvas.height - 6)
    }
    for (var level = minDb; level <= maxDb; level += step) {
      var gy = yFor(level)
      context.globalAlpha = level === 0 ? 0.5 : 0.2
      context.beginPath(); context.moveTo(padLeft, gy)
      context.lineTo(padLeft + plotWidth, gy); context.stroke()
      context.globalAlpha = 1
      context.fillText((level > 0 ? "+" : "") + level, 4, gy + 3)
    }
    function trace(record, colour, width) {
      if (!record) return
      var frequencies = record.frequency_hz || []
      var response = record.response_db || []
      var count = Math.min(frequencies.length, response.length)
      if (count < 2) return
      context.strokeStyle = colour
      context.lineWidth = width
      context.beginPath()
      var started = false
      for (var i = 0; i < count; i++) {
        var frequency = Number(frequencies[i])
        if (frequency < minFrequency || frequency > maxFrequency) continue
        var px = xFor(frequency), py = yFor(Number(response[i]))
        if (!started) { context.moveTo(px, py); started = true } else context.lineTo(px, py)
      }
      context.stroke()
    }
    trace(comparison.internal, root.dim, 1.5)
    trace(comparison.external, root.accent, 2)
  }
  // Switching the correction off also drops the level to the one the
  // correction plays at, so the two can be judged on tone alone.
  function bypassMatchText() {
    var match = Number(((service.status.compare || {}).level_match_db) || 0)
    if (match > -0.05) return ""
    return ", " + Math.abs(match).toFixed(1) + " dB quieter to match"
  }
  // The compensator needs to know the listening level, which only the output
  // device knows, so a small service follows the volume and passes it on.
  function loudnessCompensationDescription() {
    if (service.status.loudnessCompensation !== "on")
      return "Off. On, it adds bass as you turn the volume down."
    return service.status.loudnessTracker === "running" ? "On. Adds bass as you turn the volume down."
      : "On, but volume tracking is stopped. The amount stays fixed."
  }
  function heroMeta() {
    if (service.working) return service.message
    if (service.status.vendorTrial === true)
      return service.status.graph === "vendor-trial"
        ? "Playing the exported Omarchy tuning through Omarchy's own installer; the calibration "
          + "is stopped. Back to the calibration returns it."
        : "Your music plays through the exported tuning, beside the calibration: the plain "
          + "chain with its built-in deep bass, no compensation. Back to the calibration moves it back."
    if (!service.status.enabled) {
      // The commonest reason is the simplest: the sound went somewhere else.
      if (service.status.profile && service.status.service === "active")
        return "Playing to " + root.currentOutputName() + " — not through the calibration"
      return service.status.profile ? "Calibration stopped" : "Not calibrated yet"
    }
    if (service.status.bypass) return "Calibration off — hearing the plain speakers"
    var summary = service.playingSummary()
    var label = summary && summary.bass !== undefined
      ? service.simpleLabel(summary) : service.simpleLabel(service.status.profile)
    return "Calibrated" + (label ? " · " + label : "")
  }

  // ---- text blocks for the advanced view -------------------------------------
  function gainsText() {
    if (!service.proposal || !service.proposal.fit) return ""
    var fit = service.proposal.fit
    var filters = fit.filters || []
    var rows = []
    var labels = { peaking: "", lowshelf: "low shelf ", highshelf: "high shelf " }
    for (var index = 0; index < filters.length; index++) {
      var item = filters[index]
      var gain = Number(item.gain_db)
      rows.push((labels[item.type] || "") + Number(item.frequency_hz).toFixed(1) + " Hz   ·   Q "
        + Number(item.q).toFixed(2) + "   ·   "
        + (gain > 0 ? "+" : "") + gain.toFixed(2) + " dB")
    }
    return rows.join("   ·   ")
  }
  function fitSummaryText() {
    if (!service.proposal || !service.proposal.fit) return ""
    var fit = service.proposal.fit
    var validation = fit.cross_validation || {}
    return Number(fit.filter_count || 0) + " adaptive sections"
      + "   ·   weighted target error " + Number(fit.weighted_rmse_before_db || 0).toFixed(2)
      + " → " + Number(fit.weighted_rmse_after_db || 0).toFixed(2) + " dB"
      + "   ·   held-out repeat " + Number(validation.rmse_before_db || 0).toFixed(2)
      + " → " + Number(validation.rmse_after_db || 0).toFixed(2) + " dB"
      + "   ·   max boost " + Number(fit.actual_maximum_boost_db || 0).toFixed(2) + " dB"
      + "   ·   protected headroom " + Number(fit.headroom_db || 1).toFixed(2) + " dB"
      + (fit.deepest_correction_db !== undefined
          ? "   ·   deepest cut " + Number(fit.deepest_correction_db).toFixed(1) + " dB"
          : "")
      + (fit.bass_shelf
          ? "   ·   bass shelf +" + Number(fit.bass_shelf.gain_db).toFixed(1) + " dB below "
            + Number(fit.bass_shelf.frequency_hz).toFixed(0) + " Hz"
          : "")
      + (fit.loudness_loss_db !== undefined
          ? "   ·   loudness lost to cuts " + Number(fit.loudness_loss_db).toFixed(1) + " dB"
            + "   ·   make-up +" + Number(fit.makeup_db || 0).toFixed(1) + " dB (" + (fit.loudness_mode || "protected") + ")"
          : "")
  }
  function qualityMetricsText() {
    if (!service.proposal || !service.proposal.quality) return ""
    var metrics = service.proposal.quality.metrics || {}
    var result = "prominence " + Number(metrics.minimum_broadband_prominence_db || 0).toFixed(1) + " dB"
      + (metrics.snr_mid_db !== undefined ? "   ·   SNR mid " + Number(metrics.snr_mid_db).toFixed(1) + " dB" : "")
      + "   ·   repeatability " + Number(metrics.worst_repeatability_db || 0).toFixed(1) + " dB"
      + "   ·   stable " + Number(metrics.minimum_stable_band_percent || 0).toFixed(0) + "%"
      + "   ·   gain drift " + Number(metrics.worst_gain_stability_db || 0).toFixed(1) + " dB"
      + "   ·   clock " + Number(metrics.clock_drift_ppm || 0).toFixed(0) + " ppm"
      + "   ·   harmonic residual " + Number(metrics.worst_harmonic_residual_db || -120).toFixed(1) + " dB"
      + "   ·   mic peak " + Number(metrics.maximum_accepted_peak_dbfs || -120).toFixed(1) + " dBFS"
    var levelSearch = (service.proposal.measurement || {}).level_search
    if (levelSearch && levelSearch.selected_level_dbfs !== undefined)
      result += "   ·   sweep level " + Number(levelSearch.selected_level_dbfs).toFixed(1) + " dBFS"
        + " (" + (levelSearch.attempts || []).length + " probe"
        + ((levelSearch.attempts || []).length === 1 ? "" : "s") + ")"
    if (Number(metrics.microphone_channels_requested || 0) > 1)
      result += "   ·   microphones " + Number(metrics.microphone_channels_used || 0)
        + "/" + Number(metrics.microphone_channels_requested)
        + "   ·   mic spread " + Number(metrics.inter_microphone_spread_db || 0).toFixed(1) + " dB"
    return result
  }
  function qualityIssuesText() {
    if (!service.proposal || !service.proposal.quality) return ""
    var quality = service.proposal.quality
    return (quality.failures || []).concat(quality.warnings || []).join("\n")
  }
  function qualityGuidanceText() {
    if (!service.proposal || !service.proposal.quality) return ""
    return (service.proposal.quality.guidance || []).join("\n")
  }
  function microphoneArrayText() {
    if (!service.proposal || !service.proposal.measurement
        || !service.proposal.measurement.microphone_array) return ""
    var array = service.proposal.measurement.microphone_array
    var used = (array.used_channels || []).length
    var requested = (array.requested_channels || []).length
    return "Combined " + used + " of " + requested
      + " built-in microphones. Each microphone was analyzed separately; "
      + "agreement is trusted, while differences reduce correction confidence."
  }

  // ---- rows for the advanced view ---------------------------------------------
  function fmt(value, digits) {
    return (value === undefined || value === null || isNaN(Number(value))) ? "–" : Number(value).toFixed(digits)
  }
  function measurementRows() {
    if (!service.proposal || !service.proposal.quality) return []
    var m = service.proposal.quality.metrics || {}
    var rows = []
    var mic = service.proposal.microphone
    if (mic)
      rows.push({ key: "Microphone", value: (mic.internal ? "internal mic" : "external mic")
        + "  ·  " + String(mic.description || "") })
    var positions = (service.proposal.measurement || {}).positions
    var raw = service.proposal.measurement || {}
    var evidence = (service.proposal.fit || {}).measurement_evidence
    if (evidence) {
      // How much of the range the fit may correct finely, not how good the result is.
      if (evidence.trusted_percent !== undefined)
        rows.push({ key: "Fine correction", value: "Measured surely enough on " + root.fmt(evidence.trusted_percent, 0)
          + "% of the range; broad corrections elsewhere"
          + (!evidence.bass_complete ? "  ·  bass measured only in part" : "") })
      rows.push({ key: "Level response", value: evidence.linearity === "linear"
        ? "Linear across the level probes" : "Unconfirmed · " + String(evidence.linearity) })
      rows.push({ key: "Processing", value: (raw.microphone_processing_suspended || []).length
        ? "Temporarily disabled · " + raw.microphone_processing_suspended.join(", ")
        : "No input switches changed" })
    }
    var level = raw.level_search
    if (positions && Array.isArray(positions.sweep_levels_dbfs)) {
      rows.push({ key: "Sweep levels", value: "Center / left / right · "
        + positions.sweep_levels_dbfs.map(function (db) { return root.fmt(db, 1) }).join(" / ") + " dBFS" })
    } else if (level && level.selected_level_dbfs !== undefined) {
      var probes = (level.attempts || []).length
      rows.push({ key: "Sweep level", value: root.fmt(level.selected_level_dbfs, 1) + " dBFS after "
        + probes + (probes === 1 ? " probe" : " probes") + "  ·  " + String(level.status || "") })
    }
    rows.push({ key: "Mic peak", value: root.fmt(m.maximum_accepted_peak_dbfs, 1) + " dBFS  ·  " + String(m.measurement_level || "") })
    rows.push({ key: "Background", value: root.fmt(m.background_dbfs, 1) + " dBFS  ·  prominence " + root.fmt(m.minimum_broadband_prominence_db, 1) + " dB" })
    if (m.snr_mid_db !== undefined)
      rows.push({ key: "Signal to noise", value: "low " + root.fmt(m.snr_low_db, 0) + "  ·  mid " + root.fmt(m.snr_mid_db, 0)
        + (m.snr_high_db !== undefined ? "  ·  high " + root.fmt(m.snr_high_db, 0) : "") + " dB" })
    rows.push({ key: "Repeatability", value: root.fmt(m.worst_repeatability_db, 2) + " dB  ·  " + root.fmt(m.minimum_stable_band_percent, 0) + "% of the band stable" })
    rows.push({ key: "Gain drift", value: root.fmt(m.worst_gain_stability_db, 2) + " dB between sweeps" })
    rows.push({ key: "Clock drift", value: root.fmt(m.clock_drift_ppm, 0) + " ppm, corrected" })
    rows.push({ key: "Harmonic residual", value: root.fmt(m.worst_harmonic_residual_db, 1) + " dB" })
    if (level && level.microphone_gain_db)
      rows.push({ key: "Mic adjustment", value: root.fmt(level.microphone_gain_db, 1)
        + " dB hardware gain" + (level.microphone_gain_at_maximum ? ", its maximum" : "") + " · put back afterwards" })
    var protection = (service.proposal.fit || {}).bass_protection
    if (protection) {
      var bands = protection.harmonic_bands_db || {}
      rows.push({ key: "Bass harmonics", value: bands.bass === undefined || (evidence && !evidence.bass_complete)
        ? "120–250 Hz · insufficient signal for both speakers"
        : root.fmt(bands.bass, 1) + " dB relative to the fundamental at 120–250 Hz" })
      rows.push({ key: "Fuller bass limit", value: "+" + root.fmt(protection.shelf_cap_db, 2)
        + " dB · eases back near maximum speaker volume" })
    }
    if (Number(m.excluded_sweeps || 0) > 0)
      rows.push({ key: "Discarded sweeps", value: String(m.excluded_sweeps) })
    if (Number(m.microphone_channels_requested || 0) > 1)
      rows.push({ key: "Microphones", value: String(m.microphone_channels_used) + " of " + String(m.microphone_channels_requested)
        + " used  ·  spread " + root.fmt(m.inter_microphone_spread_db, 1) + " dB" })
    return rows
  }
  function issueLines() {
    if (!service.proposal || !service.proposal.quality) return []
    var quality = service.proposal.quality
    return (quality.failures || []).concat(quality.warnings || [])
  }
  function guidanceLines() {
    if (!service.proposal || !service.proposal.quality) return []
    return service.proposal.quality.guidance || []
  }
  function sectionRows() {
    if (!service.proposal || !service.proposal.fit) return []
    var fit = service.proposal.fit
    var names = { peaking: "peak", lowshelf: "low shelf", highshelf: "high shelf" }
    var rows = []
    var filters = fit.filters || []
    for (var index = 0; index < filters.length; index++) {
      var item = filters[index]
      var gain = Number(item.gain_db)
      rows.push([String(index + 1), names[item.type] || String(item.type),
                 root.fmt(item.frequency_hz, 0) + " Hz", root.fmt(item.q, 2),
                 (gain > 0 ? "+" : "") + gain.toFixed(2) + " dB"])
    }
    if (fit.bass_shelf)
      rows.push(["B", "bass shelf", root.fmt(fit.bass_shelf.frequency_hz, 0) + " Hz",
                 root.fmt(fit.bass_shelf.q, 2), "+" + root.fmt(fit.bass_shelf.gain_db, 2) + " dB"])
    var highpass = fit.highpass || {}
    var stages = root.highpassStages(fit)
    var trim = fit.channel_trim
    if (trim && trim.applied)
      rows.push(["BAL", "channel trim", "wideband",
                 "–", root.fmt(trim.left_db, 1) + " / " + root.fmt(trim.right_db, 1) + " dB"])
    rows.push(["HP", "high-pass" + (stages > 1 ? " ×" + stages : ""),
               root.fmt(highpass.frequency_hz || fit.highpass_hz || 55, 0) + " Hz",
               root.fmt(highpass.q || 0.707, 2), "–"])
    return rows
  }
  function verificationRows() {
    var check = service.status.verification
    if (!check) return []
    var model = check.model_error_db || {}
    var errors = check.target_error_db || {}
    var rows = [
      { key: "Checked", value: String(check.checked_at || "").slice(0, 16).replace("T", " ")
        + (check.profile_label ? "  ·  " + check.profile_label : "") },
      { key: "Follows the plan", value: "within " + root.fmt(model.rms, 2) + " dB"
        + "  ·  worst " + root.fmt(model.worst, 1) + " dB at " + root.fmt(model.worst_hz, 0) + " Hz" },
      { key: "Distance to target", value: root.fmt(errors.before, 2) + " dB raw  →  "
        + root.fmt(errors.planned, 2) + " dB planned  →  " + root.fmt(errors.measured, 2) + " dB measured" }
    ]
    var bands = model.bands || {}
    var parts = []
    for (var name in bands) parts.push(name + " " + Number(bands[name]).toFixed(1))
    if (parts.length > 0) rows.push({ key: "Off plan by band", value: parts.join("  ·  ") + " dB" })
    if (check.bass_enhancer_muted)
      rows.push({ key: "Deep bass", value: "muted for the check, since the harmonics it invents are not something the filters predict" })
    if (check.position === "center")
      rows.push({ key: "Position", value: "Center only · calibration covers three positions" })
    if (check.analysis_band_hz)
      rows.push({ key: "Judged over", value: root.fmt(check.analysis_band_hz[0], 0) + " Hz to "
        + root.fmt(check.analysis_band_hz[1] / 1000, 0) + " kHz  ·  " + String(check.analysed_points) + " points" })
    if (check.stale)
      rows.push({ key: "Note", value: "the calibration changed after this check, so it no longer describes what you hear" })
    return rows
  }
  function fitRows() {
    if (!service.proposal || !service.proposal.fit) return []
    var fit = service.proposal.fit
    var validation = fit.cross_validation || {}
    var rows = [
      { key: "Sections", value: String(fit.filter_count || 0) + " used of " + String(fit.maximum_filter_count || "?") + " allowed" },
      { key: "Target error", value: root.fmt(fit.weighted_rmse_before_db, 2) + " → " + root.fmt(fit.weighted_rmse_after_db, 2) + " dB weighted" },
      { key: "Held-out repeat", value: root.fmt(validation.rmse_before_db, 2) + " → " + root.fmt(validation.rmse_after_db, 2) + " dB  ·  " + String(validation.mode || "") },
      { key: "Deepest cut", value: root.fmt(fit.deepest_correction_db, 1) + " dB of " + root.fmt(fit.cut_limit_db, 0) + " dB allowed" },
      { key: "Largest boost", value: "+" + root.fmt(fit.actual_maximum_boost_db, 2) + " dB of +" + root.fmt(fit.maximum_allowed_boost_db, 1) + " dB allowed" },
      { key: "Headroom trim", value: "−" + root.fmt(fit.headroom_db, 2) + " dB" }
    ]
    if (fit.highpass)
      rows.push({ key: "High-pass", value: root.fmt(fit.highpass.frequency_hz, 0) + " Hz  ·  "
        + (root.highpassStages(fit) > 1 ? "4th" : "2nd") + " order  ·  "
        + (fit.highpass.knee_hz
            ? "measured knee " + root.fmt(fit.highpass.knee_hz, 0) + " Hz"
            : "no knee found, kept at the minimum") })
    if (fit.bass_shelf)
      rows.push({ key: "Bass shelf", value: "+" + root.fmt(fit.bass_shelf.gain_db, 1) + " dB below " + root.fmt(fit.bass_shelf.frequency_hz, 0) + " Hz" })
    if (fit.loudness_loss_db !== undefined) {
      rows.push({ key: "Loudness lost", value: root.fmt(fit.loudness_loss_db, 1) + " dB, pink noise A-weighted" })
      rows.push({ key: "Make-up", value: "+" + root.fmt(fit.makeup_db, 1) + " dB  ·  " + String(fit.loudness_mode || "protected") })
      rows.push({ key: "Net input gain", value: (Number(fit.net_input_gain_db) > 0 ? "+" : "") + root.fmt(fit.net_input_gain_db, 1) + " dB before the limiter" })
    }
    var refinement = ((service.proposal || {}).measurement || {}).refinement
    if (refinement)
      rows.push({ key: "Refined", value: "round " + refinement.iterations
        + "  ·  biggest change " + root.fmt(refinement.largest_step_db, 1) + " dB"
        + "  ·  from the check at " + String(refinement.from_check_at || "").slice(0, 16).replace("T", " ") })
    var trim = fit.channel_trim
    if (trim)
      rows.push({ key: "Channel balance", value: trim.applied
        ? "left " + root.fmt(trim.left_db, 1) + " dB  ·  right " + root.fmt(trim.right_db, 1)
          + " dB  ·  " + String(trim.reason)
        : String(trim.mode === "auto" ? "not applied" : "off")
          + "  ·  measured difference " + root.fmt(trim.difference_db, 1) + " dB"
          + "  ·  " + String(trim.reason) })
    if (fit.smoothing)
      rows.push({ key: "Smoothing", value: String(fit.smoothing.method)
        + "  ·  " + root.fmt((fit.smoothing.octaves || [])[0], 2) + " octaves at the bottom, "
        + root.fmt((fit.smoothing.octaves || [])[(fit.smoothing.octaves || []).length - 1], 2)
        + " at the top" })
    rows.push({ key: "Optimizer", value: (fit.optimizer_success ? "converged" : "did not converge") + "  ·  " + String(fit.algorithm || "") })
    return rows
  }

  // ---- row components for the advanced view -----------------------------------

  // A clickable row in the shell's control style: glyph, short title, and a
  // dim description.  Long option lists belong in the description, never in
  // the title, so nothing overflows or gets centred into unreadability.
  // A closed section at the bottom of the panel: a row that says what is
  // inside, and the content under it once opened.
  component Fold: Column {
    id: fold
    property string label: ""
    property string summary: ""
    property bool open: false
    signal toggled()
    default property alias content: foldBody.data
    spacing: Style.space(10)

    BorderSurface {
      id: foldHeader
      readonly property bool _hot: foldMouse.containsMouse
      width: parent.width
      radius: Style.cornerRadius
      implicitHeight: Math.max(Style.space(40), foldRow.implicitHeight + Style.space(14))
      color: Style.controlFill(false, _hot, root.foreground, root.accent)
      borderSpec: Border.controlSpec(_hot ? "hover-cursor" : "normal", root.foreground, root.accent)
      Behavior on color { ColorAnimation { duration: Style.duration(100) } }

      RowLayout {
        id: foldRow
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        anchors.leftMargin: foldHeader.borderLeft + Style.spacing.rowPaddingX
        anchors.rightMargin: foldHeader.borderRight + Style.spacing.rowPaddingX
        spacing: Style.space(10)
        Text {
          textFormat: Text.PlainText
          text: fold.open ? "󰅀" : "󰅂"
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.subtitle
          Layout.preferredWidth: Style.space(22)
          horizontalAlignment: Text.AlignHCenter
        }
        Text {
          textFormat: Text.PlainText
          text: fold.label
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.subtitle
          font.bold: true
        }
        Text {
          textFormat: Text.PlainText
          Layout.fillWidth: true
          text: fold.summary
          color: root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          horizontalAlignment: Text.AlignRight
          elide: Text.ElideRight
        }
      }
      MouseArea {
        id: foldMouse
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: Qt.PointingHandCursor
        onClicked: fold.toggled()
      }
    }
    Column {
      id: foldBody
      visible: fold.open
      width: parent.width
      spacing: Style.space(10)
    }
  }

  // One choice of a few: its name, the options as a row of buttons, and a
  // line on what the chosen one does.
  component Choice: Column {
    id: choice
    property string label: ""
    property string note: ""
    property var options: []
    property string value: ""
    signal picked(string value)
    spacing: Style.space(4)

    RowLayout {
      width: parent.width
      spacing: Style.space(10)
      Text {
        textFormat: Text.PlainText
        Layout.fillWidth: true
        text: choice.label
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        font.bold: true
      }
      ButtonGroup {
        options: choice.options
        value: choice.value
        enabled: choice.enabled
        foreground: root.foreground
        accent: root.accent
        fontFamily: root.fontFamily
        onChanged: function(value) { choice.picked(value) }
      }
    }
    Text {
      textFormat: Text.PlainText
      visible: choice.note !== ""
      width: parent.width
      text: choice.note
      color: root.dim
      font.family: root.fontFamily
      font.pixelSize: Style.font.caption
      wrapMode: Text.WordWrap
    }
  }

  component ActionRow: BorderSurface {
    id: actionRow
    property string icon: ""
    property string label: ""
    property string description: ""
    // Highlight the primary action with the selected button style.
    property bool highlighted: false
    signal clicked()
    readonly property bool _hot: actionMouse.containsMouse
    readonly property color _labelColor: highlighted ? Style.selectedStateColor(root.foreground, root.accent) : root.foreground
    radius: Style.cornerRadius
    implicitHeight: Math.max(Style.space(44), actionContent.implicitHeight + Style.space(16))
    color: highlighted && !(_hot && enabled) ? Style.selectedFillFor(root.foreground, root.accent)
      : Style.controlFill(false, _hot && enabled, root.foreground, root.accent)
    borderSpec: Border.controlSpec(_hot && enabled ? "hover-cursor" : highlighted ? "selected" : "normal",
                                   root.foreground, root.accent)
    // Disabled rows dim, except during a quick switch: a quarter of a second
    // of dimming reads as a flicker, and the click is simply ignored then.
    opacity: enabled || (service.busy && !service.working) ? 1.0 : 0.55
    Behavior on color { ColorAnimation { duration: Style.duration(100) } }

    Row {
      id: actionContent
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.verticalCenter: parent.verticalCenter
      anchors.leftMargin: actionRow.borderLeft + Style.spacing.rowPaddingX
      anchors.rightMargin: actionRow.borderRight + Style.spacing.rowPaddingX
      spacing: Style.space(10)

      Text {
        textFormat: Text.PlainText
        text: actionRow.icon
        color: actionRow._labelColor
        font.family: root.fontFamily
        font.pixelSize: Style.font.title
        width: Style.space(22)
        horizontalAlignment: Text.AlignHCenter
        anchors.verticalCenter: parent.verticalCenter
      }
      Column {
        width: parent.width - Style.space(22) - parent.spacing
        spacing: Style.spacing.xs
        anchors.verticalCenter: parent.verticalCenter
        Text {
          textFormat: Text.PlainText
          text: actionRow.label
          color: actionRow._labelColor
          font.family: root.fontFamily
          font.pixelSize: Style.font.subtitle
          font.bold: true
          elide: Text.ElideRight
          width: parent.width
        }
        Text {
          textFormat: Text.PlainText
          visible: actionRow.description !== ""
          text: actionRow.description
          color: root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          wrapMode: Text.WordWrap
          width: parent.width
        }
      }
    }

    MouseArea {
      id: actionMouse
      anchors.fill: parent
      hoverEnabled: true
      cursorShape: Qt.PointingHandCursor
      onClicked: actionRow.clicked()
    }
  }

  // One calibration in the list.  A click on the row plays it; the pin keeps
  // it past the last ten of one's own or twenty shared, and delete drops it.  The playing one is marked and
  // cannot be deleted.
  component LibraryRow: BorderSurface {
    id: libraryRow
    property var entry: ({})
    readonly property bool playing: entry.playing === true
    readonly property bool _hot: libraryMouse.containsMouse
    radius: Style.cornerRadius
    implicitHeight: Math.max(Style.space(44), libraryContent.implicitHeight + Style.space(16))
    color: Style.controlFill(playing, _hot && enabled && !playing, root.foreground, root.accent)
    borderSpec: Border.controlSpec(playing ? "selected" : (_hot && enabled ? "hover-cursor" : "normal"),
                                   root.foreground, root.accent)
    opacity: enabled || (service.busy && !service.working) ? 1.0 : 0.55
    Behavior on color { ColorAnimation { duration: Style.duration(100) } }

    MouseArea {
      id: libraryMouse
      anchors.fill: parent
      hoverEnabled: true
      cursorShape: libraryRow.playing ? Qt.ArrowCursor : Qt.PointingHandCursor
      onClicked: if (!libraryRow.playing && libraryRow.enabled) service.playEntry(libraryRow.entry.id)
    }

    Row {
      id: libraryContent
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.verticalCenter: parent.verticalCenter
      anchors.leftMargin: libraryRow.borderLeft + Style.spacing.rowPaddingX
      anchors.rightMargin: libraryRow.borderRight + Style.spacing.rowPaddingX
      spacing: Style.space(10)

      Text {
        textFormat: Text.PlainText
        text: libraryRow.playing ? "󰕾" : "󰐊"
        color: libraryRow.playing ? root.accent : root.foreground
        font.family: root.fontFamily
        font.pixelSize: Style.font.title
        width: Style.space(22)
        horizontalAlignment: Text.AlignHCenter
        anchors.verticalCenter: parent.verticalCenter
      }
      Column {
        width: parent.width - Style.space(22) - libraryButtons.width - 2 * parent.spacing
        spacing: Style.spacing.xs
        anchors.verticalCenter: parent.verticalCenter
        Text {
          textFormat: Text.PlainText
          text: root.libraryTitle(libraryRow.entry)
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.subtitle
          font.bold: true
          elide: Text.ElideRight
          width: parent.width
        }
        Text {
          textFormat: Text.PlainText
          text: root.libraryDescription(libraryRow.entry)
          color: root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          wrapMode: Text.WordWrap
          width: parent.width
        }
      }
      Row {
        id: libraryButtons
        spacing: Style.space(4)
        anchors.verticalCenter: parent.verticalCenter
        Button {
          iconText: "󰐃"
          tooltipText: libraryRow.entry.pinned === true ? "Unpin" : "Pin: keep it until you unpin it"
          selected: libraryRow.entry.pinned === true
          foreground: root.foreground
          fontFamily: root.fontFamily
          enabled: libraryRow.enabled
          onClicked: service.pinEntry(libraryRow.entry.id, libraryRow.entry.pinned !== true)
        }
        Button {
          visible: !libraryRow.playing
          iconText: "󰆴"
          tooltipText: "Delete from the list"
          foreground: root.foreground
          fontFamily: root.fontFamily
          enabled: libraryRow.enabled
          onClicked: service.deleteEntry(libraryRow.entry.id)
        }
      }
    }
  }

  component DetailRow: RowLayout {
    property string key: ""
    property string value: ""
    spacing: Style.space(10)
    Text {
      textFormat: Text.PlainText
      Layout.preferredWidth: Style.space(130)
      Layout.alignment: Qt.AlignTop
      text: key
      color: root.dim
      font.family: root.fontFamily
      font.pixelSize: Style.font.caption
      elide: Text.ElideRight
    }
    Text {
      textFormat: Text.PlainText
      Layout.fillWidth: true
      text: value
      color: root.foreground
      font.family: root.fontFamily
      font.pixelSize: Style.font.bodySmall
      wrapMode: Text.WordWrap
    }
  }
  component TableRow: RowLayout {
    id: tableRow
    property var cells: []
    property bool header: false
    spacing: Style.space(8)
    Repeater {
      model: tableRow.cells
      Text {
        textFormat: Text.PlainText
        Layout.preferredWidth: [Style.space(26), Style.space(92), Style.space(84), Style.space(46), Style.space(76)][index]
        horizontalAlignment: index >= 2 ? Text.AlignRight : Text.AlignLeft
        text: String(modelData)
        color: tableRow.header ? root.dim : root.foreground
        font.family: root.fontFamily
        font.pixelSize: tableRow.header ? Style.font.caption : Style.font.bodySmall
        font.bold: tableRow.header
        elide: Text.ElideRight
      }
    }
  }

  // ---- biquad magnitudes for the equalizer view ----------------------------------
  function biquadDb(b0, b1, b2, a0, a1, a2, w) {
    var c1 = Math.cos(w), s1 = Math.sin(w), c2 = Math.cos(2 * w), s2 = Math.sin(2 * w)
    var numRe = b0 + b1 * c1 + b2 * c2, numIm = -(b1 * s1 + b2 * s2)
    var denRe = a0 + a1 * c1 + a2 * c2, denIm = -(a1 * s1 + a2 * s2)
    var magnitude = Math.sqrt((numRe * numRe + numIm * numIm) / Math.max(denRe * denRe + denIm * denIm, 1e-24))
    return 20 * Math.log10(Math.max(magnitude, 1e-12))
  }
  function sectionDb(shape, frequency, corner, q, gain, rate) {
    var w0 = 2 * Math.PI * corner / rate
    var alpha = Math.sin(w0) / (2 * Math.max(q, 0.05))
    var c = Math.cos(w0)
    var w = 2 * Math.PI * frequency / rate
    var A = Math.pow(10, gain / 40)
    var root2 = 2 * Math.sqrt(A) * alpha
    if (shape === "highpass")
      return biquadDb((1 + c) / 2, -(1 + c), (1 + c) / 2, 1 + alpha, -2 * c, 1 - alpha, w)
    if (shape === "lowshelf")
      return biquadDb(A * ((A + 1) - (A - 1) * c + root2), 2 * A * ((A - 1) - (A + 1) * c),
                      A * ((A + 1) - (A - 1) * c - root2), (A + 1) + (A - 1) * c + root2,
                      -2 * ((A - 1) + (A + 1) * c), (A + 1) + (A - 1) * c - root2, w)
    if (shape === "highshelf")
      return biquadDb(A * ((A + 1) + (A - 1) * c + root2), -2 * A * ((A - 1) + (A + 1) * c),
                      A * ((A + 1) + (A - 1) * c - root2), (A + 1) - (A - 1) * c + root2,
                      2 * ((A - 1) - (A + 1) * c), (A + 1) - (A - 1) * c - root2, w)
    return biquadDb(1 + alpha * A, -2 * c, 1 - alpha * A, 1 + alpha / A, -2 * c, 1 - alpha / A, w)
  }
  // One or two, as the graph plays it: read as highpass_settings reads it in
  // speaker-calibrate.py (the highpass object's count when it has one, then
  // the older field, then two; cut to a whole number and held to one or two).
  // The count comes from a profile, which may be a shared one, and it bounds
  // a loop here.
  function highpassStages(fit) {
    var highpass = fit.highpass || {}
    var value = highpass.stages !== undefined ? highpass.stages
              : fit.highpass_stages !== undefined ? fit.highpass_stages : 2
    var stages = Math.trunc(Number(value))
    if (!isFinite(stages)) return 2
    return Math.max(1, Math.min(2, stages))
  }
  // Every section of a fit in graph order: high-pass, optimizer shelves and
  // peaks, and the full-bass shelf.
  function eqSections(fit) {
    var sections = []
    if (!fit) return sections
    var highpass = fit.highpass || {}
    var corner = Number(highpass.frequency_hz || fit.highpass_hz || 55)
    var stages = root.highpassStages(fit)
    for (var stage = 0; stage < stages; stage++)
      sections.push({ shape: "highpass", frequency: corner, q: Number(highpass.q || 0.707),
                      gain: 0, label: "HP", node: false })
    var filters = fit.filters || []
    for (var index = 0; index < filters.length; index++) {
      var item = filters[index]
      sections.push({ shape: item.type || "peaking", frequency: Number(item.frequency_hz),
                      q: Number(item.q), gain: Number(item.gain_db), label: String(index + 1), node: true })
    }
    if (fit.bass_shelf)
      sections.push({ shape: "lowshelf", frequency: Number(fit.bass_shelf.frequency_hz),
                      q: Number(fit.bass_shelf.q), gain: Number(fit.bass_shelf.gain_db), label: "B", node: true })
    return sections
  }
  function bandColor(index) {
    return Qt.hsla((0.55 + index * 0.13) % 1.0, 0.65, 0.58, 1.0)
  }
  function paintEqualizer(canvas, fit) {
    var context = canvas.getContext("2d")
    var width = canvas.width, height = canvas.height
    context.clearRect(0, 0, width, height)
    if (!fit) return
    var sections = root.eqSections(fit)
    var rate = 48000
    var padLeft = 30, padRight = 10, padTop = 10, padBottom = 18
    var plotWidth = width - padLeft - padRight, plotHeight = height - padTop - padBottom
    var minFrequency = 40, maxFrequency = 20000
    var minDb = -21, maxDb = 9
    function xFor(frequency) {
      return padLeft + (Math.log(frequency / minFrequency) / Math.log(maxFrequency / minFrequency)) * plotWidth
    }
    function yFor(value) {
      return padTop + ((maxDb - Math.max(minDb, Math.min(maxDb, value))) / (maxDb - minDb)) * plotHeight
    }
    var points = 160
    var frequencies = []
    for (var p = 0; p < points; p++)
      frequencies.push(minFrequency * Math.pow(maxFrequency / minFrequency, p / (points - 1)))

    // Grid.
    context.lineWidth = 1
    context.font = "9px " + root.fontFamily
    context.fillStyle = root.dim
    context.strokeStyle = root.dim
    context.textBaseline = "middle"
    context.textAlign = "right"
    for (var tick = minDb; tick <= maxDb; tick += 3) {
      var y = yFor(tick)
      context.globalAlpha = tick === 0 ? 0.6 : 0.16
      context.beginPath(); context.moveTo(padLeft, y); context.lineTo(width - padRight, y); context.stroke()
      if (tick % 6 === 0) { context.globalAlpha = 0.7; context.fillText((tick > 0 ? "+" : "") + tick, padLeft - 4, y) }
    }
    var frequencyTicks = [50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000]
    var frequencyLabels = ["50", "100", "200", "500", "1k", "2k", "5k", "10k", "20k"]
    context.textAlign = "center"
    context.textBaseline = "top"
    for (var t = 0; t < frequencyTicks.length; t++) {
      var x = xFor(frequencyTicks[t])
      context.globalAlpha = 0.16
      context.beginPath(); context.moveTo(x, padTop); context.lineTo(x, height - padBottom); context.stroke()
      context.globalAlpha = 0.7
      context.fillText(frequencyLabels[t], x, height - padBottom + 3)
    }

    // Each section: a translucent fill to the 0 dB line and its own curve.
    var combined = []
    for (p = 0; p < points; p++) combined.push(0)
    var bands = sections.filter(function(section) { return section.node })
    for (var s = 0; s < sections.length; s++) {
      var section = sections[s]
      var curve = []
      for (p = 0; p < points; p++) {
        var value = root.sectionDb(section.shape, frequencies[p], section.frequency, section.q, section.gain, rate)
        curve.push(value)
        combined[p] += value
      }
      var color = section.node ? root.bandColor(bands.indexOf(section)) : root.dim
      context.fillStyle = color
      context.strokeStyle = color
      context.globalAlpha = section.node ? 0.16 : 0.08
      context.beginPath()
      context.moveTo(xFor(frequencies[0]), yFor(0))
      for (p = 0; p < points; p++) context.lineTo(xFor(frequencies[p]), yFor(curve[p]))
      context.lineTo(xFor(frequencies[points - 1]), yFor(0))
      context.closePath()
      context.fill()
      context.globalAlpha = section.node ? 0.7 : 0.35
      context.lineWidth = 1.1
      context.beginPath()
      for (p = 0; p < points; p++) {
        if (p === 0) context.moveTo(xFor(frequencies[p]), yFor(curve[p]))
        else context.lineTo(xFor(frequencies[p]), yFor(curve[p]))
      }
      context.stroke()
    }

    // The sum of every section: what the speakers actually get.
    context.globalAlpha = 0.95
    context.strokeStyle = root.foreground
    context.lineWidth = 2.2
    context.beginPath()
    for (p = 0; p < points; p++) {
      if (p === 0) context.moveTo(xFor(frequencies[p]), yFor(combined[p]))
      else context.lineTo(xFor(frequencies[p]), yFor(combined[p]))
    }
    context.stroke()

    // Input gain after the sections: trim in protected mode, make-up when louder.
    var net = Number(fit.net_input_gain_db !== undefined ? fit.net_input_gain_db : -(fit.headroom_db || 1))
    context.globalAlpha = 0.55
    context.strokeStyle = root.accent
    context.lineWidth = 1
    context.setLineDash([3, 3])
    context.beginPath(); context.moveTo(padLeft, yFor(net)); context.lineTo(width - padRight, yFor(net)); context.stroke()
    context.setLineDash([])
    context.fillStyle = root.accent
    context.textAlign = "left"
    context.textBaseline = "bottom"
    context.globalAlpha = 0.8
    context.fillText("gain " + (net > 0 ? "+" : "") + net.toFixed(1) + " dB", padLeft + 3, yFor(net) - 1)

    // Nodes last, so they sit on top.
    for (s = 0; s < bands.length; s++) {
      var band = bands[s]
      var nx = xFor(band.frequency), ny = yFor(band.gain)
      context.globalAlpha = 1.0
      context.fillStyle = root.bandColor(s)
      context.beginPath(); context.arc(nx, ny, 6, 0, 2 * Math.PI); context.fill()
      context.strokeStyle = root.foreground
      context.lineWidth = 1.2
      context.beginPath(); context.arc(nx, ny, 6, 0, 2 * Math.PI); context.stroke()
      context.fillStyle = root.foreground
      context.font = "bold 8px " + root.fontFamily
      context.textAlign = "center"
      context.textBaseline = "middle"
      context.fillText(band.label, nx, ny)
    }
    context.globalAlpha = 1.0
  }

  Service { id: service; helperPath: root.helperPath }

  // The panel is drawn from the last known state before the helper has
  // answered.  Reading that file is the helper's job, not this process's.
  Component.onCompleted: service.loadCache()

  Connections {
    target: service
    function onPhaseChanged() {
      if (service.phase === "measure" || service.phase === "verify" || service.phase === "refine") {
        scroller.cancelFlick()
        scroller.contentY = 0
      }
    }
    function onStatusChanged() {
      var playing = service.status.profile
      var playingKey = playing ? String(playing.library_id || playing.created_at || "") : ""
      if (playing && playingKey !== root._optionsAdoptedFor) {
        root.adoptOptions(playing)
        root._optionsAdoptedFor = playingKey
      }
      // The calibration's own devices are a default only once it is known.
      root.selectDevices()
      eqCanvas.requestPaint()
      microphoneCanvas.requestPaint()
    }
    // New curves land in a canvas that is already showing, and a canvas in a
    // window that was closed and opened again comes back empty: paint on both.
    function onMicComparisonChanged() { microphoneCanvas.requestPaint() }
    function onSinksChanged() { root.selectDevices() }
    function onMicrophonesChanged() { root.selectDevices() }
    function onProposalChanged() { responseCanvas.requestPaint() }
  }

  KeyboardPanel {
    id: panel
    anchorItem: root.anchorItem
    owner: root.barIdentity
    bar: root.bar
    open: root.opened
    centerOnBar: false
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(520))
    contentHeight: panel.fittedContentHeight(content.implicitHeight, Style.space(760))

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }

      Flickable {
        id: scroller
        anchors.fill: parent
        contentWidth: width
        contentHeight: content.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds

        // Scrolling, by hand.  Flickable's own wheel scrolling turns every
        // event into a short, slowing flick, which crawls through a page this
        // long.  A mouse wheel moves a fixed stretch per notch.  A touchpad
        // moves as far as the fingers go, undoing the 0.4 scroll factor
        // Omarchy gives touchpads in Hyprland, and glides on when they lift,
        // which Qt on Wayland leaves to the application.
        WheelHandler {
          id: wheel
          readonly property real touchpadGain: 2.5
          property var recent: []
          target: null
          acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
          onWheel: function (event) {
            var now = Date.now()
            var touchpad = event.pixelDelta.y !== 0
            var ended = event.phase === Qt.ScrollEnd
              || (event.pixelDelta.y === 0 && event.angleDelta.y === 0)
            if (ended) {
              // How fast the fingers moved over their last tenth of a second.
              var moved = 0
              for (var i = 0; i < wheel.recent.length; i++)
                if (now - wheel.recent[i].at <= 100) moved += wheel.recent[i].by
              wheel.recent = []
              if (Math.abs(moved) > 2) scroller.flick(0, moved * 10)
              event.accepted = true
              return
            }
            scroller.cancelFlick()
            var delta = touchpad ? event.pixelDelta.y * wheel.touchpadGain
              : event.angleDelta.y / 120 * Style.space(120)
            if (touchpad)
              wheel.recent = wheel.recent.filter(function (step) { return now - step.at <= 100 })
                .concat([{ at: now, by: delta }])
            var bottom = Math.max(0, scroller.contentHeight - scroller.height)
            scroller.contentY = Math.max(0, Math.min(bottom, scroller.contentY - delta))
            event.accepted = true
          }
        }

        Column {
          id: content
          // Held a hair inside the scrolling viewport.  A row whose border
          // lands exactly on the clip boundary loses that edge, which reads
          // as an unfinished box on one side.
          x: Style.space(2)
          width: parent.width - Style.space(4)
          spacing: Style.space(12)

          PanelHero {
            width: parent.width
            title: "Speaker Calibrator"
            meta: root.heroMeta()
            foreground: root.foreground
            fontFamily: root.fontFamily
            iconComponent: Component {
              Text {
                textFormat: Text.PlainText
                text: "󰓃"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.display
              }
            }
          }
          Text {
            textFormat: Text.PlainText
            visible: service.error !== ""
            width: parent.width
            text: service.error
            color: root.urgent
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            wrapMode: Text.WordWrap
          }
          // When the microphone that was picked hears nothing and the laptop
          // has its own, the failure offers that one.  One press, for this
          // measurement only: the pick stays what it was.
          Button {
            readonly property int offeredIndex: service.offer
              ? root.deviceIndex(service.microphones, service.offer.microphone) : -1
            visible: service.error !== "" && offeredIndex >= 0 && root.sinkIndex >= 0
            width: parent.width
            bordered: true
            iconText: "󰍬"
            // The label comes from the panel's own device list, never from the reply.
            text: offeredIndex >= 0
              ? "Measure with " + service.microphones[offeredIndex].description + " instead" : ""
            foreground: root.foreground
            fontFamily: root.fontFamily
            enabled: !service.busy
            onClicked: {
              var mic = service.microphones[offeredIndex]
              var channel = (mic.internal === true && Number(mic.channels || 1) > 1) ? "all" : 0
              service.measure(service.sinks[root.sinkIndex].name, mic.name, channel, root.options(), true)
            }
          }

          Text {
            textFormat: Text.PlainText
            // Always present and at least one line tall, so a message coming
            // and going never moves the rest of the panel: while something
            // runs it says what, afterwards it says how it went.
            width: parent.width
            height: Math.max(implicitHeight, Style.font.bodySmall * 1.45)
            text: service.message
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
            wrapMode: Text.WordWrap
          }

          Column {
            width: parent.width
            visible: !!service.positionSession && !service.busy
            spacing: Style.space(8)
            readonly property string side: (service.positionSession || {}).next_position || ""
            Text {
              textFormat: Text.PlainText
              width: parent.width
              text: (parent.side === "left" ? "2 of 3" : "3 of 3")
                + " · Move the microphone 15–20 cm " + parent.side
                + " of center at ear height. Keep the speaker volume unchanged."
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.body
              wrapMode: Text.WordWrap
            }
            Button {
              width: parent.width
              text: "Measure " + parent.side + " position"
              selected: true
              bordered: true
              focusable: true
              onClicked: service.continuePositions()
            }
            Button {
              width: parent.width
              text: "Cancel three-position measurement"
              focusable: true
              onClicked: service.cancelPositions()
            }
          }

          ActionRow {
            readonly property var support: service.status.measurementSupport || ({})
            readonly property var missing: support.missing || []
            readonly property var recommended: support.recommended || []
            visible: missing.length + recommended.length > 0
            width: parent.width
            highlighted: missing.length > 0
            icon: "󰄠"
            label: missing.length ? "Install missing packages" : "Install RTKit for realtime audio"
            description: (missing.length ? "Required packages · " + missing.join(", ") + ". " : "")
              + (missing.indexOf("lsp-plugins-lv2") >= 0
                  ? "Playback needs the LSP limiter, including for saved calibrations. "
                  : missing.length ? "New measurements need NumPy and SciPy. You can still play saved calibrations. " : "")
              + (recommended.length ? "RTKit is recommended for smooth playback. Sign out and back in after installing it. " : "")
              + "Opens a terminal for package setup."
            enabled: !service.busy
            onClicked: service.installMeasurementSupport()
          }

          ActionRow {
            visible: service.status.vendorTrial === true
            width: parent.width
            icon: "󰓦"
            label: service.busy && service.phase === "vendorrestore" ? "Coming back…" : "Back to the calibration"
            description: "Moves the music back to the calibration, with its compensation; nothing restarts"
            enabled: !service.busy
            onClicked: service.vendorRestore()
          }

          Text {
            textFormat: Text.PlainText
            visible: !service.working && service.proposal !== null && service.proposal !== undefined
              && service.proposal.quality !== undefined && service.proposal.quality.accepted === false
            width: parent.width
            text: root.qualityIssuesText() + (root.qualityGuidanceText() !== "" ? "\n" + root.qualityGuidanceText() : "")
            color: root.urgent
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
          }

          Text {
            textFormat: Text.PlainText
            visible: !service.working && typeof root.checkScore === "number"
            width: parent.width
            text: "Calibration score  " + Number(root.checkScore) + "/100  ·  " + root.scoreBand(root.checkScore)
            color: root.currentCheck && root.currentCheck.verdict === "fail" ? root.urgent : root.accent
            font.family: root.fontFamily
            font.pixelSize: Style.font.title
            font.bold: true
            wrapMode: Text.WordWrap
          }

          Text {
            textFormat: Text.PlainText
            visible: !service.working && service.status.verification !== undefined
              && service.status.verification !== null
            width: parent.width
            text: service.status.verification && service.status.verification.stale
              ? "The calibration has changed since it was last checked."
              : service.verificationSummary(service.status.verification)
            color: service.status.verification && !service.status.verification.stale
              && service.status.verification.verdict === "fail"
              ? root.urgent : root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
          }

          Column {
            id: resultColumn
            // Keep the result and its actions together, above the sound switches.
            visible: service.status.profile !== null && service.status.profile !== undefined
            width: parent.width
            spacing: Style.space(12)

            ActionRow {
              visible: root.localCalibration && !service.status.bypass && !root.checked
              highlighted: true
              width: parent.width
              icon: "󰄾"
              label: service.busy && service.phase === "verify" ? "Checking…" : "Check this calibration"
              description: root.calibrationMicrophoneConnected() && !root.spatialProfile
                ? (root.calibrationMicrophone().internal
                    ? "See how much it improved. About 30 seconds."
                    : "See how much it improved, with the same microphone. About 30 seconds.")
                : root.checkDescription()
              enabled: !service.busy && root.canMeasure && root.calibrationMicrophoneConnected()
              onClicked: service.verify()
            }
            ActionRow {
              id: shareStep
              readonly property bool asking: service.shareStatus !== null && service.shareStatus.state === "confirm"
              visible: root.localCalibration && !String((service.registry || {}).shared_url || "")
              highlighted: root.checked || asking
              width: parent.width
              icon: "󰖟"
              label: service.busy && service.phase === "share" ? (service.shareUploading ? "Sharing…" : "Checking the account…")
                : asking && root.shareFromStep
                  ? root.shareAgreeLabel()
                  : "Share with everyone"
              description: asking && root.shareFromStep ? root.shareConfirmText() : root.shareStepDescription()
              enabled: !service.busy && !root.checkFailed
              onClicked: {
                var confirmed = asking && root.shareFromStep
                root.shareFromStep = true
                service.share(confirmed)
              }
            }
            ActionRow {
              visible: root.shareFromStep && shareStep.visible && shareStep.asking
              width: parent.width
              icon: "󰅖"
              label: "Do not share"
              enabled: !service.busy
              onClicked: service.declineShare()
            }
            Text {
              textFormat: Text.PlainText
              visible: root.shareFromStep && service.shareNote !== ""
              width: parent.width
              text: service.shareNote
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }
            // The page the note speaks of, here rather than in a closed fold.
            ActionRow {
              readonly property string sharedUrl: String((service.registry || {}).shared_url || "")
              visible: root.localCalibration && sharedUrl !== ""
              width: parent.width
              icon: "󰖟"
              label: "Shared with everyone  ·  open its page"
              description: "Others with " + String((service.status.hardware || {}).label || "this machine")
                + " find it in their panel"
              onClicked: service.openRegistryPage(sharedUrl)
            }

            // Headphones or a speaker taking the default output is the
            // usual reason the calibration is not in the path.  Nothing has
            // failed, so say so plainly and offer the way back rather than
            // letting the switch disappear without explanation.
            Column {
              width: parent.width
              spacing: Style.space(6)
              visible: !service.status.enabled
                && !!service.status.profile
                && service.status.service === "active"

              Text {
                textFormat: Text.PlainText
                width: parent.width
                text: "Sound is going to " + root.currentOutputName()
                  + ", so the calibration is not in the path. It is still installed and "
                  + "nothing has been lost; it only applies to the speakers it measured."
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }

              Button {
                // Not while headphones play in the speakers' place: there
                // is nothing to go back to until they are unplugged.
                visible: service.status.speakersAway !== true
                width: parent.width
                bordered: true
                iconText: "󰓃"
                text: "Play through the calibrated speakers"
                foreground: root.foreground
                fontFamily: root.fontFamily
                enabled: !service.busy
                onClicked: service.useCalibratedOutput()
              }
            }

            Toggle {
              visible: service.status.enabled
              width: parent.width
              label: "Calibration"
              description: service.status.bypass
                ? "Off. The plain speakers" + root.bypassMatchText() + "."
                : "On. Switch off to compare with the plain speakers."
              checked: !service.status.bypass
              enabled: !service.working
              foreground: root.foreground
              fontFamily: root.fontFamily
              onClicked: if (!service.busy) service.bypass()
            }

            Toggle {
              width: parent.width
              label: "Fuller bass"
              description: !root.bassProtection ? (root.canUpgradeBass
                ? "Fixed lift. Refit under Tune the fit to enable volume protection."
                : "Fixed lift. Measure again to enable volume protection.")
                : Number(root.bassProtection.shelf_cap_db) === 0 ? "No extra boost. The measurement showed too much distortion or an unreliable mic."
                : root.bassMode === "full" && service.status.loudnessTracker === "stopped"
                  ? "Volume tracking is stopped. The bass lift stays fixed."
                : "Up to +" + Number(root.bassProtection.shelf_cap_db).toFixed(1)
                  + " dB. Eases back near maximum speaker volume."
              checked: root.bassMode === "full"
              enabled: !service.working
              foreground: root.foreground
              fontFamily: root.fontFamily
              onClicked: {
                if (service.busy) return
                root.bassMode = root.bassMode === "full" ? "normal" : "full"
                root.applyOptions()
              }
            }

            Toggle {
              width: parent.width
              label: "Deep bass"
              description: root.deepBassDescription()
              checked: service.status.deepBass === "on"
              enabled: !service.working
              foreground: root.foreground
              fontFamily: root.fontFamily
              onClicked: if (!service.busy) service.deepBass()
            }

            Toggle {
              width: parent.width
              label: "Loudness"
              description: root.loudnessCompensationDescription()
              checked: service.status.loudnessCompensation === "on"
              enabled: !service.working && service.status.enabled
              foreground: root.foreground
              fontFamily: root.fontFamily
              onClicked: if (!service.busy) service.loudnessCompensation()
            }

            Toggle {
              width: parent.width
              label: "Make it louder"
              description: "Gives back the volume the correction takes away."
              checked: root.loudnessMode !== "protected"
              enabled: !service.working
              foreground: root.foreground
              fontFamily: root.fontFamily
              onClicked: {
                if (service.busy) return
                root.loudnessMode = root.loudnessMode === "protected" ? "matched" : "protected"
                root.applyOptions()
              }
            }

            Column {
              id: equalizerColumn
              visible: service.status.profile !== null && service.status.profile !== undefined
                && service.status.profile.fit !== null && service.status.profile.fit !== undefined
              width: parent.width
              spacing: Style.space(7)

              PanelSectionHeader {
                text: "EQUALIZER — WHAT THE CALIBRATION DOES"
                  + (service.status.bypass ? " (SWITCHED OFF)" : "")
                foreground: root.foreground
                fontFamily: root.fontFamily
              }
              Canvas {
                id: eqCanvas
                width: parent.width
                // Ends just inside the panel as it opens, whatever stands above it.
                readonly property real startsAt: resultColumn.y + equalizerColumn.y + y
                readonly property real room: panel.fittedContentHeight(Style.space(4000), Style.space(760))
                  - panel.verticalContentInset - startsAt
                height: Math.round(Math.max(Style.space(110), Math.min(Style.space(200), room)))
                onHeightChanged: requestPaint()
                antialiasing: true
                opacity: service.status.bypass ? 0.35 : 1.0
                onPaint: root.paintEqualizer(eqCanvas, service.status.profile ? service.status.profile.fit : null)
                onVisibleChanged: if (visible) requestPaint()
                onWidthChanged: requestPaint()
              }
              Text {
                textFormat: Text.PlainText
                width: parent.width
                text: "Each coloured band is one filter, its node at the frequency and gain; the bright line is everything added together. The dashed line is the gain applied before the limiter."
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }
            }
          }

          PanelSeparator { foreground: root.foreground }

          // Every calibration that played, one click away: the last ten of
          // one's own, the last twenty shared for this model that were
          // loaded, and up to twenty pinned ones.
          // A click switches live: only the filter's settings change.
          Column {
            id: libraryColumn
            readonly property var rows: service.status.library || []
            // Set when the list cannot be read: said here, or the empty list
            // would look like every calibration and pin gone.
            readonly property string error: String(service.status.libraryError || "")
            property bool expanded: false
            readonly property int shown: expanded ? rows.length : Math.min(rows.length, 5)
            width: parent.width
            spacing: Style.space(6)
            visible: rows.length > 0 || error.length > 0 || root.downloadRows().length > 0

            PanelSectionHeader {
              visible: libraryColumn.rows.length > 0 || libraryColumn.error.length > 0
                       || root.downloadRows().length > 0
              text: "CALIBRATIONS"
              foreground: root.foreground
              fontFamily: root.fontFamily
            }
            Text {
              textFormat: Text.PlainText
              visible: libraryColumn.error.length > 0
              width: parent.width
              text: libraryColumn.error
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }
            Text {
              textFormat: Text.PlainText
              visible: libraryColumn.rows.length > 1
              width: parent.width
              text: "Click one to play it; the sound switches live, without stopping. The last ten of your own "
                + "you played are kept, the last twenty shared ones you loaded, and pinned ones, up to twenty, "
                + "until you unpin them."
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }
            Repeater {
              model: libraryColumn.rows.slice(0, libraryColumn.shown)
              LibraryRow {
                width: parent.width
                entry: modelData
                enabled: !service.busy
              }
            }
            ActionRow {
              visible: libraryColumn.rows.length > 5
              width: parent.width
              icon: libraryColumn.expanded ? "󰅃" : "󰅀"
              label: libraryColumn.expanded ? "Show fewer" : "Show " + (libraryColumn.rows.length - 5) + " more"
              onClicked: libraryColumn.expanded = !libraryColumn.expanded
            }
            Text {
              textFormat: Text.PlainText
              visible: root.importedNote() !== ""
              width: parent.width
              text: root.importedNote()
              color: root.importedMismatch() ? root.urgent : root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }

            // Shared files dropped into Downloads, until one is loaded: from
            // then on it is in the list above, like every other one.
            Repeater {
              model: root.downloadRows()
              ActionRow {
                width: parent.width
                icon: "󰈔"
                label: modelData.valid === true
                  ? (service.busy && service.phase === "import" ? "Loading…"
                     : "From Downloads  ·  " + String(modelData.hardware || modelData.name || modelData.file))
                  : String(modelData.file)
                description: root.sharedDescription(modelData)
                enabled: !service.busy && modelData.valid === true
                onClicked: service.importProfile(modelData.file)
              }
            }

            PanelSeparator { foreground: root.foreground }
          }

          // Calibrations other people made and shared for this model, from the
          // registry.  Always here, so a machine that is known never needs a
          // measurement of its own.
          Column {
            width: parent.width
            spacing: Style.space(6)

            PanelSectionHeader {
              text: "READY-MADE FOR THIS MACHINE"
              foreground: root.foreground
              fontFamily: root.fontFamily
            }
            // Calibrations other people shared for this model.  Asked about once;
            // after a yes the list is simply there, and after a no one row
            // still offers to look.
            Text {
              textFormat: Text.PlainText
              visible: service.registry.consent === null
              width: parent.width
              text: "Other people may have shared a calibration measured on this model. Looking asks a public "
                + "registry on GitHub for the list for " + String((service.status.hardware || {}).label || "this model")
                + ", about once a day. It sends nothing about you or your machine beyond that request."
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }
            Row {
              visible: service.registry.consent === null
              width: parent.width
              spacing: Style.space(8)
              Button {
                width: (parent.width - parent.spacing) / 2
                text: "Look online"
                iconText: "󰖟"
                bordered: true
                selected: true
                foreground: root.foreground
                fontFamily: root.fontFamily
                enabled: !service.busy
                onClicked: service.registryAnswer("allowed")
              }
              Button {
                width: (parent.width - parent.spacing) / 2
                text: "No, never"
                bordered: true
                foreground: root.foreground
                fontFamily: root.fontFamily
                enabled: !service.busy
                onClicked: service.registryAnswer("declined")
              }
            }
            Repeater {
              model: root.registryRows()
              ActionRow {
                width: parent.width
                icon: "󰓦"
                label: service.busy && service.phase === "registryload" ? "Loading…" : root.registryLabel(modelData)
                description: root.registryDescription(modelData)
                enabled: !service.busy
                onClicked: service.registryLoad(modelData.id)
              }
            }
            ActionRow {
              visible: service.registry.consent === "declined"
              width: parent.width
              icon: "󰖟"
              label: "Look online for calibrations others shared"
              description: "For " + String((service.status.hardware || {}).label || "this model")
                + ": asks a public registry on GitHub, then about once a day"
              enabled: !service.busy
              onClicked: service.registryAnswer("allowed")
            }
            Text {
              textFormat: Text.PlainText
              visible: service.registry.consent === "allowed" && root.registryRows().length === 0
              width: parent.width
              text: root.registryEmptyText()
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }
            PanelSeparator { foreground: root.foreground }
          }

          Text {
            readonly property string filterName: String((service.sinks[root.sinkIndex] || {}).smartFilter || "")
            textFormat: Text.PlainText
            visible: filterName !== ""
            width: parent.width
            text: filterName + " is linked to this output. Its processing may affect the measurement "
              + "and combine with the calibration. Turn off optional EQ if you want to measure without it. "
              + "Keep speaker protection on."
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
            wrapMode: Text.WordWrap
          }

          Toggle {
            width: parent.width
            visible: !root.selectedMicIsInternal() && !service.positionSession
            label: "Measure three positions"
            description: "Optional · Start at ear height in the center. You choose when to measure left and right."
            checked: root.threePositions
            enabled: !service.busy
            foreground: root.foreground
            fontFamily: root.fontFamily
            onClicked: root.threePositions = !root.threePositions
          }

          Button {
            width: parent.width
            text: service.busy && service.phase === "measure" ? "Measuring… keep quiet"
              : service.positionSession ? "Continue at the top of the panel"
              : root.threePositions && !root.selectedMicIsInternal() ? "Measure center · 1 of 3"
              : (service.status.profile ? "Calibrate again" : "Calibrate speakers")
            // A gauge, not headphones: this measures the speakers, and headphones
                // are the one thing that must not be in the path while it does.
                iconText: service.busy && service.phase === "measure" ? "󰑓" : "󰊚"
            iconSpinning: service.busy && service.phase === "measure"
            bordered: true
            selected: true
            focusable: true
            enabled: !service.busy && !service.positionSession && root.canMeasure && root.sinkIndex >= 0 && root.micIndex >= 0
            onClicked: {
              var sink = service.sinks[root.sinkIndex]
              var mic = service.microphones[root.micIndex]
              service.measure(sink.name, mic.name, root.selectedChannelValue(), root.options(), true,
                              root.threePositions && mic.internal === false)
              root.threePositions = false
            }
          }

          Text {
            textFormat: Text.PlainText
            width: parent.width
            text: service.error !== "" ? service.error
              : !root.canMeasure ? "Install the required packages at the top of the panel first."
              : (root.threePositions && !root.selectedMicIsInternal()) || service.positionSession
                ? "Each position takes about 30 seconds. Only the combined result will play."
              : "First the microphone level is checked, then six sweeps play. Keep the room quiet for about 30 seconds."
            // A failure is said here as well as under the header: whoever
            // pressed the button above is looking at this line, and the header
            // is a screen further up.
            color: service.error !== "" ? root.urgent : root.dim
            font.family: root.fontFamily
            font.pixelSize: service.error !== "" ? Style.font.body : Style.font.bodySmall
            wrapMode: Text.WordWrap
          }

          // What the next calibration uses, in one line.  The pickers open on
          // request, and by themselves while there is nothing to choose from yet.
          RowLayout {
            visible: !root.setupForced()
            width: parent.width
            spacing: Style.space(8)
            Text {
              textFormat: Text.PlainText
              Layout.fillWidth: true
              text: root.setupLabel()
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              elide: Text.ElideRight
            }
            Text {
              textFormat: Text.PlainText
              text: root.setupOpen ? "hide" : "change"
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              font.underline: true
              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.setupOpen = !root.setupOpen
              }
            }
          }
          Text {
            textFormat: Text.PlainText
            visible: !root.setupForced() && !root.setupOpen && root.missingDevices.length > 0
            width: parent.width
            text: root.missingNote()
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
          }

          Column {
            visible: root.setupShown()
            width: parent.width
            spacing: Style.space(12)

            Text {
              textFormat: Text.PlainText
              visible: root.missingDevices.length > 0
              width: parent.width
              text: root.missingText()
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }

            Column {
              width: parent.width
              spacing: Style.space(6)

              PanelSectionHeader { text: "SPEAKERS"; foreground: root.foreground; fontFamily: root.fontFamily }
              Repeater {
                model: service.sinks
                Button {
                  width: parent.width
                  leftAlign: true
                  bordered: true
                  selected: index === root.sinkIndex
                  iconText: "󰓃"
                  text: modelData.description + (modelData.internal ? "  ·  built-in" : "  ·  external")
                  foreground: root.foreground
                  fontFamily: root.fontFamily
                  enabled: !service.busy
                  onClicked: {
                    root.sinkIndex = index
                    root.chosenSink = modelData.name
                    service.rememberSelection(root.chosenSink, root.chosenMic, root.chosenChannel)
                  }
                }
              }
              Text {
                textFormat: Text.PlainText
                visible: service.sinks.length === 0
                width: parent.width
                text: "No speakers found. Middle-click the bar icon to refresh."
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }
            }

            Column {
              width: parent.width
              spacing: Style.space(6)

              PanelSectionHeader { text: "MICROPHONE"; foreground: root.foreground; fontFamily: root.fontFamily }

              // Said before the choice rather than after it.
              Text {
                textFormat: Text.PlainText
                width: parent.width
                text: "The built-in mics already give a big improvement. An external measuring "
                  + "mic, placed where you sit, improves the sound a lot more."
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }

              Repeater {
                model: service.microphones
                // A button carries one line of text.  What this microphone has
                // measured belongs under it, the way every other labelled
                // control in this panel is built, not crammed into the label.
                Column {
                  id: microphoneRow
                  width: parent.width
                  spacing: Style.space(2)
                  // The reasons for a verdict are shown on request only.
                  property bool reasonsShown: false

                  Button {
                    width: parent.width
                    leftAlign: true
                    bordered: true
                    selected: index === root.micIndex
                    iconText: "󰍬"
                    text: modelData.description
                      + (modelData.internal
                          ? "  ·  built-in" + (Number(modelData.channels || 1) > 1 ? ", " + modelData.channels + " mics" : "")
                          : "  ·  external")
                      + (modelData.available === false ? "  ·  nothing plugged in" : "")
                      + (modelData.silenced ? "  ·  " + (modelData.silenced === "is muted" ? "muted" : "volume at zero") : "")
                    foreground: root.foreground
                    fontFamily: root.fontFamily
                    enabled: !service.busy
                    onClicked: {
                      root.micIndex = index
                      root.chosenMic = modelData.name
                      root.chosenChannel = 0
                      channelBox.currentIndex = 0
                      service.rememberSelection(root.chosenSink, root.chosenMic, 0)
                    }
                  }

                  // Flush with every other line in the section, so the panel
                  // has one left edge rather than several.  It reads as this
                  // device's caption because it sits tight under it: the gap
                  // inside a row is a third of the gap between rows.
                  Flow {
                    width: parent.width
                    spacing: 0

                    Text {
                      textFormat: Text.PlainText
                      bottomPadding: microphoneRow.reasonsShown ? 0 : Style.space(3)
                      text: root.microphoneNote(modelData)
                        + (root.microphoneVerdict(modelData) !== "" ? "  ·  " : "")
                      color: root.dim
                      font.family: root.fontFamily
                      font.pixelSize: Style.font.caption
                    }

                    // The verdict is the handle: click it for the reasons.
                    Text {
                      textFormat: Text.PlainText
                      visible: root.microphoneVerdict(modelData) !== ""
                      bottomPadding: microphoneRow.reasonsShown ? 0 : Style.space(3)
                      text: root.microphoneVerdict(modelData)
                      color: root.dim
                      font.family: root.fontFamily
                      font.pixelSize: Style.font.caption
                      font.underline: true

                      MouseArea {
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        onClicked: microphoneRow.reasonsShown = !microphoneRow.reasonsShown
                      }
                    }
                  }

                  Text {
                    textFormat: Text.PlainText
                    visible: microphoneRow.reasonsShown && root.microphoneVerdict(modelData) !== ""
                    width: parent.width
                    bottomPadding: Style.space(3)
                    text: root.microphoneReasons(modelData)
                    color: root.dim
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.caption
                    wrapMode: Text.WordWrap
                  }
                }
              }
              // A device that is connected but missing from the list is the
              // kind of thing that reads as a bug, so it says why instead.
              Text {
                textFormat: Text.PlainText
                visible: (service.status.unusableMicrophones || []).length > 0
                width: parent.width
                text: (service.status.unusableMicrophones || []).join(", ")
                  + ((service.status.unusableMicrophones || []).length > 1
                      ? " are not supported as measurement inputs. "
                      : " is not supported as a measurement input. ")
                  + (service.status.asahiArrayHidden === true
                      ? "On Apple Silicon the built-in microphones sit behind a voice beamformer "
                        + "that adapts to what it hears and turns the speakers down, so a measurement "
                        + "through it would describe the beamformer. The raw microphones are hidden "
                        + "until one line of WirePlumber configuration shows them: see Apple Silicon "
                        + "(Asahi) in the plugin's README. A wired or USB microphone works as it is."
                      : "A headset or voice microphone is processed before it arrives, so it "
                        + "describes that processing rather than your speakers. Select the built-in "
                        + "microphone array or a wired or USB microphone.")
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }

              Text {
                textFormat: Text.PlainText
                visible: service.microphones.length === 0
                width: parent.width
                text: "No microphone found. Plug one in or middle-click the bar icon to refresh."
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }


              GridLayout {
                width: parent.width
                visible: root.multiMicAvailable() || !root.selectedMicIsInternal()
                columns: 2
                columnSpacing: Style.space(10)
                rowSpacing: Style.space(8)

                Text {
                  textFormat: Text.PlainText
                  visible: root.multiMicAvailable() || !root.selectedMicIsInternal()
                  text: "MIC CHANNEL"; color: root.dim; font.family: root.fontFamily; font.pixelSize: Style.font.caption; font.bold: true
                }
                QQC.ComboBox {
                  id: channelBox
                  visible: root.multiMicAvailable() || !root.selectedMicIsInternal()
                  Layout.fillWidth: true
                  model: root.channelOptions()
                  enabled: !service.busy
                  onActivated: {
                    root.chosenChannel = currentIndex
                    service.rememberSelection(root.chosenSink, root.chosenMic, currentIndex)
                  }
                }

                Text {
                  textFormat: Text.PlainText
                  visible: !root.selectedMicIsInternal()
                  text: "MIC CAL FILE"; color: root.dim; font.family: root.fontFamily; font.pixelSize: Style.font.caption; font.bold: true
                }
                QQC.TextField {
                  id: micCalPath
                  visible: !root.selectedMicIsInternal()
                  Layout.fillWidth: true
                  enabled: !service.busy
                  placeholderText: "Optional path to serial-number calibration .txt"
                  // A path; the helper is given it as one argument.
                  maximumLength: 1024
                  selectByMouse: true
                }
              }
            }
          }

          PanelSeparator { foreground: root.foreground }

          Fold {
            width: parent.width
            label: "Tune the fit"
            summary: root.tuneSummary()
            open: root.tuneOpen
            onToggled: root.tuneOpen = !root.tuneOpen

            // The voicing and the channel balance change the fit itself, so they
            // wait for a refit; the loudness level is only a gain, applied at once.
            Choice {
              width: parent.width
              label: "VOICING"
              options: [{ value: "neutral", label: "Flat" }, { value: "warm", label: "Warm" }]
              value: root.voicingMode
              note: root.voicingMode === "warm" ? "Softer and less sharp." : "Balanced, with the most detail."
              enabled: !service.busy
              onPicked: function(value) { root.voicingMode = value }
            }
            Choice {
              width: parent.width
              label: "LOUDER"
              options: [{ value: "protected", label: "Clean" }, { value: "balanced", label: "Balanced" },
                        { value: "matched", label: "Loud" }]
              value: root.loudnessMode
              note: root.loudnessNote()
              enabled: !service.working
              onPicked: function(value) {
                if (service.busy) return
                root.loudnessMode = value
                root.applyOptions()
              }
            }
            Choice {
              width: parent.width
              label: "CHANNEL BALANCE"
              options: [{ value: "off", label: "Off" }, { value: "auto", label: "Auto" }]
              value: root.channelTrimMode
              note: "Auto evens out left and right, but only from an external microphone placed where you "
                + "listen: built-in microphones hear where they sit, not what reaches you."
              enabled: !service.busy
              onPicked: function(value) { root.channelTrimMode = value }
            }
            ActionRow {
              visible: (root.refitPending() || root.canUpgradeBass) && root.hasMeasurement()
              width: parent.width
              icon: "󰑓"
              label: service.busy && service.phase === "refit" ? "Refitting…"
                : root.canUpgradeBass ? "Refit with bass protection" : "Refit with these settings"
              description: "Fits your last measurement again and plays it; what plays now stays in the list"
              enabled: !service.busy
              onClicked: service.refit(root.options())
            }
            Text {
              textFormat: Text.PlainText
              visible: root.refitPending() && !root.hasMeasurement()
              width: parent.width
              text: "There is no measurement of your own to fit again, so these apply to the next calibration."
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }

            ActionRow {
              visible: service.status.enabled && !service.status.bypass
                && service.status.profile !== null && service.status.profile !== undefined
              width: parent.width
              icon: "󰄾"
              label: service.busy && service.phase === "verify" ? "Checking…" : "Check the calibration"
              description: root.checkDescription()
              enabled: !service.busy && root.canMeasure && root.calibrationMicrophoneConnected()
              onClicked: service.verify()
            }
            ActionRow {
              visible: !root.spatialProfile && service.status.verification !== undefined
                && service.status.verification !== null
                && service.status.verification.stale === false
                && service.status.verification.verdict !== "inconclusive"
                && service.status.enabled && !service.status.bypass
              width: parent.width
              icon: "󰁨"
              label: service.busy && service.phase === "refine" ? "Improving…" : "Improve from the check"
              description: "Keep the mic still. Up to six new sweeps play. Only a verified improvement is kept."
              enabled: !service.busy
              onClicked: service.refine()
            }
            ActionRow {
              visible: service.status.enabled
              width: parent.width
              icon: "󰅖"
              label: "Switch off completely"
              description: "Takes the calibration out of the output; the list stays as it is"
              enabled: !service.busy
              onClicked: service.disable()
            }
          }

          Fold {
            width: parent.width
            label: "Save and share"
            summary: root.shareSummary()
            open: root.shareOpen
            onToggled: root.shareOpen = !root.shareOpen

            // A calibration that works is worth more to the next person with this
            // machine than to anyone.  Nothing about sharing happens before the press: even asking the GitHub
            // tool whether it is signed in reaches GitHub.
            Column {
              width: parent.width
              spacing: Style.space(6)
              visible: service.status.enabled === true
                && service.status.profile !== null && service.status.profile !== undefined

              ActionRow {
                width: parent.width
                icon: "󰖟"
                readonly property string sharedUrl: String((service.registry || {}).shared_url || "")
                readonly property bool asking: service.shareStatus !== null && service.shareStatus.state === "confirm"
                label: service.busy && service.phase === "share" ? (service.shareUploading ? "Sharing…" : "Checking the account…")
                  : sharedUrl !== "" ? "Shared with everyone  ·  open its page"
                  : asking && !root.shareFromStep
                    ? root.shareAgreeLabel()
                  : "Share with everyone"
                readonly property var reg: service.registry || ({})
                description: asking && !root.shareFromStep && sharedUrl === "" ? root.shareConfirmText()
                  : sharedUrl !== ""
                  ? "Others with " + String((service.status.hardware || {}).label || "this machine") + " find it in their panel"
                  : (reg.share_score !== null && reg.share_score !== undefined
                      ? "It would rate " + root.scoreBand(reg.share_score) + ", " + Number(reg.share_score) + " of 100"
                        + (reg.share_checked ? "" : "; check the calibration first and it scores higher")
                      : "For everyone with " + String((service.status.hardware || {}).label || "this machine"))
                    + (reg.share_replaces === true ? "  ·  replaces your earlier upload" : "")
                enabled: !service.busy && (sharedUrl !== "" || !root.checkFailed)
                onClicked: {
                  if (sharedUrl !== "") { service.openRegistryPage(sharedUrl); return }
                  var confirmed = asking && !root.shareFromStep
                  root.shareFromStep = false
                  service.share(confirmed)
                }
              }
              ActionRow {
                visible: !root.shareFromStep && service.shareStatus !== null && service.shareStatus.state === "confirm"
                width: parent.width
                icon: "󰅖"
                label: "Do not share"
                enabled: !service.busy
                onClicked: service.declineShare()
              }
              Text {
                textFormat: Text.PlainText
                visible: !root.shareFromStep && service.shareNote !== ""
                width: parent.width
                text: service.shareNote
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }
            }

            ActionRow {
              visible: service.status.enabled
                && service.status.profile !== null && service.status.profile !== undefined
              width: parent.width
              icon: "󰈔"
              label: service.busy && service.phase === "export" ? "Saving…" : "Save a file to Downloads"
              description: "For someone with " + String((service.status.hardware || {}).label || "this machine")
                + "; loading it plays it and adds it to their list"
              enabled: !service.busy
              onClicked: service.exportProfile()
            }
            ActionRow {
              visible: service.status.enabled
                && service.status.profile !== null && service.status.profile !== undefined
              width: parent.width
              icon: "󰏗"
              label: service.busy && service.phase === "vendor" ? "Saving…" : "Save as an Omarchy tuning"
              description: "tuning.conf and filter-chain.conf in the layout Omarchy ships under "
                + "default/audio/tunings, in Downloads, ready for a pull request"
              enabled: !service.busy
              onClicked: service.exportVendor()
            }
            Text {
              textFormat: Text.PlainText
              visible: service.exportNote !== ""
              width: parent.width
              text: service.exportNote
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }
            ActionRow {
              visible: service.status.vendorTrial === true
                || (service.status.enabled && service.status.vendorExport !== undefined
                    && service.status.vendorExport !== null)
              width: parent.width
              icon: "󰓦"
              label: service.busy && service.phase === "vendortry" ? "Starting…"
                : service.busy && service.phase === "vendorrestore" ? "Coming back…"
                : service.status.vendorTrial === true ? "Back to the calibration"
                : "Hear the exported tuning"
              description: service.status.vendorTrial === true
                ? "The exported tuning is playing beside the calibration; this moves the music back"
                : "Renders the tuning again, starts it as a second output beside the calibration and moves "
                  + "your music onto it without a break: the plain chain with its built-in deep bass, no compensation"
              enabled: !service.busy
              onClicked: service.status.vendorTrial === true ? service.vendorRestore() : service.vendorTry()
            }

            Toggle {
              width: parent.width
              label: "Look online for shared calibrations"
              description: service.registry.consent === "allowed"
                ? "On. Asks a public registry on GitHub for what others shared for "
                  + String((service.status.hardware || {}).label || "this model")
                  + ", about once a day; what it finds is in the list above."
                  + ((service.registry.profiles || []).length === 0 ? " None were shared for this model yet." : "")
                  + (service.registry.unreachable ? " The registry could not be reached just now." : "")
                : "Off. On, it asks a public registry on GitHub for what others shared for "
                  + String((service.status.hardware || {}).label || "this model") + "."
              checked: service.registry.consent === "allowed"
              enabled: !service.busy
              foreground: root.foreground
              fontFamily: root.fontFamily
              onClicked: service.registryAnswer(service.registry.consent === "allowed" ? "declined" : "allowed")
            }
            ActionRow {
              visible: service.registry.consent === "allowed"
              width: parent.width
              icon: "󰑓"
              label: service.busy && service.phase === "registry" ? "Looking…" : "Look again now"
              enabled: !service.busy
              onClicked: service.registryLookup(true)
            }
          }

          Fold {
            width: parent.width
            label: "Measurement details"
            summary: root.detailsSummary()
            open: root.detailsOpen
            onToggled: {
              root.detailsOpen = !root.detailsOpen
              // Every time, not just the first: measuring with another
              // microphone changes what there is to compare.
              if (root.detailsOpen) service.loadMicrophones()
            }

            PanelSectionHeader {
              text: service.proposal && service.proposal.quality
                ? "LAST MEASUREMENT  ·  " + String(service.proposal.quality.verdict).toUpperCase()
                  + (service.status.profile && service.status.profile.created_at === service.proposal.created_at
                      ? "  ·  PLAYING" : "")
                : "LAST MEASUREMENT  ·  NONE YET"
              foreground: service.proposal && service.proposal.quality
                && !service.proposal.quality.accepted
                ? root.urgent : root.foreground
              fontFamily: root.fontFamily
            }

            Column {
              visible: service.proposal !== null && service.proposal !== undefined
                && service.proposal.quality !== undefined
              width: parent.width
              spacing: Style.space(3)
              DetailRow {
                width: parent.width
                key: "Options"
                value: service.optionsLabel(service.proposal)
                  + (service.proposal && service.proposal.plugin_version ? "  ·  plugin " + service.proposal.plugin_version : "")
              }
              Repeater {
                model: root.measurementRows()
                DetailRow { width: parent.width; key: modelData.key; value: modelData.value }
              }
            }


            Text {
              textFormat: Text.PlainText
              visible: !!(service.proposal && service.proposal.quality && service.proposal.quality.accepted
                && (service.proposal.microphone || {}).internal === true)
              width: parent.width
              text: "The built-in microphone is all you need. An external one can refine the result further."
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }

            Column {
              visible: root.issueLines().length > 0
              width: parent.width
              spacing: Style.space(2)
              Repeater {
                model: root.issueLines()
                Text {
                  textFormat: Text.PlainText
                  width: parent.width
                  text: "•  " + modelData
                  color: service.proposal && service.proposal.quality
                    && !service.proposal.quality.accepted
                    ? root.urgent : root.dim
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                  wrapMode: Text.WordWrap
                }
              }
            }

            Column {
              visible: root.guidanceLines().length > 0
              width: parent.width
              spacing: Style.space(2)
              Text {
                textFormat: Text.PlainText
                text: "TRY"
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: true
              }
              Repeater {
                model: root.guidanceLines()
                Text {
                  textFormat: Text.PlainText
                  width: parent.width
                  text: "→  " + modelData
                  color: root.foreground
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                  wrapMode: Text.WordWrap
                }
              }
            }

            Text {
              textFormat: Text.PlainText
              visible: root.microphoneArrayText() !== ""
              width: parent.width
              text: root.microphoneArrayText()
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }

            // ---------------------------------------------------------- response
            Column {
              visible: service.proposal !== null && service.proposal !== undefined
                && service.proposal.measurement !== undefined
                && service.proposal.measurement.channels !== undefined
              width: parent.width
              spacing: Style.space(7)

              PanelSeparator { foreground: root.foreground }
              PanelSectionHeader {
                text: "MEASURED RESPONSE  ·  LEFT / RIGHT"
                foreground: root.foreground
                fontFamily: root.fontFamily
              }
              Canvas {
                id: responseCanvas
                width: parent.width
                height: Style.space(155)
                antialiasing: true

                onPaint: {
                  var context = getContext("2d")
                  context.clearRect(0, 0, width, height)
                  var proposal = service.proposal
                  if (!proposal || !proposal.measurement) return
                  var frequencies = proposal.measurement.frequency_hz || []
                  var channels = proposal.measurement.channels || []
                  if (frequencies.length < 2 || channels.length < 1) return

                  var padLeft = 34
                  var padRight = 8
                  var padTop = 8
                  var padBottom = 20
                  var plotWidth = width - padLeft - padRight
                  var plotHeight = height - padTop - padBottom
                  var minFrequency = 80
                  var maxFrequency = 16000
                  var minDb = -12
                  var maxDb = 12
                  function xFor(frequency) {
                    return padLeft + (Math.log(frequency / minFrequency)
                      / Math.log(maxFrequency / minFrequency)) * plotWidth
                  }
                  function yFor(value) {
                    return padTop + ((maxDb - Math.max(minDb, Math.min(maxDb, value)))
                      / (maxDb - minDb)) * plotHeight
                  }
                  var references = []
                  for (var channelIndex = 0; channelIndex < channels.length; channelIndex++) {
                    var response = channels[channelIndex].response_db || []
                    for (var index = 0; index < Math.min(frequencies.length, response.length); index++)
                      if (frequencies[index] >= 250 && frequencies[index] <= 1000)
                        references.push(Number(response[index]))
                  }
                  references.sort(function(left, right) { return left - right })
                  var reference = references.length > 0
                    ? references[Math.floor(references.length / 2)] : 0

                  context.lineWidth = 1
                  context.strokeStyle = root.dim
                  context.fillStyle = root.dim
                  context.font = "10px " + root.fontFamily
                  context.textBaseline = "middle"
                  var dbTicks = [-12, -6, 0, 6, 12]
                  for (var tickIndex = 0; tickIndex < dbTicks.length; tickIndex++) {
                    var tick = dbTicks[tickIndex]
                    var y = yFor(tick)
                    context.globalAlpha = tick === 0 ? 0.55 : 0.22
                    context.beginPath()
                    context.moveTo(padLeft, y)
                    context.lineTo(width - padRight, y)
                    context.stroke()
                    context.globalAlpha = 0.75
                    context.fillText((tick > 0 ? "+" : "") + tick, 2, y)
                  }
                  var frequencyTicks = [100, 1000, 10000]
                  var frequencyLabels = ["100", "1k", "10k"]
                  context.textAlign = "center"
                  context.textBaseline = "top"
                  for (tickIndex = 0; tickIndex < frequencyTicks.length; tickIndex++) {
                    var x = xFor(frequencyTicks[tickIndex])
                    context.globalAlpha = 0.22
                    context.beginPath()
                    context.moveTo(x, padTop)
                    context.lineTo(x, height - padBottom)
                    context.stroke()
                    context.globalAlpha = 0.75
                    context.fillText(frequencyLabels[tickIndex], x, height - padBottom + 4)
                  }

                  var colors = [root.foreground, root.dim]
                  for (channelIndex = 0; channelIndex < Math.min(2, channels.length); channelIndex++) {
                    response = channels[channelIndex].response_db || []
                    var uncertainty = channels[channelIndex].uncertainty_db || []
                    var count = Math.min(frequencies.length, response.length)
                    if (count < 2) continue
                    context.fillStyle = colors[channelIndex]
                    context.globalAlpha = 0.10
                    context.beginPath()
                    for (index = 0; index < count; index++) {
                      x = xFor(frequencies[index])
                      y = yFor(Number(response[index]) - reference
                        + Number(uncertainty[index] || 0))
                      if (index === 0) context.moveTo(x, y)
                      else context.lineTo(x, y)
                    }
                    for (index = count - 1; index >= 0; index--)
                      context.lineTo(xFor(frequencies[index]), yFor(Number(response[index])
                        - reference - Number(uncertainty[index] || 0)))
                    context.closePath()
                    context.fill()

                    context.strokeStyle = colors[channelIndex]
                    context.globalAlpha = channelIndex === 0 ? 0.95 : 0.70
                    context.lineWidth = channelIndex === 0 ? 1.8 : 1.4
                    context.beginPath()
                    for (index = 0; index < count; index++) {
                      x = xFor(frequencies[index])
                      y = yFor(Number(response[index]) - reference)
                      if (index === 0) context.moveTo(x, y)
                      else context.lineTo(x, y)
                    }
                    context.stroke()
                  }

                  var fit = proposal.fit
                  if (fit && fit.predicted_response_db) {
                    var predicted = fit.predicted_response_db
                    count = Math.min(frequencies.length, predicted.length)
                    context.strokeStyle = root.accent
                    context.globalAlpha = 0.95
                    context.lineWidth = 2.0
                    context.setLineDash([7, 4])
                    context.beginPath()
                    for (index = 0; index < count; index++) {
                      x = xFor(frequencies[index])
                      y = yFor(Number(predicted[index]) - reference)
                      if (index === 0) context.moveTo(x, y)
                      else context.lineTo(x, y)
                    }
                    context.stroke()
                  }
                  if (fit && fit.target && fit.target.aligned_db) {
                    var targetCurve = fit.target.aligned_db
                    count = Math.min(frequencies.length, targetCurve.length)
                    context.strokeStyle = root.foreground
                    context.globalAlpha = 0.82
                    context.lineWidth = 1.6
                    context.setLineDash([2, 4])
                    context.beginPath()
                    for (index = 0; index < count; index++) {
                      x = xFor(frequencies[index])
                      y = yFor(Number(targetCurve[index]) - reference)
                      if (index === 0) context.moveTo(x, y)
                      else context.lineTo(x, y)
                    }
                    context.stroke()
                  }
                  if (fit && fit.filters) {
                    context.setLineDash([])
                    context.strokeStyle = root.accent
                    context.globalAlpha = 0.62
                    context.lineWidth = 1.5
                    for (var filterIndex = 0; filterIndex < fit.filters.length; filterIndex++) {
                      var filterFrequency = Number(fit.filters[filterIndex].frequency_hz || 0)
                      if (filterFrequency < minFrequency || filterFrequency > maxFrequency) continue
                      x = xFor(filterFrequency)
                      context.beginPath()
                      context.moveTo(x, padTop)
                      context.lineTo(x, padTop + 7)
                      context.stroke()
                    }
                  }
                  context.setLineDash([])
                  context.globalAlpha = 1.0
                }
                onVisibleChanged: if (visible) requestPaint()
                onWidthChanged: requestPaint()
              }
              Column {
                width: parent.width
                spacing: Style.space(2)
                DetailRow { width: parent.width; key: "Solid lines"; value: "measured left (bright) and right (dim), ±12 dB around the 250–1000 Hz median" }
                DetailRow { width: parent.width; key: "Shaded band"; value: "repeat and noise uncertainty" }
                DetailRow { width: parent.width; key: "Accent dashed"; value: "predicted response after correction" }
                DetailRow { width: parent.width; key: "Dotted"; value: "target curve  ·  top ticks mark section centres" }
              }
            }

            // ---------------------------------------------------------- sections
            Column {
              visible: service.proposal !== null && service.proposal !== undefined
                && service.proposal.fit !== null && service.proposal.fit !== undefined
              width: parent.width
              spacing: Style.space(7)

              PanelSeparator { foreground: root.foreground }
              PanelSectionHeader { text: "SECTIONS"; foreground: root.foreground; fontFamily: root.fontFamily }

              Column {
                width: parent.width
                spacing: Style.space(3)
                TableRow { width: parent.width; header: true; cells: ["#", "TYPE", "FREQUENCY", "Q", "GAIN"] }
                Repeater {
                  model: root.sectionRows()
                  TableRow { width: parent.width; cells: modelData }
                }
              }

              PanelSeparator { foreground: root.foreground }
              PanelSectionHeader { text: "FIT"; foreground: root.foreground; fontFamily: root.fontFamily }

              Column {
                width: parent.width
                spacing: Style.space(3)
                Repeater {
                  model: root.fitRows()
                  DetailRow { width: parent.width; key: modelData.key; value: modelData.value }
                }
              }
            }

            // ---------------------------------------------------------- microphones
            PanelSeparator { foreground: root.foreground }
            PanelSectionHeader {
              text: "MICROPHONES — WHAT EACH ONE MEASURED"
              foreground: root.foreground
              fontFamily: root.fontFamily
            }

            Column {
              width: parent.width
              spacing: Style.space(6)

              Canvas {
                id: microphoneCanvas
                width: parent.width
                height: Style.space(150)
                antialiasing: true
                visible: !!(service.micComparison
                  && (service.micComparison.internal || service.micComparison.external))
                onPaint: root.paintMicrophones(microphoneCanvas, service.micComparison)
                onVisibleChanged: if (visible) requestPaint()
              }

              // Which line is which, without a floating legend to misread.
              Row {
                width: parent.width
                spacing: Style.space(12)
                visible: microphoneCanvas.visible
                Text {
                  textFormat: Text.PlainText
                  text: "—  internal mic"
                  color: root.dim
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                }
                Text {
                  textFormat: Text.PlainText
                  text: "—  external mic"
                  color: root.accent
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                }
              }

              Text {
                textFormat: Text.PlainText
                width: parent.width
                text: root.microphoneComparisonText()
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }

              Column {
                width: parent.width
                spacing: Style.space(3)
                visible: !!(service.micComparison && service.micComparison.available)
                Repeater {
                  model: service.micComparison ? (service.micComparison.bands || []) : []
                  DetailRow {
                    width: parent.width
                    key: modelData.band
                    value: (Number(modelData.difference_db) > 0 ? "+" : "")
                      + Number(modelData.difference_db).toFixed(1)
                      + " dB on the internal mic"
                  }
                }
              }
            }

            // ---------------------------------------------------------- check
            Column {
              visible: service.status.verification !== undefined
                && service.status.verification !== null
              width: parent.width
              spacing: Style.space(7)

              PanelSeparator { foreground: root.foreground }
              PanelSectionHeader {
                text: "LAST CHECK  ·  " + String((service.status.verification || {}).verdict || "").toUpperCase()
                  + ((service.status.verification || {}).stale ? "  ·  STALE" : "")
                foreground: (service.status.verification || {}).verdict === "fail"
                  ? root.urgent : root.foreground
                fontFamily: root.fontFamily
              }
              Column {
                width: parent.width
                spacing: Style.space(3)
                Repeater {
                  model: root.verificationRows()
                  DetailRow { width: parent.width; key: modelData.key; value: modelData.value }
                }
              }
              Column {
                visible: ((service.status.verification || {}).notes || []).length > 0
                width: parent.width
                spacing: Style.space(2)
                Repeater {
                  model: (service.status.verification || {}).notes || []
                  Text {
                    textFormat: Text.PlainText
                    width: parent.width
                    text: "•  " + modelData
                    color: (service.status.verification || {}).verdict === "fail"
                      ? root.urgent : root.dim
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.caption
                    wrapMode: Text.WordWrap
                  }
                }
              }
            }

            // ---------------------------------------------------------- how it works
            PanelSeparator { foreground: root.foreground }
            PanelSectionHeader { text: "HOW IT WORKS"; foreground: root.foreground; fontFamily: root.fontFamily }
            Column {
              width: parent.width
              spacing: Style.space(3)
              DetailRow { width: parent.width; key: "Measure"; value: "three sine sweeps per speaker, gated to the direct sound, noise floor measured between sweeps" }
              DetailRow { width: parent.width; key: "Fit"; value: "sections are added one at a time and kept only when a held-out repeat also improves" }
              DetailRow { width: parent.width; key: "Limits"; value: "cuts preferred; whole correction never below -15 dB, boosts capped, shelves cut-only" }
              DetailRow { width: parent.width; key: "Protect"; value: "high-pass at the frequency where the speaker gives up; input trim pays for every boost; -1 dBFS limiter; make-up only when chosen" }
              DetailRow {
                width: parent.width
                key: "Deep bass"
                value: (service.status.deepBass === "on" ? "on" : "off")
                  + "; built into the chain: what lies below the high-pass corner is saturated and its "
                  + "harmonics between the corner and three times it are added back ahead of the EQ"
              }
            }
          }
        }
      }
    }
  }
}
