// "My copy": what the owner knows about the disc they are adding.
//
// Location, purchase date, price, shop and tags, filled in on the add screen
// instead of afterwards on the film. Everything is optional. The values are
// written through the same routes the film page uses, once the film exists.
// With "keep for the next one" on, location, date and shop stay for the next
// disc; a price belongs to one disc and is never carried over.
//
// The rules are in App-Guidance, adding-a-film-and-choosing-an-edition.md.
// The pure helpers are tested by running this file under node
// (tests/test_next_import_my_copy.py).
(function () {
  "use strict";

  const PRICE = /^\d{1,7}([.,]\d{1,2})?$/;

  function validPrice(value) {
    const text = String(value || "").trim();
    return !text || PRICE.test(text);
  }

  function tagNames(value) {
    const seen = new Set();
    return String(value || "").split(",")
      .map((name) => name.trim().replace(/\s+/g, " "))
      .filter((name) => {
        const key = name.toLowerCase();
        if (!name || seen.has(key)) return false;
        seen.add(key);
        return true;
      });
  }

  // The requests that store these values on a film, in order.
  function requests(movieId, values) {
    const base = `/api/next/movies/${encodeURIComponent(movieId)}`;
    const out = [];
    const purchase = {};
    if (values.date) purchase.purchaseDate = values.date;
    if (values.price) {
      purchase.purchasePrice = values.price;
      if (values.currency) purchase.purchasePriceCurrency = values.currency;
    }
    if (values.place) purchase.purchasePlace = values.place;
    if (Object.keys(purchase).length) out.push({url: `${base}/purchase`, method: "PUT", body: purchase});
    if (values.locationId) out.push({url: base, method: "PATCH", body: {locationId: values.locationId}});
    tagNames(values.tags).forEach((name) => out.push({url: `${base}/tags`, method: "POST", body: {name}}));
    return out;
  }

  // What stays in the fields after a film was saved.
  function carried(values, keep) {
    return keep
      ? {locationId: values.locationId, date: values.date, place: values.place, price: "", tags: ""}
      : {locationId: "", date: "", place: "", price: "", tags: ""};
  }

  const api = {validPrice, tagNames, requests, carried};
  if (typeof module !== "undefined" && module.exports) { module.exports = api; return; }
  window.DiscVaultImportCopy = api;

  const host = () => window.DiscVaultImportCopyHost || null;
  const byId = (id) => document.getElementById(id);
  const FIELDS = {
    locationId: "importCopyLocation",
    date: "importCopyDate",
    price: "importCopyPrice",
    currency: "importCopyCurrency",
    place: "importCopyPlace",
    tags: "importCopyTags"
  };

  function read() {
    const values = {};
    Object.entries(FIELDS).forEach(([key, id]) => { values[key] = (byId(id)?.value || "").trim(); });
    values.place = values.place.replace(/\s+/g, " ");
    return values;
  }

  function write(values) {
    Object.entries(values).forEach(([key, value]) => {
      const node = byId(FIELDS[key]);
      if (node) node.value = value || "";
    });
  }

  function status(text, bad) {
    const node = byId("importCopyStatus");
    if (!node) return;
    node.textContent = text || "";
    node.classList.toggle("bad", !!bad);
  }

  const available = () => !!(byId("importCopy") && host() && host().canEdit());

  function fillOptions(list, names) {
    if (!list) return;
    list.replaceChildren(...names.map((name) => {
      const option = document.createElement("option");
      option.value = name;
      return option;
    }));
  }

  // Locations, shops, currency and tags, each on its own: one that fails
  // leaves a field that still takes what is typed.
  async function prepare() {
    const panel = byId("importCopy");
    if (!panel || !host()) return;
    panel.classList.toggle("hidden", !host().canEdit());
    if (!host().canEdit()) return;
    await host().fillLocations(byId(FIELDS.locationId));
    const currency = byId(FIELDS.currency);
    if (currency && !currency.value) {
      let remembered = "";
      try { remembered = localStorage.getItem("dv_purchase_currency") || ""; } catch (error) { /* private mode */ }
      host().fillCurrency(remembered || host().preferredCurrency(), FIELDS.currency);
    }
    try {
      const places = await window.DiscVaultPurchase.loadPlaces(true);
      fillOptions(byId("importCopyPlaceList"), places.map((place) => place.name));
    } catch (error) { /* the field still takes free text */ }
    try {
      const payload = await host().api("/api/next/tags");
      fillOptions(byId("importCopyTagList"), (payload.tags || []).map((tag) => tag.name));
    } catch (error) { /* the field still takes free text */ }
  }

  // Said before anything is added, so a typo does not cost the values.
  function check() {
    if (!available() || validPrice(read().price)) return true;
    status(host().t("importCopy.badPrice", "Enter the price as a number, for example 12.99."), true);
    byId(FIELDS.price)?.focus();
    return false;
  }

  // Stores the values on the film that was just added. False means something
  // was not saved; the values then stay in the fields.
  async function apply(movieId) {
    if (!available() || !movieId) return true;
    const values = read();
    const failed = [];
    for (const call of requests(movieId, values)) {
      try {
        await host().api(call.url, {
          method: call.method,
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify(call.body)
        });
      } catch (error) {
        failed.push(error.message || String(error));
      }
    }
    if (failed.length) {
      status(`${host().t("importCopy.failed", "The film was added, but not all details of your copy were saved. Add them on the film page.")} ${failed[0]}`, true);
      return false;
    }
    if (values.price && values.currency) {
      try { localStorage.setItem("dv_purchase_currency", values.currency); } catch (error) { /* private mode */ }
    }
    write(carried(values, !!byId("importCopyKeep")?.checked));
    status("");
    return true;
  }

  api.prepare = prepare;
  api.check = check;
  api.apply = apply;
})();
