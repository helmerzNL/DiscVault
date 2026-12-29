/*
 * DiscVault - Report a problem
 *
 * The PWA counterpart of the iOS "Report a problem" (App-Guidance
 * projects/discvault/specs/problem-report.md). One recording, one plain-text
 * file the user previews and then sends through their own mail or share
 * action. This module makes no network call to anyone but the user's own
 * DiscVault server, and none at all until the user asks for a report.
 *
 * What it keeps, and why that is safe to send:
 *
 *   - A bounded, in-memory buffer of errors, rejected promises, console
 *     warnings/errors, FAILED api calls and service-worker / connectivity
 *     events. It is always on and never leaves the page by itself.
 *   - While the user records (30 minutes at most), every api call and every
 *     route change as well. The buffer is then also kept in localStorage so a
 *     reload does not lose it.
 *   - Never a request or response body, a header, a query string, a title, a
 *     barcode, a token or the server URL. Paths are stored as templates
 *     (/movies/:id). The same rules the server applies in
 *     next_diagnostics.redact_text are applied here, in this file, before an
 *     entry is stored - not when the report is built - so nothing sensitive is
 *     ever held that could later be leaked.
 *
 * The inline SPA exposes window.DiscVaultApp (t, authHeaders, appVersion) as
 * the only coupling; without it the module still works, in English.
 */
(function (root) {
  "use strict";

  var STORAGE_KEY = "dv_problem_report_v1";
  var MAX_ENTRIES = 300;
  var MAX_RECORDING_MS = 30 * 60 * 1000;
  var MAX_TEXT = 600;
  var MAX_REQUEST_IDS = 100;
  var SLOW_MS = 4000;
  var SUPPORT_ADDRESS = "support@discvault.eu";

  var entries = [];
  var recordingUntil = 0;
  var recordingTimer = null;
  var persistTimer = null;
  var lastReport = null; // {text, filename}
  // Set when a recording ends and cleared once the user has seen the report (or
  // dismissed the reminder), so a stopped recording is never silently forgotten.
  var reviewPending = false;

  // ------------------------------------------------------------ redaction
  // Kept in step with next_diagnostics.py (redact_text / normalise_path).
  var EMAIL = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g;
  var BEARER = /\b(bearer|basic)\s+[A-Za-z0-9._~+\/=-]{8,}/gi;
  var URL_QUERY = /(https?:\/\/[^\s?#]+)[?#][^\s]*/g;
  var URL_HOST = /\b(https?|wss?):\/\/[^\s\/?#'"]+/g;
  var IPV4 = /\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b/g;
  var KEYED = /\b(token|secret|password|passwd|api[_-]?key|apikey|authorization|cookie|session)\b(\s*[=:]\s*)[^\s,;&]+/gi;
  var UUID = /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi;
  var LONG_DIGITS = /\b\d{8,}\b/g;
  var LONG_TOKEN = /\b[A-Za-z0-9_-]{32,}\b/g;
  var PATH_INT = /(\/)\d+(?=\/|$)/g;
  var QUOTED = /(['"])(?:(?!\1).){3,200}?\1/g;

  function redact(value) {
    var text = value === null || value === undefined ? "" : String(value);
    text = text.replace(/\r/g, " ").replace(/\n/g, " \u23ce ");
    text = text.replace(BEARER, "$1 ***");
    text = text.replace(KEYED, function (m, a, b) { return a + b + "***"; });
    text = text.replace(URL_QUERY, "$1?\u2026");
    text = text.replace(EMAIL, "<email>");
    text = text.replace(URL_HOST, "$1://<server>");
    text = text.replace(IPV4, "<server>");
    // This server's own name can also appear on its own, outside a URL.
    var host = root.location && root.location.hostname;
    if (host && host !== "localhost") text = text.split(host).join("<server>");
    text = text.replace(UUID, "<id>");
    text = text.replace(LONG_DIGITS, "<number>");
    text = text.replace(LONG_TOKEN, "<token>");
    text = text.replace(QUOTED, function (m, q) { return q + "\u2026" + q; });
    text = text.replace(PATH_INT, "$1:id");
    if (text.length > MAX_TEXT) text = text.slice(0, MAX_TEXT - 1) + "\u2026";
    return text;
  }

  function normalisePath(raw) {
    var path = String(raw || "");
    try {
      path = new URL(path, root.location.href).pathname;
    } catch (e) {
      path = path.split("?")[0].split("#")[0];
    }
    path = path.replace(UUID, ":id").replace(PATH_INT, "$1:id");
    return path.slice(0, 200);
  }

  // One stack frame becomes "function @ file.js:line:col" - no origin, no query.
  function compactStack(stack) {
    if (!stack) return "";
    return String(stack).split("\n").slice(0, 7).map(function (line) {
      return redact(line.replace(/https?:\/\/[^\/\s)]+/g, "").replace(/\?[^\s:)]*/g, "").trim());
    }).join(" | ");
  }

  // -------------------------------------------------------------- buffer
  function recording() {
    return recordingUntil > Date.now();
  }

  function push(entry) {
    entry.t = Date.now();
    entries.push(entry);
    if (entries.length > MAX_ENTRIES) entries.splice(0, entries.length - MAX_ENTRIES);
    schedulePersist();
  }

  function schedulePersist() {
    if (!recording() || persistTimer) return;
    persistTimer = setTimeout(function () {
      persistTimer = null;
      persist();
    }, 1000);
  }

  function persist() {
    try {
      if (!recording() && !entries.length && !reviewPending) {
        root.localStorage.removeItem(STORAGE_KEY);
        return;
      }
      root.localStorage.setItem(STORAGE_KEY, JSON.stringify({until: recordingUntil, review: reviewPending, entries: entries}));
    } catch (e) { /* storage full or blocked: the in-memory buffer still works */ }
  }

  function restore() {
    try {
      var saved = JSON.parse(root.localStorage.getItem(STORAGE_KEY) || "null");
      if (!saved || !Array.isArray(saved.entries)) return;
      // A stored buffer older than a recording window is stale: discard it.
      var newest = saved.entries.length ? saved.entries[saved.entries.length - 1].t : 0;
      if (saved.until && saved.until > Date.now()) {
        recordingUntil = saved.until;
      } else if (saved.review) {
        // A recording ended while the page was closed: the reminder still holds.
        reviewPending = true;
      } else if (Date.now() - newest > MAX_RECORDING_MS) {
        root.localStorage.removeItem(STORAGE_KEY);
        return;
      }
      entries = saved.entries.concat(entries).slice(-MAX_ENTRIES);
    } catch (e) { /* ignore a corrupt buffer */ }
  }

  // ------------------------------------------------------------- capture
  function onError(event) {
    var err = event && event.error;
    push({
      k: "error",
      m: redact((err && err.message) || (event && event.message) || "error"),
      s: compactStack(err && err.stack) ||
        (event && event.filename ? normalisePath(event.filename) + ":" + event.lineno + ":" + event.colno : "")
    });
  }

  function onRejection(event) {
    var reason = event && event.reason;
    push({
      k: "rejection",
      m: redact((reason && reason.message) || reason || "unhandled rejection"),
      s: compactStack(reason && reason.stack)
    });
  }

  function wrapConsole() {
    ["warn", "error"].forEach(function (level) {
      var original = root.console && root.console[level];
      if (typeof original !== "function") return;
      root.console[level] = function () {
        try {
          push({
            k: "console",
            l: level,
            m: Array.prototype.slice.call(arguments).map(function (a) {
              return a && a.message ? a.message : typeof a === "object" ? "[object]" : a;
            }).join(" ").slice(0, MAX_TEXT)
          });
          entries[entries.length - 1].m = redact(entries[entries.length - 1].m);
        } catch (e) { /* never break the page's own logging */ }
        return original.apply(this, arguments);
      };
    });
  }

  function wrapFetch() {
    if (typeof root.fetch !== "function") return;
    var original = root.fetch;
    root.fetch = function (input, init) {
      var started = Date.now();
      var info = null;
      try {
        var raw = typeof input === "string" ? input : (input && input.url) || "";
        var target = new URL(raw, root.location.href);
        if (target.origin === root.location.origin && target.pathname.indexOf("/api/") === 0 &&
            target.pathname.indexOf("/api/next/diagnostics") !== 0) {
          info = {
            method: String((init && init.method) || (input && input.method) || "GET").toUpperCase(),
            path: normalisePath(target.pathname)
          };
        }
      } catch (e) { info = null; }
      var result = original.apply(this, arguments);
      if (!info) return result;
      return result.then(function (res) {
        var ms = Date.now() - started;
        var failed = !res.ok;
        if (failed || ms >= SLOW_MS || recording()) {
          push({
            k: "api", method: info.method, path: info.path, status: res.status, ms: ms,
            rid: res.headers && res.headers.get ? res.headers.get("X-Request-Id") || "" : "",
            flag: failed ? "failed" : ms >= SLOW_MS ? "slow" : ""
          });
        }
        return res;
      }, function (error) {
        push({
          k: "api", method: info.method, path: info.path, status: 0, ms: Date.now() - started,
          rid: "", flag: "network", m: redact(error && error.message)
        });
        throw error;
      });
    };
  }

  function watchEnvironment() {
    root.addEventListener("online", function () { push({k: "net", m: "online"}); });
    root.addEventListener("offline", function () { push({k: "net", m: "offline"}); });
    if (root.navigator && navigator.serviceWorker) {
      navigator.serviceWorker.addEventListener("controllerchange", function () {
        push({k: "sw", m: "controllerchange"});
      });
      navigator.serviceWorker.addEventListener("message", function (event) {
        var type = event && event.data && event.data.type;
        if (type) push({k: "sw", m: redact(type)});
      });
    }
    root.addEventListener("popstate", function () {
      if (recording()) push({k: "nav", path: normalisePath(root.location.pathname)});
    });
    ["pushState", "replaceState"].forEach(function (name) {
      var original = root.history && root.history[name];
      if (typeof original !== "function") return;
      root.history[name] = function () {
        var out = original.apply(this, arguments);
        if (recording()) push({k: "nav", path: normalisePath(root.location.pathname)});
        return out;
      };
    });
  }

  // ----------------------------------------------------------- recording
  function startRecording() {
    recordingUntil = Date.now() + MAX_RECORDING_MS;
    reviewPending = false;
    push({k: "rec", m: "start"});
    armTimer();
    persist();
    renderState();
  }

  function stopRecording(reason) {
    if (!recording() && !recordingUntil) return;
    recordingUntil = 0;
    reviewPending = true;
    push({k: "rec", m: reason || "stop"});
    if (recordingTimer) { clearTimeout(recordingTimer); recordingTimer = null; }
    persist();
    renderState();
  }

  function armTimer() {
    if (recordingTimer) clearTimeout(recordingTimer);
    var left = recordingUntil - Date.now();
    if (left <= 0) return;
    recordingTimer = setTimeout(function () { stopRecording("auto-stop (30 min)"); }, left);
  }

  // -------------------------------------------------------------- report
  function app() { return root.DiscVaultApp || {}; }
  function t(key, fallback) { return app().t ? app().t(key, fallback) : fallback; }

  function pad(n) { return n < 10 ? "0" + n : "" + n; }
  function iso(ms) { return new Date(ms).toISOString(); }
  function stamp(ms) { var d = new Date(ms); return pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()) + ":" + pad(d.getUTCSeconds()); }

  function entryLine(e) {
    var head = stamp(e.t) + "Z  " + e.k;
    switch (e.k) {
      case "api":
        return head + "  " + e.method + " " + e.path + " -> " + e.status + " (" + e.ms + " ms)" +
          (e.flag ? " [" + e.flag + "]" : "") + (e.rid ? " rid=" + e.rid : "") + (e.m ? "  " + e.m : "");
      case "nav": return head + "  " + e.path;
      case "console": return head + "  " + e.l + ": " + e.m;
      case "error":
      case "rejection": return head + "  " + e.m + (e.s ? "  @ " + e.s : "");
      default: return head + "  " + (e.m || "");
    }
  }

  function displayMode() {
    try {
      if (root.matchMedia("(display-mode: standalone)").matches) return "standalone (installed)";
      if (root.navigator.standalone) return "standalone (iOS home screen)";
    } catch (e) { /* ignore */ }
    return "browser tab";
  }

  async function environmentLines() {
    var lines = [];
    var nav = root.navigator || {};
    lines.push("App version: " + (app().appVersion ? app().appVersion() : "unknown"));
    lines.push("Browser: " + (nav.userAgent || "unknown"));
    lines.push("Platform: " + (nav.platform || "unknown"));
    lines.push("Language: " + (nav.language || "unknown") + (app().locale ? " (app: " + app().locale() + ")" : ""));
    lines.push("Display mode: " + displayMode());
    lines.push("Screen: " + root.screen.width + "x" + root.screen.height + " @" + (root.devicePixelRatio || 1) + "x, viewport " + root.innerWidth + "x" + root.innerHeight);
    lines.push("Online: " + (nav.onLine === false ? "no" : "yes"));
    lines.push("UTC offset: " + (-new Date().getTimezoneOffset() / 60) + "h");
    try {
      if (nav.serviceWorker) {
        var regs = await nav.serviceWorker.getRegistrations();
        lines.push("Service worker: " + (regs.length ? regs.length + " registered, " + (nav.serviceWorker.controller ? "controlling" : "not controlling") : "none"));
      }
      if (nav.storage && nav.storage.estimate) {
        var est = await nav.storage.estimate();
        lines.push("Storage: " + Math.round((est.usage || 0) / 1048576) + " MB of " + Math.round((est.quota || 0) / 1048576) + " MB");
      }
    } catch (e) { /* optional */ }
    return lines;
  }

  function failedRequestIds() {
    var ids = [];
    for (var i = entries.length - 1; i >= 0 && ids.length < MAX_REQUEST_IDS; i--) {
      var e = entries[i];
      if (e.k === "api" && e.rid && e.flag && ids.indexOf(e.rid) < 0) ids.push(e.rid);
    }
    return ids;
  }

  async function fetchServerSection(includeAll) {
    var headers = Object.assign({"Content-Type": "application/json"}, app().authHeaders ? app().authHeaders() : {});
    var res = await root.fetch("/api/next/diagnostics/report", {
      method: "POST", headers: headers, credentials: "same-origin",
      body: JSON.stringify({requestIds: failedRequestIds(), includeAll: !!includeAll})
    });
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }

  async function buildReport(options) {
    options = options || {};
    var now = Date.now();
    var out = [];
    out.push("DiscVault problem report");
    out.push("========================");
    out.push("Generated: " + iso(now));
    out.push("");
    out.push("[Description]");
    out.push(options.description ? options.description.trim() : "(none)");
    out.push("");
    out.push("[Environment]");
    (await environmentLines()).forEach(function (l) { out.push(l); });

    var serverNote = "";
    var server = null;
    try {
      server = await fetchServerSection(options.includeAll);
    } catch (e) {
      serverNote = "Server section unavailable: " + redact(e && e.message);
    }
    if (server && server.header) {
      var h = server.header;
      out.push("Server version: " + (h.serverVersion || "?") + (h.serverBuild ? " (" + h.serverBuild + ")" : ""));
      out.push("Update channel: " + (h.updateChannel || "?"));
      out.push("Database reachable: " + (h.databaseReachable === null ? "?" : h.databaseReachable ? "yes" : "no"));
      if (h.verboseUntil) out.push("Verbose server logging until: " + iso(h.verboseUntil * 1000));
    }
    out.push("");
    out.push("[Browser log] " + entries.length + " entries" + (recording() ? " (recording)" : ""));
    entries.forEach(function (e) { out.push(entryLine(e)); });
    out.push("");
    var records = (server && server.records) || [];
    out.push("[Server log] " + (server ? (server.scope === "all" ? "all recent entries" : "entries for this browser's failed requests") : "") + " - " + records.length + " lines");
    if (serverNote) out.push(serverNote);
    records.forEach(function (r) {
      out.push(stamp(r.ts * 1000) + "Z  " + r.level + "  " + (r.requestId ? "rid=" + r.requestId + "  " : "") + (r.path || "") + "  " + r.logger + ": " + r.message);
    });
    out.push("");
    out.push("Not included: titles, barcodes, collection content, tokens, server address, account details.");

    var d = new Date(now);
    return {
      text: out.join("\n") + "\n",
      filename: "DiscVault-report-" + d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()) + ".txt"
    };
  }

  // ------------------------------------------------------------ delivery
  function download(report) {
    var blob = new Blob([report.text], {type: "text/plain;charset=utf-8"});
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url; a.download = report.filename;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 4000);
  }

  async function share(report) {
    var file = new File([report.text], report.filename, {type: "text/plain"});
    if (navigator.canShare && navigator.canShare({files: [file]})) {
      try {
        await navigator.share({files: [file], title: "DiscVault problem report", text: SUPPORT_ADDRESS});
        return true;
      } catch (e) {
        if (e && e.name === "AbortError") return true; // the user cancelled: not a failure
      }
    }
    return false;
  }

  function mailto() {
    var subject = encodeURIComponent("DiscVault problem report");
    var body = encodeURIComponent(t("problemReport.mailBody", "Hello,\n\nI attached the DiscVault problem report file.\n"));
    root.location.href = "mailto:" + SUPPORT_ADDRESS + "?subject=" + subject + "&body=" + body;
  }

  // ------------------------------------------------------------------ UI
  function $(id) { return document.getElementById(id); }

  function renderState() {
    var state = $("problemReportState");
    var start = $("problemReportStart");
    var stop = $("problemReportStop");
    if (!state || !start || !stop) return;
    var on = recording();
    start.classList.toggle("hidden", on);
    stop.classList.toggle("hidden", !on);
    var review = $("problemReportPreview");
    if (review) {
      // After a recording the next step is the review, so that is the loud button.
      review.classList.toggle("primary-button", reviewPending && !on);
      review.classList.toggle("secondary-button", !(reviewPending && !on));
    }
    if (on) {
      state.textContent = t("problemReport.recording", "Recording. Reproduce the problem, then stop. Stops by itself in {minutes} min.").replace("{minutes}", minutesLeft());
    } else if (reviewPending) {
      state.textContent = t("problemReport.stoppedNotice", "Recording stopped. Review the report before you send it.");
    } else {
      state.textContent = t("problemReport.idle", "Not recording. Errors are still kept in memory on this device.");
    }
    renderBanner();
  }

  function minutesLeft() {
    return Math.max(1, Math.ceil((recordingUntil - Date.now()) / 60000));
  }

  // The bar at the top of the app. It is the only thing that tells the user a
  // recording is running, so it must be on screen in every view and survive a
  // reload; clicking it opens the report dialog, where recording is stopped.
  function renderBanner() {
    var banner = $("problemReportBanner");
    if (!banner) return;
    var on = recording();
    banner.classList.toggle("hidden", !(on || reviewPending));
    banner.classList.toggle("is-recording", on);
    var text = $("problemReportBannerText");
    if (!text) return;
    text.textContent = on
      ? t("problemReport.bannerRecording", "Recording a problem report - {minutes} min left. Tap to view or stop.").replace("{minutes}", minutesLeft())
      : t("problemReport.bannerReview", "Recording stopped. Tap to review the report before sending it.");
    var dismiss = $("problemReportBannerDismiss");
    if (dismiss) dismiss.classList.toggle("hidden", on);
  }

  function dismissReview() {
    reviewPending = false;
    persist();
    renderState();
  }

  function setBusy(busy) {
    ["problemReportPreview", "problemReportStart", "problemReportStop"].forEach(function (id) {
      var n = $(id); if (n) n.disabled = busy;
    });
  }

  async function showPreview() {
    setBusy(true);
    var status = $("problemReportMessage");
    status.textContent = t("problemReport.building", "Building the report\u2026");
    try {
      if (recording()) stopRecording("stop");
      var owner = $("problemReportIncludeAll");
      lastReport = await buildReport({
        description: ($("problemReportDescription") || {}).value || "",
        includeAll: owner && !owner.closest(".hidden") && owner.checked
      });
      $("problemReportPreviewText").value = lastReport.text;
      $("problemReportStep1").classList.add("hidden");
      $("problemReportStep2").classList.remove("hidden");
      status.textContent = "";
      // The user is looking at the report now: the reminder has done its job.
      reviewPending = false;
      persist();
      renderState();
    } catch (e) {
      status.textContent = t("problemReport.failed", "The report could not be built.") + " " + redact(e && e.message);
    } finally {
      setBusy(false);
    }
  }

  async function send(how) {
    if (!lastReport) return;
    // The user may have edited the preview: what they see is what is sent.
    lastReport.text = $("problemReportPreviewText").value;
    var status = $("problemReportMessage");
    if (how === "share") {
      var shared = await share(lastReport);
      if (!shared) { download(lastReport); }
      status.textContent = shared ? "" : t("problemReport.downloaded", "Downloaded. Attach the file to your message.");
    } else {
      download(lastReport);
      mailto();
      status.textContent = t("problemReport.downloaded", "Downloaded. Attach the file to your message.");
    }
  }

  function backToStart() {
    $("problemReportStep2").classList.add("hidden");
    $("problemReportStep1").classList.remove("hidden");
  }

  function openDialog() {
    var dialog = $("problemReportDialog");
    if (!dialog) return;
    backToStart();
    $("problemReportMessage").textContent = "";
    var share = $("problemReportShare");
    if (share) share.classList.toggle("hidden", !(navigator.canShare && navigator.share));
    $("problemReportAddress").textContent = SUPPORT_ADDRESS;
    renderState();
    refreshOwnerControls();
    if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.setAttribute("open", "");
  }

  function closeDialog() {
    var dialog = $("problemReportDialog");
    if (!dialog) return;
    // Nothing is kept once the dialog closes: the built file only ever lived here.
    lastReport = null;
    var preview = $("problemReportPreviewText"); if (preview) preview.value = "";
    if (typeof dialog.close === "function") dialog.close(); else dialog.removeAttribute("open");
  }

  async function refreshOwnerControls() {
    var box = $("problemReportOwner");
    if (!box) return;
    try {
      var headers = app().authHeaders ? app().authHeaders() : {};
      var res = await root.fetch("/api/next/diagnostics/verbose", {headers: headers, credentials: "same-origin"});
      if (!res.ok) { box.classList.add("hidden"); return; }
      var data = await res.json();
      box.classList.remove("hidden");
      var toggle = $("problemReportVerbose");
      toggle.checked = !!data.active;
      var note = $("problemReportVerboseNote");
      note.textContent = data.active
        ? t("problemReport.verboseOn", "Verbose server logging is on until {time}.").replace("{time}", new Date(data.until * 1000).toLocaleTimeString())
        : "";
    } catch (e) { box.classList.add("hidden"); }
  }

  async function setVerbose(enabled) {
    var headers = Object.assign({"Content-Type": "application/json"}, app().authHeaders ? app().authHeaders() : {});
    await root.fetch("/api/next/diagnostics/verbose", {
      method: "POST", headers: headers, credentials: "same-origin",
      body: JSON.stringify(enabled ? {minutes: 30} : {enabled: false})
    });
    refreshOwnerControls();
  }

  function bind() {
    var openers = document.querySelectorAll("[data-problem-report-open]");
    openers.forEach(function (n) { n.addEventListener("click", openDialog); });
    var map = {
      problemReportStart: startRecording,
      problemReportStop: function () { stopRecording("stop"); },
      problemReportPreview: showPreview,
      problemReportBack: backToStart,
      problemReportClose: closeDialog,
      problemReportShare: function () { send("share"); },
      problemReportMail: function () { send("mail"); },
      problemReportDownload: function () { lastReport.text = $("problemReportPreviewText").value; download(lastReport); },
      problemReportCopyAddress: function () {
        if (navigator.clipboard) navigator.clipboard.writeText(SUPPORT_ADDRESS).catch(function () {});
      }
    };
    Object.keys(map).forEach(function (id) {
      var n = $(id); if (n) n.addEventListener("click", map[id]);
    });
    var banner = $("problemReportBannerOpen");
    if (banner) banner.addEventListener("click", openDialog);
    var dismiss = $("problemReportBannerDismiss");
    if (dismiss) dismiss.addEventListener("click", dismissReview);
    // The countdown in the bar only changes by the minute.
    setInterval(renderState, 30000);
    var verbose = $("problemReportVerbose");
    if (verbose) verbose.addEventListener("change", function () { setVerbose(verbose.checked); });
    var dialog = $("problemReportDialog");
    if (dialog) dialog.addEventListener("close", function () { lastReport = null; });
    renderState();
  }

  // --------------------------------------------------------------- init
  // Drain whatever the inline head snippet caught before this file loaded.
  (root.__dvEarly || []).forEach(function (item) {
    if (item.type === "error") onError(item.event);
    else if (item.type === "rejection") onRejection(item.event);
  });
  root.__dvEarly = {push: function (item) {
    if (item.type === "error") onError(item.event); else onRejection(item.event);
  }};
  restore();
  armTimer();
  root.addEventListener("error", onError);
  root.addEventListener("unhandledrejection", onRejection);
  wrapConsole();
  wrapFetch();
  watchEnvironment();
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bind);
  else bind();

  root.DiscVaultProblemReport = {
    redact: redact,
    normalisePath: normalisePath,
    entries: function () { return entries.slice(); },
    isRecording: recording,
    start: startRecording,
    stop: stopRecording,
    build: buildReport
  };
})(window);
