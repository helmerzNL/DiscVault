// For sale and sold: the two buttons on a film page, the sale dialog, and the
// "Sales" tab under Lists.
//
// For sale is a label on a film that is still yours. Selling removes the film
// and keeps the date and the proceeds on the list of sold discs.
// The rules are in App-Guidance, adding-a-film-and-choosing-an-edition.md §4.
// The pure helpers are tested by running this file under node
// (tests/test_next_movie_sale.py).
(function () {
  "use strict";

  // Proceeds added up per currency: amounts in two currencies are never summed.
  function totals(sold) {
    const out = {};
    sold.forEach((item) => {
      if (item.proceeds === null || item.proceeds === undefined) return;
      const currency = item.currency || "EUR";
      out[currency] = Math.round(((out[currency] || 0) + item.proceeds) * 100) / 100;
    });
    return out;
  }

  const api = {totals};
  if (typeof module !== "undefined" && module.exports) { module.exports = api; return; }
  window.DiscVaultMovieSale = api;

  const host = () => window.DiscVaultMovieSaleHost || null;
  const byId = (id) => document.getElementById(id);
  let shown = null;

  function localToday() {
    const now = new Date();
    return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  }

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function button(label, className, onClick) {
    const node = element("button", className, label);
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
  }

  function field(label, type, value) {
    const wrap = element("label", "lists-modal-field");
    const input = element("input");
    input.type = type;
    input.value = value;
    wrap.append(element("span", "", label), input);
    return {wrap, input};
  }

  function label(node, text) {
    if (!node) return;
    node.title = text;
    node.setAttribute("aria-label", text);
    const span = node.querySelector(".button-label");
    if (span) span.textContent = text;
  }

  // Called each time the film page is drawn.
  api.show = function (movie, rights) {
    shown = movie;
    const toggle = byId("movieForSaleButton");
    const sell = byId("movieSoldButton");
    if (!toggle || !sell || !host()) return;
    const t = host().t;
    const forSale = !!movie.for_sale_at;
    toggle.classList.toggle("hidden", !rights.edit);
    toggle.classList.toggle("active", forSale);
    toggle.setAttribute("aria-pressed", forSale ? "true" : "false");
    label(toggle, forSale ? t("movieSale.stop", "No longer for sale") : t("movieSale.forSale", "For sale"));
    sell.classList.toggle("hidden", !rights.remove);
    label(sell, t("movieSale.sold", "Sold"));
    byId("movieForSaleTag")?.classList.toggle("hidden", !forSale);
  };

  api.toggle = async function () {
    const movie = shown;
    if (!movie) return;
    try {
      await host().api(`/api/next/movies/${encodeURIComponent(movie.id)}/for-sale`, {
        method: "PUT",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({forSale: !movie.for_sale_at})
      });
      await host().reopen(movie.id);
    } catch (error) {
      host().message(error.message || String(error));
    }
  };

  api.sell = function () {
    const movie = shown;
    if (!movie) return;
    const t = host().t;
    const {overlay, panel} = host().overlay("lists-meerinfo");
    const date = field(t("movieSale.soldOn", "Date of sale"), "date", localToday());
    const proceeds = field(t("movieSale.proceeds", "Proceeds"), "text", "");
    proceeds.input.inputMode = "decimal";
    const currency = field(t("movieSale.currency", "Currency"), "text", host().currency());
    currency.input.maxLength = 3;
    const message = element("p", "contribute-message");
    const confirm = button(t("movieSale.confirm", "Sold, remove from library"), "danger", async () => {
      confirm.disabled = true;
      try {
        await host().api(`/api/next/movies/${encodeURIComponent(movie.id)}/sell`, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({
            soldOn: date.input.value,
            proceeds: proceeds.input.value.trim(),
            currency: currency.input.value
          })
        });
        host().close(overlay);
        await host().removed(movie.id);
      } catch (error) {
        confirm.disabled = false;
        message.textContent = error.message || String(error);
      }
    });
    const actions = element("footer", "lists-modal-actions");
    actions.append(button(t("common.cancel", "Cancel"), "ghost", () => host().close(overlay)), confirm);
    panel.replaceChildren(
      element("h3", "", movie.title || ""),
      element("p", "", t("movieSale.warning", "The film leaves your library. Date and proceeds stay under Lists, Sales.")),
      date.wrap, proceeds.wrap, currency.wrap, message, actions
    );
  };

  function row(title, meta, actions) {
    const card = element("div", "list-simple-card");
    const body = element("div", "list-simple-body");
    body.append(element("span", "list-simple-title", title), element("span", "list-simple-meta", meta));
    const bar = element("div", "list-simple-actions");
    bar.append(...actions);
    card.append(body, bar);
    return card;
  }

  function section(title, rows, empty, note) {
    const node = element("section", "wishlist-section");
    const head = element("header", "wishlist-section-head");
    head.append(element("h3", "", title), element("span", "", String(rows.length)));
    node.append(head);
    if (note) node.append(element("p", "list-simple-meta", note));
    if (rows.length) rows.forEach((item) => node.append(item));
    else node.append(element("p", "wishlist-section-empty", empty));
    return node;
  }

  api.load = async function () {
    const list = byId("listsSaleList");
    if (!list || !host()) return;
    const t = host().t;
    let payload;
    try {
      payload = await host().api("/api/next/lists/sale");
    } catch (error) {
      list.replaceChildren(element("p", "wishlist-section-empty", error.message || String(error)));
      return;
    }
    const empty = t("lists.wishlistSectionEmpty", "Nothing here yet.");
    const forSale = (payload.forSale || []).map((item) => row(
      item.title,
      [item.year, host().format(item.format), item.edition].filter(Boolean).join(" / "),
      [button(t("lists.moreInfo", "More info"), "", () => host().open(item.movieId))]
    ));
    const sold = (payload.sold || []).map((item) => row(
      item.title,
      [
        host().date(item.soldOn),
        item.proceeds === null ? "" : host().price(item.proceeds, item.currency),
        item.purchasePrice === null ? "" : `${t("movieSale.paid", "Paid")} ${host().price(item.purchasePrice, item.purchaseCurrency)}`
      ].filter(Boolean).join(" / "),
      [button(t("common.remove", "Remove"), "danger", async () => {
        if (!window.confirm(t("movieSale.removeConfirm", "Remove this sale from the list?"))) return;
        await host().api(`/api/next/lists/sold/${encodeURIComponent(item.id)}`, {method: "DELETE"});
        await api.load();
      })]
    ));
    const sum = Object.entries(totals(payload.sold || []))
      .map(([currency, amount]) => host().price(amount, currency)).join(" + ");
    list.replaceChildren(
      section(t("movieSale.sectionForSale", "For sale"), forSale, empty),
      section(t("movieSale.sectionSold", "Sold"), sold, empty, sum ? `${t("movieSale.total", "Proceeds")}: ${sum}` : "")
    );
  };

  document.addEventListener("click", (event) => {
    if (event.target.closest?.("#movieForSaleButton")) api.toggle();
    else if (event.target.closest?.("#movieSoldButton")) api.sell();
  });
})();
