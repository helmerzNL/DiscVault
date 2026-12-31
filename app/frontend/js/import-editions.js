// The editions of a film, with their covers, under the search on the add screen.
//
// Picking one makes "Add title" add that release: its format, edition and
// tracks, and the link to it in the catalogue. Nothing picked leaves the search
// as it was. A barcode names a pressing by itself, so no list is shown for one.
//
// The pure helpers are tested by running this file under node
// (tests/test_next_import_editions.py).
(function () {
  "use strict";

  // What the list is asked for, or "" when there is nothing to ask.
  function query(search) {
    const {barcode, title, year, tmdbId} = search || {};
    if (barcode || (!title && !tmdbId)) return "";
    const params = new URLSearchParams();
    if (tmdbId) params.set("tmdbId", tmdbId);
    else {
      params.set("title", title);
      if (/^\d{4}$/.test(year || "")) params.set("year", year);
    }
    return params.toString();
  }

  // "1995 · 4K UHD · Steelbook · NL · 2 discs"
  function summary(edition, discsLabel) {
    return [
      edition.year,
      edition.format,
      edition.edition,
      edition.countryCode,
      edition.discCount > 1 ? discsLabel.replace("{count}", edition.discCount) : ""
    ].filter(Boolean).join(" · ");
  }

  const api = {query, summary};
  if (typeof module !== "undefined" && module.exports) { module.exports = api; return; }
  window.DiscVaultImportEditions = api;

  const host = () => window.DiscVaultImportEditionsHost || null;
  const byId = (id) => document.getElementById(id);
  let chosen = "";
  let generation = 0;

  function mark() {
    document.querySelectorAll("[data-edition-id]").forEach((button) => {
      button.setAttribute("aria-pressed", button.dataset.editionId === chosen ? "true" : "false");
    });
  }

  function card(edition) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "import-edition";
    button.dataset.editionId = edition.releaseId;
    button.setAttribute("aria-pressed", "false");
    let cover;
    if (edition.posterUrl) {
      cover = document.createElement("img");
      cover.src = edition.posterUrl;
      cover.alt = "";
      cover.loading = "lazy";
    } else {
      cover = document.createElement("span");
      cover.className = "import-edition-nocover";
      cover.textContent = edition.format || "";
    }
    const name = document.createElement("strong");
    name.textContent = edition.releaseTitle || edition.canonicalTitle;
    const facts = document.createElement("small");
    facts.textContent = summary(edition, host().t("importEditions.discs", "{count} discs"));
    button.append(cover, name, facts);
    return button;
  }

  function draw(editions) {
    const panel = byId("importEditions");
    const list = byId("importEditionsList");
    if (!panel || !list) return;
    list.replaceChildren(...editions.map(card));
    panel.classList.toggle("hidden", !editions.length);
    mark();
  }

  api.reset = function () {
    generation += 1;
    chosen = "";
    draw([]);
  };

  api.selected = () => chosen;

  api.clear = function () {
    chosen = "";
    mark();
  };

  api.search = async function (search) {
    api.reset();
    const params = query(search);
    if (!params || !host()) return;
    const mine = generation;
    const url = `/api/next/import/editions?${params}`;
    try {
      let payload = await host().api(url);
      if (mine !== generation) return;
      draw(payload.editions || []);
      // Covers queued just now arrive a moment later; ask once more for them.
      if ((payload.editions || []).some((edition) => edition.posterStatus === "pending")) {
        await new Promise((resolve) => setTimeout(resolve, 4000));
        if (mine !== generation) return;
        payload = await host().api(url);
        if (mine === generation) draw(payload.editions || []);
      }
    } catch (error) { /* the search itself still works without the list */ }
  };

  document.addEventListener("click", (event) => {
    const button = event.target.closest && event.target.closest("[data-edition-id]");
    if (!button) return;
    // A second press lets go again.
    chosen = chosen === button.dataset.editionId ? "" : button.dataset.editionId;
    mark();
    if (chosen) host()?.picked?.();
  });
})();
