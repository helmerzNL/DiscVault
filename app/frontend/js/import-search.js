// One search field on the add screen: a title, a barcode, or an IMDb or TMDB
// link. What is typed is put in the separate fields the search already reads,
// so scanning, photo recognition and the lookup itself stay as they were.
//
// The rules are in App-Guidance, adding-a-film-and-choosing-an-edition.md.
// The parser is tested by running this file under node
// (tests/test_next_import_search.py).
(function () {
  "use strict";

  function parse(text) {
    const out = {barcode: "", title: "", year: "", tmdbId: "", imdbId: "", unsupported: ""};
    const query = String(text || "").trim().replace(/\s+/g, " ");
    if (!query) return out;

    const imdb = /^(?:\S*imdb\.com\/\S*?)?\b(tt\d{7,9})\b\S*$/i.exec(query);
    if (imdb) return Object.assign(out, {imdbId: imdb[1].toLowerCase()});

    const tmdb = /^\S*themoviedb\.org\/(movie|tv)\/(\d+)\S*$/i.exec(query);
    if (tmdb) {
      // A series has its own numbering at TMDB: its id would name some film.
      return Object.assign(out, tmdb[1].toLowerCase() === "movie" ? {tmdbId: tmdb[2]} : {unsupported: "tmdbSeries"});
    }

    // A title of digits ("1917", "300") is short; a barcode is 8 or 12-14 long.
    const digits = query.replace(/[\s-]/g, "");
    if (/^\d+$/.test(digits) && (digits.length === 8 || (digits.length >= 12 && digits.length <= 14))) {
      return Object.assign(out, {barcode: digits});
    }

    // Only a year in brackets: "Blade Runner 2049" is a title.
    const dated = /^(.*\S) ?\(((?:18|19|20)\d\d)\)$/.exec(query);
    if (dated) return Object.assign(out, {title: dated[1].trim(), year: dated[2]});
    return Object.assign(out, {title: query});
  }

  // The text that stands for what the separate fields hold.
  function describe(fields) {
    if (fields.barcode) return fields.barcode;
    if (fields.title) return fields.title;
    if (fields.imdbId) return fields.imdbId;
    if (fields.tmdbId) return `themoviedb.org/movie/${fields.tmdbId}`;
    return "";
  }

  // Whether the typed text still says what the fields say.
  function matches(text, fields) {
    const parsed = parse(text);
    return ["barcode", "title", "tmdbId", "imdbId"].every((key) => parsed[key] === (fields[key] || ""));
  }

  const api = {parse, describe, matches};
  if (typeof module !== "undefined" && module.exports) { module.exports = api; return; }
  window.DiscVaultImportSearch = api;

  const IDS = {
    barcode: "importBarcodeInput",
    title: "importTitleInput",
    year: "importYearInput",
    tmdbId: "importTmdbIdInput",
    imdbId: "importImdbIdInput"
  };
  const byId = (id) => document.getElementById(id);
  let typedYear = "";

  function fields() {
    const out = {};
    Object.entries(IDS).forEach(([key, id]) => { out[key] = (byId(id)?.value || "").trim(); });
    return out;
  }

  function distribute(text) {
    const parsed = parse(text);
    Object.entries(IDS).forEach(([key, id]) => {
      const node = byId(id);
      if (!node) return;
      // A year typed by hand in the separate field stays.
      if (key === "year" && node.value && node.value !== typedYear) return;
      node.value = parsed[key];
    });
    typedYear = parsed.year;
    // The page checks a barcode against the library as it is typed.
    byId(IDS.barcode)?.dispatchEvent(new Event("input", {bubbles: true}));
    byId("importSearchSeriesHint")?.classList.toggle("hidden", parsed.unsupported !== "tmdbSeries");
  }

  // Called before a search: a scan or a photo fills the fields directly.
  api.reflect = function () {
    const node = byId("importSearchInput");
    if (!node) return;
    const now = fields();
    if (!matches(node.value, now)) node.value = describe(now);
  };

  api.reset = function () {
    typedYear = "";
    const node = byId("importSearchInput");
    if (node) node.value = "";
    byId("importSearchSeriesHint")?.classList.add("hidden");
  };

  document.addEventListener("input", (event) => {
    if (event.target && event.target.id === "importSearchInput") distribute(event.target.value);
  });
})();
