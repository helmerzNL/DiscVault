/*
 * DiscVault - What's new
 *
 * Tells a signed-in person what the release they are running changed (App-Guidance
 * shared/guidelines/whats-new.md). The text is written once, by the change that
 * made it, in app/changelog.d/*.json and shipped in the image; this module only
 * reads it from GET /api/next/whats-new. It calls nobody else and sends nothing
 * about the installation.
 *
 *   - The first time a release runs in a browser, a pop-up lists what is new since
 *     the release shown there before (several releases skipped: all of them, newest
 *     first). A browser with nothing remembered gets only the latest release.
 *   - The release last shown is remembered in localStorage when it is SHOWN, not
 *     when it is closed, so a reload while it is open does not show it twice. It is
 *     not retried when the server cannot be reached: a missed pop-up beats one on
 *     every page load.
 *   - Nothing for a development build, and nothing when no text is written for the
 *     release (it is still remembered).
 *   - The text is one plain line per entry and is only ever put in with textContent,
 *     never as markup, so a changelog can never inject anything into the app.
 *   - The Profile card button ("What's new") opens the same dialog with the whole
 *     history.
 *
 * The inline SPA exposes window.DiscVaultApp (t, authHeaders, locale) as the only
 * coupling; without it the module still works, in English.
 */
(function (root) {
  "use strict";

  var STORAGE_KEY = "dv_whatsnew_seen_v1";
  var ENDPOINT = "/api/next/whats-new";
  var SECTIONS = [
    {type: "new", key: "whatsNew.sectionNew", fallback: "New"},
    {type: "improved", key: "whatsNew.sectionImproved", fallback: "Improved"},
    {type: "fix", key: "whatsNew.sectionFixed", fallback: "Fixed"}
  ];
  var BUSY_RETRY_MS = 1500;
  var BUSY_RETRIES = 8;

  var shownThisPage = false;
  var loading = false;

  function app() { return root.DiscVaultApp || {}; }
  function t(key, fallback) {
    try {
      if (typeof app().t === "function") return app().t(key, fallback) || fallback;
    } catch (e) { /* fall through */ }
    return fallback;
  }
  function $(id) { return document.getElementById(id); }

  // ---------------------------------------------------------------- storage
  function isVersion(value) { return /^\d+\.\d+\.\d+$/.test(String(value || "")); }

  function remembered() {
    try {
      var value = root.localStorage.getItem(STORAGE_KEY);
      return isVersion(value) ? value : "";
    } catch (e) { return ""; } // storage can be absent or blocked
  }

  function remember(version) {
    try { root.localStorage.setItem(STORAGE_KEY, version); } catch (e) { /* ignore */ }
  }

  // ---------------------------------------------------------------- network
  async function fetchVersions(options) {
    var params = [];
    var locale = typeof app().locale === "function" ? app().locale() : (root.document.documentElement.lang || "");
    if (locale) params.push("lang=" + encodeURIComponent(locale));
    if (options.since) params.push("since=" + encodeURIComponent(options.since));
    if (options.limit) params.push("limit=" + encodeURIComponent(options.limit));
    var headers = typeof app().authHeaders === "function" ? app().authHeaders() : {};
    var response = await root.fetch(ENDPOINT + (params.length ? "?" + params.join("&") : ""), {headers: headers, credentials: "same-origin"});
    if (!response.ok) throw new Error("whats-new " + response.status);
    var payload = await response.json();
    return {
      current: isVersion(payload && payload.current) ? payload.current : "",
      versions: Array.isArray(payload && payload.versions) ? payload.versions : []
    };
  }

  // ----------------------------------------------------------------- dialog
  function formatDay(day) {
    var parsed = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(day || ""));
    if (!parsed) return "";
    try {
      var locale = typeof app().locale === "function" ? app().locale() : undefined;
      return new Intl.DateTimeFormat(locale || undefined, {year: "numeric", month: "long", day: "numeric", timeZone: "UTC"})
        .format(new Date(Date.UTC(+parsed[1], +parsed[2] - 1, +parsed[3])));
    } catch (e) { return String(day); }
  }

  function element(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text; // text, never markup
    return node;
  }

  function ensureDialog() {
    var dialog = $("whatsNewDialog");
    if (dialog) return dialog;
    dialog = element("dialog", "whatsnew-dialog");
    dialog.id = "whatsNewDialog";
    dialog.setAttribute("aria-labelledby", "whatsNewTitle");
    var panel = element("div", "whatsnew-panel");
    var close = element("button", "icon-button support-prompt-close", "\u00d7");
    close.type = "button";
    close.id = "whatsNewClose";
    close.setAttribute("aria-label", t("common.close", "Close"));
    var title = element("h2", "", t("whatsNew.title", "What's new"));
    title.id = "whatsNewTitle";
    var body = element("div", "whatsnew-body");
    body.id = "whatsNewBody";
    var actions = element("div", "whatsnew-actions");
    var done = element("button", "primary-button", t("whatsNew.done", "Got it"));
    done.type = "button";
    done.id = "whatsNewDone";
    actions.appendChild(done);
    panel.appendChild(close);
    panel.appendChild(title);
    panel.appendChild(body);
    panel.appendChild(actions);
    dialog.appendChild(panel);
    document.body.appendChild(dialog);
    close.addEventListener("click", function () { closeDialog(); });
    done.addEventListener("click", function () { closeDialog(); });
    // A click on the backdrop (the dialog element itself, outside the panel) closes it.
    dialog.addEventListener("click", function (event) { if (event.target === dialog) closeDialog(); });
    return dialog;
  }

  function closeDialog() {
    var dialog = $("whatsNewDialog");
    if (!dialog) return;
    if (typeof dialog.close === "function") dialog.close(); else dialog.removeAttribute("open");
  }

  function render(versions, emptyMessage) {
    var dialog = ensureDialog();
    $("whatsNewTitle").textContent = t("whatsNew.title", "What's new");
    $("whatsNewDone").textContent = t("whatsNew.done", "Got it");
    $("whatsNewClose").setAttribute("aria-label", t("common.close", "Close"));
    var body = $("whatsNewBody");
    body.textContent = "";
    if (!versions.length) {
      body.appendChild(element("p", "whatsnew-empty", emptyMessage || t("whatsNew.empty", "Nothing has been written down for this release yet.")));
    }
    versions.forEach(function (item) {
      var block = element("section", "whatsnew-version");
      var head = element("header", "whatsnew-version-head");
      head.appendChild(element("strong", "whatsnew-version-number", "v" + String(item.version || "")));
      var day = formatDay(item.date);
      if (day) head.appendChild(element("span", "whatsnew-version-date", day));
      block.appendChild(head);
      var entries = Array.isArray(item.entries) ? item.entries : [];
      SECTIONS.forEach(function (section) {
        var texts = entries.filter(function (entry) { return entry && entry.type === section.type && entry.text; });
        if (!texts.length) return;
        block.appendChild(element("h3", "whatsnew-section whatsnew-section--" + section.type, t(section.key, section.fallback)));
        var list = element("ul", "whatsnew-list");
        texts.forEach(function (entry) { list.appendChild(element("li", "", String(entry.text))); });
        block.appendChild(list);
      });
      body.appendChild(block);
    });
    return dialog;
  }

  function openDialog(dialog) {
    if (dialog.open) return;
    if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.setAttribute("open", "");
    var done = $("whatsNewDone");
    if (done && typeof done.focus === "function") done.focus();
  }

  // ----------------------------------------------------------------- public
  function anotherDialogOpen() {
    var open = document.querySelectorAll("dialog[open]");
    for (var i = 0; i < open.length; i++) if (open[i].id !== "whatsNewDialog") return true;
    return false;
  }

  /** The pop-up after sign-in. Safe to call more than once: it shows at most once per page and per release. */
  async function maybeShow() {
    if (shownThisPage || loading) return;
    loading = true;
    try {
      var seen = remembered();
      var result;
      try {
        // Nothing remembered (new browser, or the release that introduced this): the latest release only.
        result = await fetchVersions(seen ? {since: seen} : {limit: 1});
      } catch (e) {
        return; // not retried: a missed pop-up is better than one on every page load
      }
      if (!result.current) return; // a development build announces nothing
      if (!result.versions.length) {
        remember(result.current); // nothing written for it, but it has been looked at
        return;
      }
      // Another dialog (support prompt, invitation) has the screen: wait a moment rather than stack on it.
      for (var attempt = 0; attempt < BUSY_RETRIES && anotherDialogOpen(); attempt++) {
        await new Promise(function (resolve) { root.setTimeout(resolve, BUSY_RETRY_MS); });
      }
      if (anotherDialogOpen()) return; // still busy: leave it for the next start
      remember(result.current); // when shown, not when closed
      shownThisPage = true;
      openDialog(render(result.versions));
    } finally {
      loading = false;
    }
  }

  /** The Profile card button: the whole history, on request. */
  async function openHistory() {
    var button = $("profileWhatsNewButton");
    if (button) button.disabled = true;
    try {
      var result = await fetchVersions({});
      openDialog(render(result.versions));
    } catch (e) {
      openDialog(render([], t("whatsNew.unavailable", "What's new could not be loaded.")));
    } finally {
      if (button) button.disabled = false;
    }
  }

  function bind() {
    document.addEventListener("click", function (event) {
      var target = event.target && event.target.closest ? event.target.closest("#profileWhatsNewButton") : null;
      if (target) openHistory();
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bind);
  else bind();

  root.DiscVaultWhatsNew = {maybeShow: maybeShow, open: openHistory};
})(typeof window !== "undefined" ? window : this);
