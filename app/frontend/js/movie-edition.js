// "Choose another edition" on a film page: the releases of the same film with
// their covers, then per field what picking one would change.
//
// The pure helpers are tested by running this file under node
// (tests/test_next_change_edition.py).
(function () {
  "use strict";

  const LABELS = {
    cover: ["movieEdition.cover", "Cover"],
    format: ["movieDetail.format", "Format"],
    edition: ["movieDetail.edition", "Edition"],
    releaseTitle: ["movieDetail.releaseTitle", "Release title"],
    country: ["movieDetail.country", "Country"],
    language: ["movieDetail.language", "Language"],
    releaseDate: ["movieDetail.releaseDate", "Release date"],
    runtimeMinutes: ["movieDetail.runtime", "Runtime"],
    discRegions: ["movieDetail.regions", "Regions"],
    audioTracks: ["movieDetail.audio", "Audio"],
    subtitles: ["movieDetail.subtitles", "Subtitles"],
    packaging: ["movieDetail.packaging", "Packaging"],
    finishes: ["movieDetail.finishes", "Finish"]
  };

  // The fields that are ticked when the preview opens: everything not locked.
  function ticked(changes) {
    return (changes || []).filter((change) => !change.locked).map((change) => change.key);
  }

  const api = {LABELS, ticked};
  if (typeof module !== "undefined" && module.exports) { module.exports = api; return; }
  window.DiscVaultMovieEdition = api;

  const host = () => window.DiscVaultMovieEditionHost || null;
  const byId = (id) => document.getElementById(id);
  let movieId = "";
  let generation = 0;

  const t = (key, fallback) => host().t(key, fallback);
  const url = (suffix) => `/api/next/movies/${encodeURIComponent(movieId)}/editions${suffix || ""}`;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function button(className, text, onClick) {
    const node = el("button", className, text);
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
  }

  function close() {
    generation += 1;
    const panel = byId("movieEditionPanel");
    if (!panel) return;
    panel.classList.add("hidden");
    panel.replaceChildren();
  }

  function frame(...content) {
    const panel = byId("movieEditionPanel");
    const head = el("div", "detail-card-head");
    const title = el("div");
    title.append(
      el("h3", "", t("movieEdition.title", "Choose another edition")),
      el("p", "", t("movieEdition.help", "Pick the one you have. You see what changes before anything is saved."))
    );
    head.append(title, button("secondary-button", t("common.close", "Close"), close));
    panel.replaceChildren(head, ...content);
    panel.classList.remove("hidden");
  }

  function note(text) {
    return el("p", "import-source-meta", text);
  }

  function cover(source, format) {
    if (!source) return el("span", "import-edition-nocover", format || "");
    const image = el("img");
    image.src = source;
    image.alt = "";
    image.loading = "lazy";
    return image;
  }

  function card(edition, current) {
    const node = button("import-edition", "", () => preview(edition));
    node.dataset.releaseId = edition.releaseId;
    const facts = [
      edition.year,
      edition.format,
      edition.edition,
      edition.countryCode,
      edition.discCount > 1
        ? t("importEditions.discs", "{count} discs").replace("{count}", edition.discCount) : ""
    ].filter(Boolean).join(" · ");
    node.append(
      cover(edition.posterUrl, edition.format),
      el("strong", "", edition.releaseTitle || edition.canonicalTitle),
      el("small", "", facts)
    );
    if (edition.releaseId === current) node.append(el("span", "tag", t("movieEdition.current", "Current")));
    return node;
  }

  function footer(extra) {
    const row = el("div", "release-fallback-actions");
    if (extra) row.append(...[].concat(extra));
    else if (host().canAdd()) row.append(addButton("", t("movieEdition.addCopy", "Add another edition")));
    if (host().canPropose()) {
      row.append(button("secondary-button", t("movieEdition.notListed", "My edition is not listed"), () => {
        close();
        host().propose();
      }));
    }
    return row;
  }

  // A second record for the same film: without a release the list opens on the
  // new one, so its edition can be picked right away.
  function addButton(releaseId, text) {
    const node = button("secondary-button", text, async () => {
      const mine = generation;
      node.disabled = true;
      try {
        const payload = await host().api(`/api/next/movies/${encodeURIComponent(movieId)}/copy`, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({releaseId})
        });
        if (mine !== generation) return;
        close();
        await host().opened(payload.movieId);
        host().message(t("movieEdition.added", "Another edition added."), "good");
        if (!releaseId) open();
      } catch (error) {
        node.disabled = false;
        host().message(error.message || String(error), "bad");
      }
    });
    return node;
  }

  function list(payload) {
    const editions = payload.editions || [];
    if (!editions.length) {
      frame(note(t("movieEdition.none", "No editions of this film in the catalogue.")), footer());
      return;
    }
    const grid = el("div", "import-editions-list");
    grid.append(...editions.map((edition) => card(edition, payload.current)));
    frame(grid, footer());
  }

  async function open() {
    const mine = ++generation;
    try {
      let payload = await host().api(url());
      if (mine !== generation) return;
      list(payload);
      // Covers queued just now arrive a moment later; ask once more for them.
      if ((payload.editions || []).some((edition) => edition.posterStatus === "pending")) {
        await new Promise((resolve) => setTimeout(resolve, 4000));
        if (mine !== generation) return;
        payload = await host().api(url());
        if (mine === generation) list(payload);
      }
    } catch (error) {
      if (mine === generation) host().message(error.message || String(error), "bad");
    }
  }

  function value(key, content) {
    if (key === "cover") return cover(content, "");
    return el("span", "", host().format(key, content) || "-");
  }

  function row(change) {
    const label = el("label", "movie-edition-change");
    const box = el("input");
    box.type = "checkbox";
    box.value = change.key;
    box.checked = !change.locked;
    const name = el("strong", "", t(...LABELS[change.key]));
    if (change.locked) name.append(" ", el("span", "tag", t("movieDetail.locked", "Locked")));
    const now = el("span", "movie-edition-now");
    now.append(el("small", "", t("movieEdition.now", "Now")), value(change.key, change.current));
    const next = el("span", "movie-edition-new");
    next.append(el("small", "", t("movieEdition.new", "New")), value(change.key, change.new));
    label.append(box, name, now, next);
    return label;
  }

  async function preview(edition) {
    const mine = ++generation;
    try {
      const payload = await host().api(url(`/${encodeURIComponent(edition.releaseId)}`));
      if (mine !== generation) return;
      const changes = payload.changes || [];
      const rows = el("div", "movie-edition-changes");
      rows.append(...changes.map(row));
      const apply = button("primary-button", t("movieEdition.apply", "Use this edition"), () => {
        const fields = Array.from(rows.querySelectorAll("input:checked"), (box) => box.value);
        apply.disabled = true;
        save(edition, fields, apply);
      });
      const actions = footer(host().canAdd()
        ? [addButton(edition.releaseId, t("movieEdition.addThis", "Add as an extra edition")), apply]
        : apply);
      actions.prepend(button("secondary-button", t("movieEdition.back", "Back"), open));
      frame(
        el("h4", "", edition.releaseTitle || edition.canonicalTitle),
        changes.length ? rows : note(t("movieEdition.noChanges", "Nothing to change. The film is linked to this edition when you confirm.")),
        ...(payload.heldByDiscs ? [note(t("movieEdition.byDisc", "Audio and subtitles are stored per disc and stay as they are."))] : []),
        actions
      );
    } catch (error) {
      if (mine === generation) host().message(error.message || String(error), "bad");
    }
  }

  async function save(edition, fields, apply) {
    const mine = generation;
    try {
      const payload = await host().api(url(`/${encodeURIComponent(edition.releaseId)}`), {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({fields})
      });
      if (mine !== generation) return;
      close();
      host().applied(payload.detail);
      host().message(t("movieEdition.applied", "Edition chosen."), "good");
    } catch (error) {
      apply.disabled = false;
      host().message(error.message || String(error), "bad");
    }
  }

  // Called on every render of a film page: an open panel survives a re-render of
  // the same film and goes away for another one.
  api.show = function (id) {
    if (String(id || "") === movieId) return;
    movieId = String(id || "");
    close();
  };

  document.addEventListener("click", (event) => {
    if (!event.target.closest || !event.target.closest("#movieEditionButton")) return;
    if (movieId && host()) open();
  });
})();
