// Ordered wishes: the order dialog, what the card says, and "arrived".
//
// "Arrived" opens the add screen with the wish and the order filled in, so the
// disc is added like any other; the wish is marked acquired once it is saved.
// The rules are in App-Guidance, adding-a-film-and-choosing-an-edition.md §4.
// The pure helpers are tested by running this file under node
// (tests/test_next_wishlist_order.py).
(function () {
  "use strict";

  // Open orders first by expected date; the ones without a date last.
  function sorted(items) {
    const key = (item) => item.order?.expectedDate || "9999-12-31";
    return [...items].sort((a, b) => key(a).localeCompare(key(b)));
  }

  function isOrdered(item) {
    return !!item && !!item.order && !item.acquiredAt;
  }

  // What the add screen is filled with when an ordered disc arrives.
  function arrival(item, today) {
    const order = item.order || {};
    return {
      // Only a year in brackets is read as a year by the search field.
      search: item.barcode || (item.year ? `${item.title} (${item.year})` : item.title),
      copy: {
        date: today,
        price: order.price === null || order.price === undefined ? "" : String(order.price),
        currency: order.currency || "",
        place: order.shop || ""
      }
    };
  }

  function summary(order, format) {
    if (!order) return "";
    const price = order.price === null || order.price === undefined ? "" : format.price(order.price, order.currency);
    const expected = order.expectedDate ? `${format.expected} ${format.date(order.expectedDate)}` : "";
    return [order.shop, price, expected].filter(Boolean).join(" / ");
  }

  const api = {sorted, isOrdered, arrival, summary};
  if (typeof module !== "undefined" && module.exports) { module.exports = api; return; }
  window.DiscVaultWishOrder = api;

  const host = () => window.DiscVaultWishOrderHost || null;
  const byId = (id) => document.getElementById(id);
  let waiting = null;

  function localToday() {
    const now = new Date();
    return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  }

  async function send(id, body) {
    await host().api(`/api/next/lists/wishlist/${encodeURIComponent(id)}/order`, {
      method: "PUT",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body)
    });
    await host().reload();
  }

  function field(label, type, value) {
    const wrap = document.createElement("label");
    wrap.className = "lists-modal-field";
    const text = document.createElement("span");
    text.textContent = label;
    const input = document.createElement("input");
    input.type = type;
    input.value = value;
    wrap.append(text, input);
    return {wrap, input};
  }

  function button(label, className, onClick) {
    const node = document.createElement("button");
    node.type = "button";
    node.className = className;
    node.textContent = label;
    node.addEventListener("click", onClick);
    return node;
  }

  api.open = function (item) {
    const t = host().t;
    const order = item.order || {};
    const {overlay, panel} = host().overlay("lists-meerinfo");
    const title = document.createElement("h3");
    title.textContent = item.title || "";
    const shop = field(t("wishOrder.shop", "Shop"), "text", order.shop || "");
    const price = field(t("wishOrder.price", "Price"), "text", order.price ?? "");
    price.input.inputMode = "decimal";
    const currency = field(t("wishOrder.currency", "Currency"), "text", order.currency || host().currency());
    currency.input.maxLength = 3;
    const expected = field(t("wishOrder.expectedDate", "Expected date"), "date", order.expectedDate || "");
    const message = document.createElement("p");
    message.className = "contribute-message";
    const run = (body) => send(item.id, body)
      .then(() => host().close(overlay))
      .catch((error) => { message.textContent = error.message || String(error); });
    const actions = document.createElement("footer");
    actions.className = "lists-modal-actions";
    actions.append(button(t("common.close", "Close"), "ghost", () => host().close(overlay)));
    if (item.order) actions.append(button(t("wishOrder.cancel", "Cancel order"), "danger", () => run({ordered: false})));
    actions.append(button(t("common.save", "Save"), "primary-button", () => run({
      shop: shop.input.value,
      price: price.input.value.trim(),
      currency: currency.input.value,
      expectedDate: expected.input.value
    })));
    panel.replaceChildren(title, shop.wrap, price.wrap, currency.wrap, expected.wrap, message, actions);
  };

  function banner() {
    const node = byId("importWishBanner");
    if (!node) return;
    node.classList.toggle("hidden", !waiting);
    const text = byId("importWishBannerText");
    if (text) text.textContent = waiting ? `${host().t("wishOrder.adding", "Adding your order:")} ${waiting.title}` : "";
  }

  api.arrived = async function (item) {
    const values = arrival(item, localToday());
    waiting = {id: item.id, title: item.title || ""};
    await host().openAdd();
    banner();
    const search = byId("importSearchInput");
    if (search) {
      search.value = values.search;
      search.dispatchEvent(new Event("input", {bubbles: true}));
    }
    await window.DiscVaultImportCopy?.prepare();
    const set = (id, value) => { const node = byId(id); if (node && value) node.value = value; };
    set("importCopyDate", values.copy.date);
    set("importCopyPrice", values.copy.price);
    set("importCopyPlace", values.copy.place);
    if (values.copy.currency) host().fillCurrency(values.copy.currency, "importCopyCurrency");
  };

  // Called once the add screen has saved a film.
  api.saved = async function (movieId) {
    if (!waiting || !movieId) return;
    const {id} = waiting;
    api.forget();
    try {
      await host().api(`/api/next/lists/wishlist/${encodeURIComponent(id)}/acquire`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({movieId})
      });
    } catch (error) {
      console.warn("The wish was not marked as acquired", error);
    }
  };

  api.forget = function () {
    waiting = null;
    banner();
  };

  document.addEventListener("click", (event) => {
    if (event.target && event.target.id === "importWishBannerStop") api.forget();
  });
})();
