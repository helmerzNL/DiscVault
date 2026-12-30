// What was paid for a disc, when and where -- and what that adds up to.
//
// The page (next_views_ui.py) owns the form and the save; this file owns the
// three things that are about purchases only:
//
//   1. the shop field, whose suggestions are the user's own list with the shop
//      used last on top;
//   2. the "manage shops" panel, where a shop is renamed (on every film at
//      once) or removed;
//   3. the "Spending" block on the Statistics page.
//
// The pure helpers are exported on `DiscVaultPurchase` and tested by running
// this file under node (tests/test_next_movie_purchase.py).
(function () {
  "use strict";

  // "2026-03" + 1 -> "2026-04". Months with nothing bought are part of the
  // answer to "what did I spend per month", so the series has no holes.
  function fillPeriods(periods, groupBy) {
    const known = new Map((periods || []).map((entry) => [String(entry.period), entry]));
    const keys = Array.from(known.keys()).sort();
    if (!keys.length) return [];
    const out = [];
    const blank = (period) => ({period, count: 0, pricedCount: 0, byCurrency: {}});
    if (groupBy === "year") {
      for (let year = Number(keys[0]); year <= Number(keys[keys.length - 1]); year += 1) {
        out.push(known.get(String(year)) || blank(String(year)));
      }
      return out;
    }
    let [year, month] = keys[0].split("-").map(Number);
    const last = keys[keys.length - 1];
    for (let guard = 0; guard < 2400; guard += 1) {
      const key = `${year}-${String(month).padStart(2, "0")}`;
      out.push(known.get(key) || blank(key));
      if (key >= last) break;
      month += 1;
      if (month > 12) { month = 1; year += 1; }
    }
    return out;
  }

  // One number in the display currency. `convert(amount, from, to)` returns
  // null when it has no rate; such an amount is left out and reported, never
  // guessed. An amount with no currency is taken at face value: it is what the
  // user typed, and an import that never recorded a unit is nearly always in
  // the collector's own currency.
  function totalIn(byCurrency, display, convert) {
    let total = 0;
    let skipped = 0;
    const left = {};
    Object.entries(byCurrency || {}).forEach(([code, amount]) => {
      const numeric = Number(amount);
      if (!Number.isFinite(numeric)) return;
      if (!code || code === display) { total += numeric; return; }
      const converted = convert(numeric, code, display);
      if (converted === null || converted === undefined || !Number.isFinite(converted)) {
        skipped += 1;
        left[code] = (left[code] || 0) + numeric;
        return;
      }
      total += converted;
    });
    return {total, skipped, left};
  }

  function mergeCurrencies(entries) {
    const out = {};
    (entries || []).forEach((entry) => {
      Object.entries(entry.byCurrency || {}).forEach(([code, amount]) => {
        out[code] = (out[code] || 0) + Number(amount || 0);
      });
    });
    return out;
  }

  const api = {fillPeriods, totalIn, mergeCurrencies};
  if (typeof module !== "undefined" && module.exports) { module.exports = api; return; }
  window.DiscVaultPurchase = api;

  const host = () => window.DiscVaultPurchaseHost || null;
  const t = (key, fallback) => (host() ? host().t(key, fallback) : fallback);
  const esc = (value) => String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => (
    {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch]
  ));
  const byId = (id) => document.getElementById(id);

  let places = [];
  let placesLoaded = false;
  const spending = {groupBy: "month", data: {}};
  try {
    if (localStorage.getItem("dv_stats_spending_group") === "year") spending.groupBy = "year";
  } catch (error) { /* private mode */ }

  // --- the shop list -------------------------------------------------------

  function renderPlaceOptions() {
    const list = byId("movieEditPurchasePlaceList");
    if (list) list.innerHTML = places.map((place) => `<option value="${esc(place.name)}"></option>`).join("");
    const toggle = byId("movieEditPurchasePlacesToggle");
    if (toggle) toggle.classList.toggle("hidden", !places.length);
    renderManagePanel();
  }

  function setPlaces(next) {
    places = Array.isArray(next) ? next : [];
    placesLoaded = true;
    renderPlaceOptions();
  }

  async function loadPlaces(force) {
    if (placesLoaded && !force) return places;
    try {
      const payload = await host().api("/api/next/purchase-places");
      setPlaces(payload.places);
    } catch (error) { /* the field still takes free text */ }
    return places;
  }

  function manageStatus(text, bad) {
    const node = byId("movieEditPurchasePlacesStatus");
    if (!node) return;
    node.textContent = text || "";
    node.classList.toggle("bad", !!bad);
  }

  function filmCount(count) {
    return Number(count) === 1
      ? t("purchase.placeFilmsOne", "1 film")
      : t("purchase.placeFilms", "{count} films").replace("{count}", count || 0);
  }

  // The currency typed last is the one the next purchase most likely uses.
  function rememberedCurrency() {
    try { return localStorage.getItem("dv_purchase_currency") || ""; } catch (error) { return ""; }
  }

  function renderManagePanel() {
    const body = byId("movieEditPurchasePlacesRows");
    if (!body) return;
    body.innerHTML = places.map((place) => `
      <div class="movie-edit-purchase-place-row" data-place-id="${esc(place.id)}">
        <input type="text" maxlength="120" value="${esc(place.name)}" aria-label="${esc(t("purchase.placeName", "Shop name"))}">
        <small>${esc(filmCount(place.movieCount))}</small>
        <button type="button" class="ghost-button" data-place-action="rename">${esc(t("purchase.placeRename", "Rename"))}</button>
        <button type="button" class="ghost-button" data-place-action="delete">${esc(t("purchase.placeDelete", "Remove"))}</button>
      </div>`).join("");
  }

  async function renamePlace(row) {
    const id = row.dataset.placeId;
    const input = row.querySelector("input");
    const name = (input.value || "").trim();
    const current = places.find((place) => place.id === id);
    if (!name || !current || name === current.name) return;
    try {
      const payload = await host().api(`/api/next/purchase-places/${encodeURIComponent(id)}`, {
        method: "PATCH",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({name})
      });
      // The film being edited may carry this shop: keep its field in step, or
      // the next save would bring the old name back as a new shop.
      const field = byId("movieEditPurchasePlace");
      if (field && field.value.trim() === current.name) field.value = name;
      setPlaces(payload.places);
      manageStatus(payload.merged
        ? t("purchase.placeMerged", "Merged with the existing shop of that name.")
        : t("purchase.placeRenamed", "Renamed on every film."));
      spending.data = {};
      host().purchaseChanged();
    } catch (error) {
      manageStatus(error.message || String(error), true);
    }
  }

  async function deletePlace(row) {
    const id = row.dataset.placeId;
    const current = places.find((place) => place.id === id);
    if (!current) return;
    // Removing a shop that films still carry is asked twice; an unused one is not.
    if (current.movieCount && row.dataset.confirm !== "1") {
      row.dataset.confirm = "1";
      manageStatus(t("purchase.placeDeleteConfirm", "{films} will lose this shop. Press Remove again to confirm.")
        .replace("{films}", filmCount(current.movieCount)), true);
      return;
    }
    try {
      const payload = await host().api(`/api/next/purchase-places/${encodeURIComponent(id)}`, {method: "DELETE"});
      const field = byId("movieEditPurchasePlace");
      if (field && field.value.trim() === current.name) field.value = "";
      setPlaces(payload.places);
      manageStatus(t("purchase.placeDeleted", "Removed."));
      spending.data = {};
      host().purchaseChanged();
    } catch (error) {
      manageStatus(error.message || String(error), true);
    }
  }

  // --- the edit form -------------------------------------------------------

  let filled = {date: "", price: "", currency: "", place: ""};

  function formValues() {
    const price = (byId("movieEditPurchasePrice")?.value || "").trim();
    return {
      date: byId("movieEditPurchaseDate")?.value || "",
      price,
      // A currency with no amount is noise; it is only sent with a price.
      currency: price ? (byId("movieEditPurchaseCurrency")?.value || "") : "",
      place: (byId("movieEditPurchasePlace")?.value || "").trim().replace(/\s+/g, " ")
    };
  }

  function fill(detail) {
    const purchase = (detail && detail.purchase) || {};
    const available = !!(detail && detail.purchase);
    document.querySelectorAll("[data-purchase-field]").forEach((node) => node.classList.toggle("hidden", !available));
    const price = purchase.price == null ? "" : String(purchase.price);
    filled = {
      date: purchase.date ? String(purchase.date).slice(0, 10) : "",
      price,
      currency: price ? (purchase.currency || "") : "",
      place: (purchase.place && purchase.place.name) || ""
    };
    const set = (id, value) => {
      const input = byId(id);
      if (input && document.activeElement !== input) input.value = value;
    };
    set("movieEditPurchaseDate", filled.date);
    set("movieEditPurchasePrice", filled.price);
    set("movieEditPurchasePlace", filled.place);
    // No price yet: offer the user's own currency rather than "not set", so
    // typing an amount is enough.
    host().fillCurrency(
      price ? purchase.currency : (purchase.currency || rememberedCurrency() || host().preferredCurrency()),
      "movieEditPurchaseCurrency"
    );
    manageStatus("");
    byId("movieEditPurchasePlacesPanel")?.classList.add("hidden");
    if (available) loadPlaces(false);
  }

  // Sends only when something changed, so a save of an unrelated field does
  // not move a shop to the top of the list.
  async function save(movieId) {
    if (!byId("movieEditPurchaseDate") || byId("movieEditPurchaseDate").closest(".hidden[data-purchase-field]")) return false;
    const now = formValues();
    const body = {};
    if (now.date !== filled.date) body.purchaseDate = now.date;
    if (now.price !== filled.price) body.purchasePrice = now.price;
    if (now.currency !== filled.currency) body.purchasePriceCurrency = now.currency;
    if (now.place !== filled.place) body.purchasePlace = now.place;
    if (!Object.keys(body).length) return false;
    const payload = await host().api(`/api/next/movies/${encodeURIComponent(movieId)}/purchase`, {
      method: "PUT",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body)
    });
    setPlaces(payload.places);
    if (now.currency) {
      try { localStorage.setItem("dv_purchase_currency", now.currency); } catch (error) { /* private mode */ }
    }
    spending.data = {};
    return true;
  }

  // --- statistics ----------------------------------------------------------

  function periodLabel(period, groupBy) {
    if (groupBy === "year") return period;
    const [year, month] = period.split("-").map(Number);
    try {
      return new Intl.DateTimeFormat(document.documentElement.lang || undefined, {month: "short", year: "numeric"})
        .format(new Date(year, month - 1, 1));
    } catch (error) {
      return period;
    }
  }

  function drawSpending(data) {
    const groupBy = spending.groupBy;
    const section = byId("statsSpendingSection");
    const empty = byId("statsSpendingEmpty");
    const wrap = byId("statsSpendingChartWrap");
    const summary = byId("statsSpendingSummary");
    const tableWrap = byId("statsSpendingTableWrap");
    if (!section) return;
    section.querySelectorAll("[data-spending-group]").forEach((button) => {
      const active = button.dataset.spendingGroup === groupBy;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
    const periods = fillPeriods(data.periods, groupBy);
    const undated = data.undated || {};
    if (!periods.length && !undated.pricedCount) {
      wrap.classList.add("hidden");
      tableWrap.classList.add("hidden");
      summary.innerHTML = "";
      empty.classList.remove("hidden");
      empty.textContent = t("stats.spendingEmpty", "No purchases recorded yet. Enter a purchase date and price when you edit a film, and your spending per month and per year appears here.");
      return;
    }
    empty.classList.add("hidden");
    const h = host();
    const display = h.preferredCurrency() || Object.keys(mergeCurrencies(periods)).find(Boolean) || "EUR";
    const convert = (amount, from, to) => h.convert(amount, from, to);
    const leftOut = {};
    const keepLeft = (sum) => Object.entries(sum.left).forEach(([code, amount]) => {
      leftOut[code] = (leftOut[code] || 0) + amount;
    });
    const rows = periods.map((entry) => {
      const sum = totalIn(entry.byCurrency, display, convert);
      keepLeft(sum);
      return {period: entry.period, count: entry.count, priced: entry.pricedCount, total: sum.total};
    });
    const money = (value) => h.formatPrice(value, display);

    // Bars, most recent 36 periods: a longer history stays in the table.
    const firstDrawn = rows.findIndex((row) => row.priced > 0);
    const shown = (firstDrawn < 0 ? [] : rows.slice(firstDrawn)).slice(-36);
    const width = 640; const height = 220;
    const pad = {left: 8, right: 8, top: 10, bottom: 8};
    const max = Math.max(1, ...shown.map((row) => row.total));
    const slot = (width - pad.left - pad.right) / Math.max(shown.length, 1);
    const bars = shown.map((row, index) => {
      const barHeight = (row.total / max) * (height - pad.top - pad.bottom);
      const x = pad.left + index * slot + slot * 0.15;
      const y = height - pad.bottom - barHeight;
      return `<rect x="${x.toFixed(2)}" y="${y.toFixed(2)}" width="${(slot * 0.7).toFixed(2)}" height="${Math.max(barHeight, row.total ? 1.5 : 0).toFixed(2)}" rx="2" fill="var(--accent)"><title>${esc(periodLabel(row.period, groupBy))}: ${esc(money(row.total))}</title></rect>`;
    }).join("");
    wrap.classList.toggle("hidden", !shown.length);
    byId("statsSpendingChart").innerHTML = `<line x1="${pad.left}" y1="${height - pad.bottom}" x2="${width - pad.right}" y2="${height - pad.bottom}" stroke="var(--line)" stroke-width="1" />${bars}`;
    byId("statsSpendingRangeStart").textContent = shown.length ? periodLabel(shown[0].period, groupBy) : "";
    byId("statsSpendingRangeEnd").textContent = shown.length ? periodLabel(shown[shown.length - 1].period, groupBy) : "";

    const grand = rows.reduce((sum, row) => sum + row.total, 0);
    const priced = rows.reduce((sum, row) => sum + row.priced, 0);
    // The average runs from the first period with a price in it: years of
    // dated films without a price are not months in which nothing was spent.
    const firstPriced = rows.findIndex((row) => row.priced > 0);
    const span = firstPriced < 0 ? 0 : rows.length - firstPriced;
    const undatedSum = totalIn(undated.byCurrency, display, convert);
    keepLeft(undatedSum);
    const tile = (label, value) => `<div class="stats-price-pill"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`;
    const tiles = [
      tile(t("stats.spendingTotal", "Total spent"), money(grand + undatedSum.total)),
      tile(groupBy === "year" ? t("stats.spendingAveragePerYear", "Average per year") : t("stats.spendingAveragePerMonth", "Average per month"),
        span ? money(grand / span) : "—"),
      tile(t("stats.spendingAveragePerFilm", "Average per film"), priced ? money(grand / priced) : "—")
    ];
    const notes = [];
    if (undated.pricedCount) {
      notes.push(t("stats.spendingUndated", "Prices without a purchase date: {count} ({amount}). They count towards the total only.")
        .replace("{count}", undated.pricedCount).replace("{amount}", money(undatedSum.total)));
    }
    if (Object.keys(leftOut).length) {
      // Named, not just mentioned: an amount that is left out of a total is
      // only harmless when the reader can see how much it is.
      notes.push(t("stats.spendingSkipped", "No exchange rate, so not in these totals: {amounts}.")
        .replace("{amounts}", Object.entries(leftOut).map(([code, amount]) => h.formatPrice(amount, code)).join(", ")));
    }
    const shops = (data.places || [])
      .map((place) => ({name: place.place, count: place.count, total: totalIn(place.byCurrency, display, convert).total}))
      .filter((place) => place.name)
      .sort((a, b) => b.total - a.total || b.count - a.count)
      .slice(0, 8);
    const shopHtml = shops.length
      ? `<table class="stats-price-table stats-spending-shops"><thead><tr><th>${esc(t("stats.spendingShop", "Shop"))}</th><th>${esc(t("stats.spendingFilms", "Films"))}</th><th>${esc(t("stats.spendingAmount", "Spent"))}</th></tr></thead><tbody>${
        shops.map((shop) => `<tr><td>${esc(shop.name)}</td><td>${esc(shop.count)}</td><td>${esc(money(shop.total))}</td></tr>`).join("")
      }</tbody></table>`
      : "";
    summary.innerHTML = tiles.join("") + notes.map((note) => `<p class="stats-spending-note">${esc(note)}</p>`).join("");
    byId("statsSpendingTableBody").innerHTML = rows.slice().reverse()
      .filter((row) => row.count || row.total)
      .map((row) => `<tr><td>${esc(periodLabel(row.period, groupBy))}</td><td>${esc(row.count)}</td><td>${esc(row.priced ? money(row.total) : "—")}</td></tr>`)
      .join("");
    byId("statsSpendingShops").innerHTML = shopHtml;
    tableWrap.classList.remove("hidden");
  }

  async function renderSpending() {
    if (!byId("statsSpendingSection") || !host()) return;
    const groupBy = spending.groupBy;
    if (!spending.data[groupBy]) {
      try {
        spending.data[groupBy] = await host().api(`/api/next/stats/purchases?groupBy=${groupBy}`);
      } catch (error) {
        return;
      }
    }
    if (groupBy === spending.groupBy) drawSpending(spending.data[groupBy]);
  }

  api.fill = fill;
  api.save = save;
  api.renderSpending = renderSpending;
  api.loadPlaces = loadPlaces;

  document.addEventListener("click", (event) => {
    const group = event.target.closest("[data-spending-group]");
    if (group) {
      spending.groupBy = group.dataset.spendingGroup === "year" ? "year" : "month";
      try { localStorage.setItem("dv_stats_spending_group", spending.groupBy); } catch (error) { /* private mode */ }
      renderSpending();
      return;
    }
    if (event.target.closest("#movieEditPurchasePlacesToggle")) {
      const panel = byId("movieEditPurchasePlacesPanel");
      panel.classList.toggle("hidden");
      manageStatus("");
      if (!panel.classList.contains("hidden")) loadPlaces(true);
      return;
    }
    const action = event.target.closest("[data-place-action]");
    if (action) {
      const row = action.closest(".movie-edit-purchase-place-row");
      if (action.dataset.placeAction === "rename") renamePlace(row);
      else deletePlace(row);
    }
  });
  // Enter in a shop's name renames it; it must not submit the film.
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const row = event.target.closest && event.target.closest(".movie-edit-purchase-place-row");
    if (!row || event.target.tagName !== "INPUT") return;
    event.preventDefault();
    renamePlace(row);
  });
})();
