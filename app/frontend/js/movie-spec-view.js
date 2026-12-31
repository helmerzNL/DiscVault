// The specifications view of the film page: every fact about a release as a
// label with its value, on one page and in two columns.
//
// The page (next_views_ui.py) owns the facts and their translated labels; this
// file owns only how they are laid out. A field is `[label, value]`, where the
// value is a text, a list (one chip per entry) or `{text, html}` for a value
// that carries its own markup, such as a link. A field with no value leaves no
// row, and a section with no rows leaves no heading.
//
// The pure helpers are exported on `DiscVaultSpecView` and tested by running
// this file under node (tests/test_next_movie_spec_view.py).
(function () {
  "use strict";

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, (char) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[char]));
  }

  function valueHtml(value) {
    if (value === null || value === undefined) return "";
    if (Array.isArray(value)) {
      const seen = new Set();
      const chips = value.map((entry) => String(entry ?? "").trim())
        .filter((text) => text && !seen.has(text) && seen.add(text));
      return chips.length
        ? `<ul class="spec-chips">${chips.map((text) => `<li>${escapeHtml(text)}</li>`).join("")}</ul>`
        : "";
    }
    if (typeof value === "object") {
      return String(value.text ?? "").trim() ? (String(value.html ?? "").trim() || escapeHtml(value.text)) : "";
    }
    const text = String(value).trim();
    return text ? `<span class="spec-text">${escapeHtml(text)}</span>` : "";
  }

  function rowsHtml(fields) {
    return (fields || []).map(([label, value]) => {
      const html = valueHtml(value);
      return html ? `<div class="spec-row"><dt>${escapeHtml(label)}</dt><dd>${html}</dd></div>` : "";
    }).join("");
  }

  // `parts` is for a section that repeats itself, one block per disc.
  function sectionHtml(section) {
    const rows = rowsHtml(section.fields);
    const parts = (section.parts || []).map((part) => {
      const inner = rowsHtml(part.fields);
      return inner
        ? `<div class="spec-part"><h5>${escapeHtml(part.title)}</h5><dl class="spec-list">${inner}</dl></div>`
        : "";
    }).join("");
    const extra = section.html || "";
    if (!rows && !parts && !extra) return "";
    return `<section class="spec-section">
      <h4>${escapeHtml(section.title)}</h4>
      ${rows ? `<dl class="spec-list">${rows}</dl>` : ""}${parts}${extra}
    </section>`;
  }

  // `side` is the user's own copy (purchase, place, value). It stands under the
  // poster on a wide screen and after the specifications on a narrow one.
  function html(model, emptyText) {
    const main = (model.main || []).map(sectionHtml).join("");
    const side = (model.side || []).map(sectionHtml).join("");
    if (!main && !side) return `<div class="preview-empty">${escapeHtml(emptyText || "")}</div>`;
    return `<div class="spec-main">${main}</div>${side ? `<aside class="spec-side">${side}</aside>` : ""}`;
  }

  const api = {html, sectionHtml, valueHtml};
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (typeof window !== "undefined") window.DiscVaultSpecView = api;
})();
