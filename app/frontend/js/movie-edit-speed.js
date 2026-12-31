/*
 * DiscVault - fast entry in the edit form
 *
 * Typing a release's specifications is mostly the same handful of moves many
 * times over: one more audio track, one more subtitle, the same disc again.
 * This module makes those moves reachable without leaving the keyboard, and
 * adds the three shortcuts for "the same again": duplicate a row, duplicate a
 * disc, copy the specifications of a release that is already in the library.
 *
 * It only ever changes the form. Nothing here stores anything: the form's own
 * collectors read the rows on Save, exactly as they do for rows added by hand,
 * so a row made here is saved by the same code as any other.
 *
 * The inline SPA exposes window.DiscVaultMovieEdit as the only coupling. The
 * parsing functions are pure and exported for the tests.
 */
(function (root) {
  "use strict";

  var ONE_PAGE_KEY = "dv_movie_edit_one_page";
  var SUBTITLE_TYPE_WORDS = {
    sdh: "sdh", forced: "forced", commentary: "commentary", comm: "commentary",
    cc: "closed_caption", closed: "closed_caption", captions: "closed_caption"
  };
  var CHANNELS = ["1.0", "2.0", "2.1", "3.0", "3.1", "4.0", "4.1", "5.0", "5.1", "6.0", "6.1", "7.0", "7.1"];

  function hooks() { return root.DiscVaultMovieEdit || null; }
  function t(key, fallback) {
    var h = hooks();
    return h && h.t ? h.t(key, fallback) : fallback;
  }

  // ---- Pure parsing ------------------------------------------------------

  function fold(value) {
    var text = String(value || "").toLowerCase();
    if (text.normalize) text = text.normalize("NFD").replace(/[\u0300-\u036f]/g, "");
    return text.trim();
  }

  // A name as it is compared: letters and digits only. The browser's own
  // names carry punctuation -- "Chinees (vereenvoudigd)", "Spaans
  // (Latijns-Amerika)", "Norwegian Bokmål" -- and a name picked from the
  // suggestions arrives with all of it.
  function nameKey(value) {
    var text = fold(value);
    try {
      text = text.replace(new RegExp("[^\\p{L}\\p{N}]+", "gu"), " ");
    } catch (error) {
      text = text.replace(/[()\[\]{}.,;:'"\/\\_-]+/g, " ");
    }
    return text.replace(/\s+/g, " ").trim();
  }
  function words(text) {
    return nameKey(text).split(" ").filter(Boolean);
  }

  // `languages` is [{code, names: [..]}], in the order the form offers them,
  // so a prefix lands on the common language first.
  function matchLanguage(words, languages) {
    for (var take = Math.min(6, words.length); take >= 1; take -= 1) {
      var phrase = fold(words.slice(0, take).join(" "));
      if (!phrase) continue;
      var code = phrase.replace(/ /g, "-");
      for (var i = 0; i < languages.length; i += 1) {
        if (languages[i].code === code) return {code: languages[i].code, used: take};
      }
      for (var j = 0; j < languages.length; j += 1) {
        for (var m = 0; m < languages[j].names.length; m += 1) {
          if (nameKey(languages[j].names[m]) === phrase) return {code: languages[j].code, used: take};
        }
      }
    }
    // A prefix is read in the user's own language first: in a Dutch interface
    // "du" is Duits (German), and only an English one makes it Dutch.
    var first = fold(words[0]);
    if (first.length >= 2) {
      for (var pass = 0; pass < 2; pass += 1) {
        for (var k = 0; k < languages.length; k += 1) {
          var names = pass === 0 ? languages[k].names.slice(0, 1) : languages[k].names.slice(1);
          for (var n = 0; n < names.length; n += 1) {
            if (nameKey(names[n]).indexOf(first) === 0) return {code: languages[k].code, used: 1};
          }
        }
      }
    }
    return null;
  }

  // A comma separates entries, unless the whole text is one language's name:
  // some names have a comma of their own.
  function splitTokens(text, languages) {
    var whole = nameKey(text);
    if (whole && languages) {
      for (var i = 0; i < languages.length; i += 1) {
        for (var n = 0; n < languages[i].names.length; n += 1) {
          if (nameKey(languages[i].names[n]) === whole) return [String(text).trim()];
        }
      }
    }
    return String(text || "").split(/[,;\n]+/).map(function (part) { return part.trim(); }).filter(Boolean);
  }

  // "Chinees (zh)", as the dropdown writes it. The code after the name is the
  // more exact of the two: the browser calls both `zh` and `cmn` "Chinees".
  function codeAfterName(rest, languages) {
    var code = rest.join("-");
    if (!code) return null;
    for (var i = 0; i < languages.length; i += 1) {
      if (languages[i].code === code) return code;
    }
    return null;
  }

  function parseSubtitle(token, languages) {
    var type = "full";
    var list = words(token).filter(function (word) {
      var mapped = SUBTITLE_TYPE_WORDS[word];
      if (mapped) { type = mapped; return false; }
      return true;
    });
    if (!list.length) return null;
    var language = matchLanguage(list, languages);
    if (!language) return null;
    var code = language.code;
    if (language.used !== list.length) {
      code = codeAfterName(list.slice(language.used), languages);
      if (!code) return null;
    }
    return {languageCode: code, subtitleType: type};
  }

  function parseAudioTrack(token, languages) {
    // The language is matched on bare words; the rest keeps its punctuation,
    // because "5.1", "dd+" and "dts:x" mean something.
    var raw = String(token || "").replace(/[()]/g, " ").split(/\s+/).filter(Boolean);
    if (!raw.length) return null;
    var language = null;
    var consumed = 0;
    for (var take = Math.min(6, raw.length); take >= 1 && !language; take -= 1) {
      var head = words(raw.slice(0, take).join(" "));
      var found = head.length ? matchLanguage(head, languages) : null;
      if (found && found.used === head.length) { language = found; consumed = take; }
    }
    if (!language) {
      var loose = matchLanguage(words(raw[0]), languages);
      if (!loose) return null;
      language = loose;
      consumed = 1;
    }
    var exact = raw.length > consumed ? codeAfterName([fold(raw[consumed])], languages) : null;
    // Only straight after a full name, and only in brackets: "English nl" is
    // not Dutch.
    if (exact && /^\(.*\)$/.test(String(token).trim().split(/\s+/)[consumed] || "")) {
      language = {code: exact, used: language.used};
      consumed += 1;
    }
    var rest = " " + fold(raw.slice(consumed).join(" ")).replace(/[^a-z0-9.+:]+/g, " ") + " ";
    var immersive = "";
    if (/ atmos /.test(rest)) immersive = "dolby_atmos";
    else if (/ dts ?:? ?x /.test(rest) || / dtsx /.test(rest)) immersive = "dts_x";
    else if (/ auro/.test(rest)) immersive = "auro_3d";
    if (/ headphone ?:? ?x /.test(rest)) immersive = "dts_headphone_x";
    var trackType = "";
    if (/ commentary | comm /.test(rest)) trackType = "commentary";
    else if (/ audio description | descriptive( audio)? /.test(rest)) trackType = "audio_description";
    else if (/ hearing impaired /.test(rest)) trackType = "hearing_impaired";
    var codec = "";
    if (/dts ?hd ?(ma|master)/.test(rest) || / dtshdma /.test(rest)) codec = "dts_hd_ma";
    else if (/dts ?hd ?(hr|high)/.test(rest)) codec = "dts_hd_hr";
    else if (/true ?hd/.test(rest)) codec = "dolby_truehd";
    else if (/ dts ?96 ?24 | dts 96 24 /.test(rest)) codec = "dts_96_24";
    else if (/ dts es | dts [0-9.]+ es /.test(rest)) codec = "dts_es";
    else if (/dolby surround|dolby digital surround/.test(rest)) codec = "dolby_surround";
    else if (/(dolby digital| dd ) ?([0-9.]+ )?ex /.test(rest)) codec = "dolby_digital_ex";
    else if (/ dd ?\+| ddp | digital plus|e ?ac ?3/.test(rest)) codec = "dolby_digital_plus";
    else if (/dolby digital| dd | ac ?3 /.test(rest)) codec = "dolby_digital";
    else if (/ l?pcm /.test(rest)) codec = "pcm";
    else if (/ aac /.test(rest)) codec = "aac";
    else if (/ mpeg| mp2 /.test(rest)) codec = "mpeg_audio";
    // DTS:X rides on a DTS-HD Master Audio stream; a bare "dts:x" says so.
    else if (immersive === "dts_x" || immersive === "dts_headphone_x") codec = "dts_hd_ma";
    else if (/ dts /.test(rest)) codec = "dts";
    var channels = "";
    for (var i = 0; i < CHANNELS.length; i += 1) {
      if (rest.indexOf(" " + CHANNELS[i] + " ") !== -1) { channels = CHANNELS[i]; break; }
    }
    if (!channels && / stereo /.test(rest)) channels = "2.0";
    if (!channels && / mono /.test(rest)) channels = "1.0";
    var track = {languageCode: language.code, codec: codec || null, channels: channels || null, immersiveFormat: immersive || null};
    if (trackType) track.audioTrackType = trackType;
    return track;
  }

  // Every name a language can be typed under: the label the form shows, then
  // the browser's names in the interface language and in English, in both of
  // its styles ("Chinese (Simplified)" and "Simplified Chinese"). The label
  // comes first, because a prefix is read in the user's own language first.
  function buildLanguages(codes, labelOf, locale) {
    var sources = [];
    [locale, "en"].forEach(function (tag) {
      if (!tag) return;
      ["standard", "dialect"].forEach(function (style) {
        try {
          sources.push(new Intl.DisplayNames([tag], {type: "language", languageDisplay: style}));
        } catch (error) { /* an older browser has one style, or none */ }
      });
    });
    return codes.map(function (code) {
      var names = [];
      var add = function (value) {
        var name = fold(value);
        if (name && name !== code && names.indexOf(name) === -1) names.push(name);
      };
      add(labelOf(code));
      sources.forEach(function (source) {
        try { add(source.of(code)); } catch (error) { /* unknown tag: no name */ }
      });
      return {code: code, names: names, label: labelOf(code)};
    });
  }

  root.DiscVaultMovieEditSpeed = {
    fold: fold, nameKey: nameKey, matchLanguage: matchLanguage, splitTokens: splitTokens,
    buildLanguages: buildLanguages,
    parseSubtitle: parseSubtitle, parseAudioTrack: parseAudioTrack
  };

  if (!root.document) return;
  var doc = root.document;

  // ---- Languages ---------------------------------------------------------

  var languageCache = null;
  var languageCacheKey = "";
  function languageIndex() {
    var h = hooks();
    if (!h) return [];
    var probe = h.languageLabel("nl");
    if (languageCache && languageCacheKey === probe) return languageCache;
    languageCache = buildLanguages(h.languages(), h.languageLabel, doc.documentElement.lang || "");
    languageCacheKey = probe;
    var list = doc.getElementById("movieEditLanguageList");
    if (list) {
      list.textContent = "";
      languageCache.forEach(function (entry) {
        if (!entry.label || entry.label === entry.code) return;
        var option = doc.createElement("option");
        option.value = entry.label;
        list.appendChild(option);
      });
    }
    return languageCache;
  }

  // ---- Rows --------------------------------------------------------------

  function firstControl(node) {
    return node ? node.querySelector("select, input:not([type=hidden]), textarea") : null;
  }
  function focusLastRow(editor) {
    var rows = editor.querySelectorAll(".movie-edit-track-row");
    var control = firstControl(rows[rows.length - 1]);
    if (control) control.focus();
  }
  function addRow(editor) {
    var add = editor.querySelector(".movie-edit-track-add");
    if (add) add.click();
  }
  function duplicateRow(row) {
    var copy = row.cloneNode(true);
    // cloneNode copies the markup, not what the user picked since.
    var from = row.querySelectorAll("select");
    var to = copy.querySelectorAll("select");
    for (var i = 0; i < from.length; i += 1) to[i].value = from[i].value;
    // The copy is a new track, not the imported text it was cloned from.
    copy.dataset.legacyText = "";
    copy.dataset.guess = "";
    copy.removeAttribute("title");
    row.parentNode.insertBefore(copy, row.nextSibling);
    var control = firstControl(copy);
    if (control) control.focus();
  }
  function removeRow(row) {
    var editor = row.closest(".movie-edit-track-editor");
    var neighbour = row.previousElementSibling || row.nextElementSibling;
    var remove = row.querySelector(".movie-edit-track-remove");
    if (remove) remove.click(); else row.remove();
    var target = neighbour && neighbour.isConnected ? firstControl(neighbour) : null;
    if (!target && editor) target = editor.querySelector(".movie-edit-track-quick");
    if (target) target.focus();
  }

  function quickStatus(input, message) {
    var status = input.nextElementSibling;
    if (!status || !status.classList.contains("movie-edit-track-quick-status")) {
      status = doc.createElement("span");
      status.className = "movie-edit-track-quick-status";
      status.setAttribute("role", "status");
      input.parentNode.insertBefore(status, input.nextSibling);
    }
    status.textContent = message || "";
    if (message) input.setAttribute("aria-invalid", "true"); else input.removeAttribute("aria-invalid");
  }

  function quickAdd(input) {
    var h = hooks();
    var editor = input.closest(".movie-edit-track-editor");
    var rows = editor && editor.querySelector(".movie-edit-track-rows");
    if (!h || !rows) return;
    var subtitles = input.dataset.trackQuick === "subtitles";
    var languages = languageIndex();
    var unknown = [];
    var html = "";
    var seen = {};
    if (subtitles) {
      rows.querySelectorAll(".movie-edit-track-row").forEach(function (row) {
        var selects = row.querySelectorAll("select");
        if (selects.length >= 2) seen[selects[0].value + "|" + selects[1].value] = true;
      });
    }
    splitTokens(input.value, languages).forEach(function (token) {
      var entry = subtitles ? parseSubtitle(token, languages) : parseAudioTrack(token, languages);
      if (!entry) { unknown.push(token); return; }
      if (subtitles) {
        // The same subtitle twice is a typo, never a second track.
        var key = entry.languageCode + "|" + entry.subtitleType;
        if (seen[key]) return;
        seen[key] = true;
      }
      html += subtitles ? h.subtitleRowHtml(entry) : h.audioTrackRowHtml(entry);
    });
    if (html) {
      var empty = rows.querySelector(".movie-edit-track-empty");
      if (empty) empty.remove();
      rows.insertAdjacentHTML("beforeend", html);
    }
    input.value = unknown.join(", ");
    quickStatus(input, unknown.length
      ? t("movieDetail.trackQuickUnknown", "Not recognised: {text}").replace("{text}", unknown.join(", "))
      : "");
  }

  // ---- Sections ----------------------------------------------------------

  function form() { return doc.getElementById("movieEditForm"); }
  function editing() {
    var panel = doc.getElementById("movieEditPanel");
    return !!panel && !panel.classList.contains("hidden") && panel.offsetParent !== null;
  }
  function onePage() {
    var f = form();
    return !!f && f.classList.contains("movie-edit-one-page");
  }
  function sectionTabs() {
    return Array.prototype.filter.call(
      doc.querySelectorAll('[data-detail-tab="movieEditSections"]'),
      function (button) { return !button.classList.contains("hidden"); }
    );
  }
  function goToSection(button) {
    var h = hooks();
    var panel = doc.getElementById(button.dataset.detailPanel);
    if (!panel) return;
    if (h && h.activateSection) h.activateSection(panel.id);
    if (onePage() && panel.scrollIntoView) panel.scrollIntoView({block: "start"});
    var control = Array.prototype.filter.call(
      panel.querySelectorAll("input:not([type=hidden]), select, textarea, button.movie-edit-track-add"),
      function (node) { return node.offsetParent !== null && !node.disabled && node.tabIndex >= 0; }
    )[0];
    if (control) control.focus({preventScroll: onePage()});
  }
  function applyOnePage(enabled) {
    var f = form();
    var toggle = doc.getElementById("movieEditOnePageToggle");
    if (f) f.classList.toggle("movie-edit-one-page", enabled);
    if (toggle) toggle.checked = enabled;
    // On one page the menu is a jump list, not a set of tabs to walk through.
    doc.querySelectorAll('[data-detail-tab="movieEditSections"]').forEach(function (button) {
      if (enabled) button.tabIndex = -1; else button.removeAttribute("tabindex");
    });
  }
  function storedOnePage() {
    try { return root.localStorage.getItem(ONE_PAGE_KEY) === "1"; } catch (error) { return false; }
  }

  // ---- Copy from another release -----------------------------------------

  function copyStatus(message) {
    var status = doc.getElementById("movieEditCopySpecsStatus");
    if (status) status.textContent = message || "";
  }
  function toggleCopyPanel(open) {
    var panel = doc.getElementById("movieEditCopySpecsPanel");
    var button = doc.getElementById("movieEditCopySpecs");
    if (!panel || !button) return;
    panel.classList.toggle("hidden", !open);
    button.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      var search = doc.getElementById("movieEditCopySpecsSearch");
      if (search) { search.value = ""; search.focus(); }
      renderCopyResults("");
    }
  }
  function copyCandidates(query) {
    var h = hooks();
    var library = root.DiscVaultLibrary;
    var movies = library && library.getMovies ? library.getMovies() : [];
    var needle = fold(query);
    var active = h ? String(h.activeMovieId() || "") : "";
    if (!needle) return [];
    var out = [];
    for (var i = 0; i < movies.length && out.length < 12; i += 1) {
      var movie = movies[i];
      if (!movie || String(movie.id) === active) continue;
      var haystack = fold([movie.title, movie.release_title, movie.original_title, movie.barcode].filter(Boolean).join(" "));
      if (haystack.indexOf(needle) !== -1) out.push(movie);
    }
    return out;
  }
  function renderCopyResults(query) {
    var results = doc.getElementById("movieEditCopySpecsResults");
    if (!results) return;
    results.textContent = "";
    var found = copyCandidates(query);
    if (!found.length) {
      if (fold(query)) {
        var none = doc.createElement("p");
        none.className = "hint";
        none.textContent = t("movieDetail.copySpecsNone", "No matching releases");
        results.appendChild(none);
      }
      return;
    }
    found.forEach(function (movie) {
      var button = doc.createElement("button");
      button.type = "button";
      button.className = "ghost-button";
      button.dataset.copySpecsId = String(movie.id);
      button.textContent = [movie.title, movie.year, movie.format, movie.edition].filter(Boolean).join(" · ");
      results.appendChild(button);
    });
  }
  function copyFrom(movieId) {
    var h = hooks();
    if (!h || !h.copySpecsFrom) return;
    Promise.resolve(h.copySpecsFrom(movieId)).then(function (result) {
      toggleCopyPanel(false);
      var title = (result && result.title) || "";
      copyStatus(result && result.empty
        ? t("movieDetail.copySpecsEmpty", "{title} has no audio, video or disc details to copy.").replace("{title}", title)
        : t("movieDetail.copySpecsDone", "Specifications copied from {title}. Nothing is stored until you save.").replace("{title}", title));
      var button = doc.getElementById("movieEditCopySpecs");
      if (button) button.focus();
    }).catch(function (error) {
      copyStatus(String((error && error.message) || error || ""));
    });
  }

  // ---- Wiring ------------------------------------------------------------

  function onKeydown(event) {
    if (!editing()) return;
    var mod = event.ctrlKey || event.metaKey;
    var target = event.target;
    var inForm = !!(target && target.closest && target.closest("#movieEditForm"));

    if (mod && !event.altKey && !event.shiftKey && (event.key === "s" || event.key === "S")) {
      event.preventDefault();
      var f = form();
      if (f && f.requestSubmit) f.requestSubmit(doc.getElementById("movieEditSaveButton"));
      return;
    }
    if (event.altKey && !mod && /^Digit[1-9]$/.test(event.code || "")) {
      var tabs = sectionTabs();
      var index = Number(event.code.slice(5)) - 1;
      if (tabs[index]) { event.preventDefault(); goToSection(tabs[index]); }
      return;
    }
    if (!inForm) return;

    if (event.altKey && !mod && event.code === "KeyL") {
      var holder = target.closest("label, fieldset, .movie-edit-track-editor");
      var lock = holder && holder.querySelector(".movie-edit-lock");
      if (lock) { event.preventDefault(); lock.click(); }
      return;
    }

    if (target.classList.contains("movie-edit-track-quick")) {
      if (event.key === "Enter" && !event.isComposing) {
        // Always: an Enter here must never submit the form.
        event.preventDefault();
        if (target.value.trim()) quickAdd(target);
      }
      return;
    }
    if (target.id === "movieEditCopySpecsSearch") {
      if (event.key === "Enter") {
        event.preventDefault();
        var firstResult = doc.querySelector("#movieEditCopySpecsResults [data-copy-specs-id]");
        if (firstResult) copyFrom(firstResult.dataset.copySpecsId);
      } else if (event.key === "Escape") {
        event.stopPropagation();
        toggleCopyPanel(false);
        var opener = doc.getElementById("movieEditCopySpecs");
        if (opener) opener.focus();
      }
      return;
    }

    var row = target.closest(".movie-edit-track-row");
    if (!row) return;
    var editor = row.closest(".movie-edit-track-editor");
    if (mod && event.key === "Enter") {
      event.preventDefault();
      addRow(editor);
      focusLastRow(editor);
    } else if (mod && (event.key === "d" || event.key === "D")) {
      event.preventDefault();
      duplicateRow(row);
    } else if (mod && (event.key === "Delete" || event.key === "Backspace")) {
      event.preventDefault();
      removeRow(row);
    } else if (event.key === "Enter" && !event.altKey && !event.shiftKey && target.tagName === "SELECT") {
      // Enter on the last value of the last row means "next track".
      var selects = row.querySelectorAll("select");
      var lastRow = !row.nextElementSibling;
      if (lastRow && selects[selects.length - 1] === target && selects[0].value) {
        event.preventDefault();
        addRow(editor);
        focusLastRow(editor);
      }
    }
  }

  function onClick(event) {
    var target = event.target;
    if (!target.closest) return;
    var duplicate = target.closest(".movie-edit-track-duplicate");
    if (duplicate) {
      duplicateRow(duplicate.closest(".movie-edit-track-row"));
      return;
    }
    var duplicateDisc = target.closest(".movie-edit-disc-duplicate");
    if (duplicateDisc) {
      var h = hooks();
      var discRow = duplicateDisc.closest("[data-disc-row]");
      var all = Array.prototype.slice.call(doc.querySelectorAll("#movieEditDiscRows [data-disc-row]"));
      var position = all.indexOf(discRow);
      if (h && position !== -1 && h.duplicateDisc(position)) {
        var fresh = doc.querySelectorAll("#movieEditDiscRows [data-disc-row]")[position + 1];
        var control = firstControl(fresh);
        if (control) { control.focus(); if (fresh.scrollIntoView) fresh.scrollIntoView({block: "nearest"}); }
      }
      return;
    }
    if (target.closest("#movieEditCopySpecs")) {
      var panel = doc.getElementById("movieEditCopySpecsPanel");
      toggleCopyPanel(panel ? panel.classList.contains("hidden") : true);
      return;
    }
    var pick = target.closest("[data-copy-specs-id]");
    if (pick) { copyFrom(pick.dataset.copySpecsId); return; }
  }

  // After the form's own handler added the row: move the focus into it, so
  // the next keystroke is the first value instead of five Shift+Tabs.
  function onAddClick(event) {
    var target = event.target;
    if (!target.closest || !target.closest("#movieEditForm")) return;
    var add = target.closest(".movie-edit-track-add");
    if (!add) return;
    root.setTimeout(function () {
      if (add.id === "movieEditDiscAdd") {
        var discs = doc.querySelectorAll("#movieEditDiscRows [data-disc-row]");
        var disc = firstControl(discs[discs.length - 1]);
        if (disc) disc.focus();
        return;
      }
      var editor = add.closest(".movie-edit-track-editor");
      if (editor) focusLastRow(editor);
    }, 0);
  }

  function start() {
    var f = form();
    if (!f) return;
    doc.addEventListener("click", function (event) {
      onClick(event);
      onAddClick(event);
    });
    doc.addEventListener("keydown", onKeydown);
    doc.addEventListener("focusin", function (event) {
      if (event.target.classList && event.target.classList.contains("movie-edit-track-quick")) languageIndex();
    });
    doc.addEventListener("input", function (event) {
      if (event.target.id === "movieEditCopySpecsSearch") renderCopyResults(event.target.value);
      if (event.target.classList && event.target.classList.contains("movie-edit-track-quick")) quickStatus(event.target, "");
    });
    doc.querySelectorAll('[data-detail-tab="movieEditSections"]').forEach(function (button) {
      button.addEventListener("click", function () {
        if (!onePage()) return;
        var panel = doc.getElementById(button.dataset.detailPanel);
        if (panel && panel.scrollIntoView) panel.scrollIntoView({block: "start"});
      });
    });
    var toggle = doc.getElementById("movieEditOnePageToggle");
    if (toggle) {
      toggle.addEventListener("change", function () {
        applyOnePage(toggle.checked);
        try { root.localStorage.setItem(ONE_PAGE_KEY, toggle.checked ? "1" : "0"); } catch (error) { /* private mode */ }
      });
    }
    applyOnePage(storedOnePage());
  }

  if (doc.readyState === "loading") doc.addEventListener("DOMContentLoaded", start);
  else start();
})(typeof window !== "undefined" ? window : globalThis);
