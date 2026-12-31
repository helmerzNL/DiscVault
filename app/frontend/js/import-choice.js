// What gets added from the add screen: the film, unless the person picks a box
// set, and a way in by hand when their release is not listed.
//
// The pure helpers are tested by running this file under node
// (tests/test_next_import_choice.py).
(function () {
  "use strict";

  const digits = (value) => String(value || "").replace(/\D/g, "").replace(/^0+/, "");

  // A box set is chosen beforehand only when it is what the person holds: the
  // scanned barcode is the set's own, or the search found nothing but the set.
  // A title search never chooses one, so the single film stays the default.
  function preselects(proposal, {barcode, hasFilm} = {}) {
    if (!proposal) return false;
    if (proposal.memberSource === "photo_recognition") return true;
    if (!digits(barcode)) return false;
    const evidence = proposal.boxSetEvidence || proposal.box_set_evidence || {};
    const matched = evidence.barcodeMatch ?? evidence.barcode_match;
    if (matched === true || matched === "true") return true;
    if (digits(proposal.barcode) === digits(barcode)) return true;
    return !hasFilm;
  }

  // The request for a release typed by hand. What a search had found about the
  // film only travels along while the title still says that film.
  function manualRequest(entry, found) {
    const sameFilm = Boolean(found.title)
      && entry.title.trim().toLowerCase() === String(found.title).trim().toLowerCase()
      && (!found.year || !entry.year || String(found.year) === entry.year.trim());
    const release = {};
    if (entry.format) release.format = entry.format;
    if (entry.edition.trim()) release.edition = entry.edition.trim();
    return {
      barcode: digits(entry.barcode) ? entry.barcode.replace(/\D/g, "") : "",
      title: entry.title.trim(),
      year: entry.year.trim(),
      format: entry.format,
      tmdbId: sameFilm ? found.tmdbId || "" : "",
      imdbId: sameFilm ? found.imdbId || "" : "",
      importMode: "movie",
      detectBoxSets: false,
      boxSetDeclined: true,
      releaseFallbackManual: true,
      releaseCandidate: Object.keys(release).length ? release : null
    };
  }

  const api = {preselects, manualRequest};
  if (typeof module !== "undefined" && module.exports) { module.exports = api; return; }
  window.DiscVaultImportChoice = api;

  const host = () => window.DiscVaultImportChoiceHost || null;
  const byId = (id) => document.getElementById(id);
  let found = {};
  let filled = "";

  // While the form is open, the one add button is its own.
  function open(state) {
    byId("importManualForm")?.classList.toggle("hidden", !state);
    byId("importManualFooter")?.classList.toggle("hidden", !state);
    byId("importLookupFooter")?.classList.toggle("hidden", state);
    byId("importManualToggle")?.setAttribute("aria-expanded", state ? "true" : "false");
  }

  api.reset = function () {
    found = {};
    filled = "";
    open(false);
    byId("importManualForm")?.reset();
    byId("importManual")?.classList.add("hidden");
  };

  // Offered after every search, filled with what the search knows. Typing in the
  // form is left alone until the search says something else.
  api.offer = function (next) {
    const panel = byId("importManual");
    if (!panel) return;
    panel.classList.remove("hidden");
    found = next;
    const stamp = JSON.stringify([next.title, next.year, next.barcode, next.format]);
    if (stamp === filled) return;
    filled = stamp;
    const source = byId("importFormatInput");
    const format = byId("importManualFormat");
    if (source && format) {
      format.replaceChildren(...Array.from(source.options, (option) => new Option(option.text, option.value)));
      format.value = next.format || "";
    }
    byId("importManualTitle").value = next.title || "";
    byId("importManualYear").value = next.year || "";
    byId("importManualBarcode").value = next.barcode || "";
  };

  document.addEventListener("click", (event) => {
    if (!event.target.closest || !event.target.closest("#importManualToggle")) return;
    const form = byId("importManualForm");
    open(form?.classList.contains("hidden"));
    if (!form?.classList.contains("hidden")) byId("importManualTitle")?.focus();
  });

  document.addEventListener("submit", (event) => {
    if (event.target?.id !== "importManualForm") return;
    event.preventDefault();
    const value = (id) => byId(id)?.value || "";
    const entry = {
      title: value("importManualTitle"),
      year: value("importManualYear"),
      format: value("importManualFormat"),
      edition: value("importManualEdition"),
      barcode: value("importManualBarcode")
    };
    if (!entry.title.trim()) {
      byId("importManualTitle")?.focus();
      return;
    }
    host()?.add(manualRequest(entry, found), byId("importManualSubmit"));
  });
})();
