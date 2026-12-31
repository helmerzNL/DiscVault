// The filter builder: nested "all of / any of / none of" rules on every field.
//
// The server answers which films match a tree of rules (next_library_rules.py);
// the quick filters (format, type, genre, ...) stay in the page. This file owns
//
//   1. the match set: which film ids the applied tree matches, asked once per
//      tree and asked again after a change;
//   2. the dialog in which a tree is built, with a live count;
//   3. the smart filters on the account, with the browser's own copy as cache;
//   4. writing the fixed filters the Advanced panel used to have as a tree.
//
// A tree lives in `advancedSearch.rules`, so a smart filter carries it without
// a second format. The pure helpers are exported and tested under node
// (tests/test_next_library_rules.py).
(function () {
  "use strict";

  const GROUPS = ["film", "release", "av", "collection", "personal", "custom", "containerCustom"];
  const NO_VALUE = ["set", "unset"];

  const isGroup = (node) => Boolean(node && Array.isArray(node.rules));
  const clone = (value) => JSON.parse(JSON.stringify(value));

  function eachCondition(node, visit) {
    if (isGroup(node)) node.rules.forEach((child) => eachCondition(child, visit));
    else if (node) visit(node);
  }
  function countConditions(node) {
    let count = 0;
    eachCondition(node, () => { count += 1; });
    return count;
  }
  const blank = (value) => value === null || value === undefined || String(value).trim() === "";
  function isComplete(condition) {
    if (!condition || !condition.field || !condition.op) return false;
    if (NO_VALUE.includes(condition.op)) return true;
    const value = condition.value;
    if (condition.op === "between") return Array.isArray(value) && value.length === 2 && !value.some(blank);
    if (Array.isArray(value)) return value.length > 0;
    return typeof value === "boolean" || !blank(value);
  }
  // Without the groups that hold nothing: they ask nothing, and one left behind
  // after its last condition was removed should not be saved for ever.
  function prune(node) {
    if (!isGroup(node)) return node;
    const rules = node.rules.map(prune).filter((child) => !isGroup(child) || child.rules.length);
    return {match: node.match, rules};
  }
  function depthOf(node) {
    return isGroup(node) ? 1 + Math.max(0, ...node.rules.map(depthOf)) : 0;
  }
  // A path is the index at every level: [2, 0] is the first rule of the third.
  function at(tree, path) {
    return path.reduce((node, index) => (node && node.rules ? node.rules[index] : undefined), tree);
  }
  function wrap(tree, path) {
    const parent = at(tree, path.slice(0, -1));
    const index = path[path.length - 1];
    parent.rules[index] = {match: parent.match === "any" ? "all" : "any", rules: [parent.rules[index]]};
  }
  // Dissolving a group never changes what it asks when it has the same choice
  // as its parent; otherwise the page only offers it as a deliberate step.
  function unwrap(tree, path) {
    const parent = at(tree, path.slice(0, -1));
    const index = path[path.length - 1];
    parent.rules.splice(index, 1, ...parent.rules[index].rules);
  }
  function operatorsFor(field, operators) {
    let list = (operators && operators[field.type]) || [];
    if (field.type === "choice" && field.multi === false) list = list.filter((op) => op !== "all");
    // Always either yes or no, so "filled in" would say nothing.
    if (field.type === "boolean" && !["custom", "containerCustom"].includes(field.group)) list = ["is"];
    return list;
  }
  function emptyValue(type, op) {
    if (NO_VALUE.includes(op)) return null;
    if (op === "between") return ["", ""];
    if (type === "choice") return [];
    if (type === "boolean") return true;
    return op === "last_days" ? 30 : "";
  }
  function newCondition(field, operators) {
    const op = operatorsFor(field, operators)[0];
    return {field: field.key, op, value: emptyValue(field.type, op)};
  }
  // Another operator keeps what was typed when it still means the same thing.
  function changeOperator(condition, field, op) {
    const old = condition.value;
    const next = emptyValue(field.type, op);
    const wasDays = condition.op === "last_days";
    condition.op = op;
    if (next === null) { condition.value = null; return; }
    if (op === "between" && !wasDays && !Array.isArray(old) && !blank(old)) { condition.value = [old, ""]; return; }
    if (field.type === "choice") { condition.value = Array.isArray(old) ? old : next; return; }
    if (op !== "between" && Array.isArray(old)) { condition.value = blank(old[0]) ? next : old[0]; return; }
    if (op === "last_days" || wasDays || blank(old)) { condition.value = next; return; }
    condition.value = op === "between" ? next : old;
  }

  // --- filters from before the builder --------------------------------------

  // The Advanced panel used to hold a fixed set of filters, joined by AND, and
  // stored them flat: {yearFrom: "1980", digital: "plex", custom: {...}, ...}.
  // This writes them as a tree. Every clause that said something must come back
  // in it: one that is left out makes the filter show more than it was saved for.
  function treeFromOldFilters(old, fields) {
    const field = (key) => (fields || new Map()).get(key);
    const text = (value) => String(value === null || value === undefined ? "" : value).trim();
    const rules = [];
    const one = (key, op, value) => ({field: key, op, value: value === undefined ? null : value});
    const add = (...condition) => rules.push(one(...condition));
    const chosen = (value) => (["", "any", "all"].includes(text(value)) ? "" : text(value));
    const number = (value, clean) => {
      const parsed = Number.parseFloat(clean(text(value)));
      return Number.isFinite(parsed) ? parsed : null;
    };
    const decimal = (value) => value.replace(",", ".");

    const from = number(old.yearFrom, decimal);
    const to = number(old.yearTo, decimal);
    if (from) add("year", "gte", String(Math.trunc(from)));
    if (to) add("year", "lte", String(Math.trunc(to)));
    if (old.scoreAvailability === "with") add("score", "set");
    if (old.scoreAvailability === "without") add("score", "unset");
    else {
      const scale = (value) => String(Math.round(Math.min(10, Math.max(0, value)) * 10) / 10);
      const low = number(old.scoreFrom, decimal);
      const high = number(old.scoreTo, decimal);
      const votes = number(old.minVotes, (value) => value.replace(/[\s,.\u00a0\u202f']/g, ""));
      if (low !== null) add("score", "gte", scale(low));
      if (high !== null) add("score", "lte", scale(high));
      if (votes !== null) add("votes", "gte", String(Math.max(0, votes)));
    }
    if (text(old.crew)) add("person", "contains", text(old.crew));

    if (old.digital === "digital") add("digital", "set");
    else if (old.digital === "none") add("digital", "unset");
    else if (chosen(old.digital)) {
      // It looked for the word in the name of the source. Without such a source
      // the word itself stays as the value, which no film has.
      const sources = ((field("digital") || {}).options || [])
        .filter((option) => text(option.label).toLowerCase().includes(old.digital)).map((option) => option.value);
      add("digital", "any", sources.length ? sources : [old.digital]);
    }
    if (old.artwork === "missingPoster") add("has_poster", "is", false);
    if (old.artwork === "missingBackdrop") add("has_backdrop", "is", false);
    if (old.artwork === "completeArtwork") { add("has_poster", "is", true); add("has_backdrop", "is", true); }

    const personal = {
      watchlist: ["watchlist", "is", true], watched: ["watched", "is", true], onloan: ["on_loan", "is", true],
      tagged: ["tag", "set"], rated: ["my_rating", "set"], unrated: ["my_rating", "unset"],
    }[old.personal];
    // Without accounts nothing is personal: the fields are not there, and "not
    // on my lists" was true of every film.
    const nobody = Boolean(fields && fields.size && !fields.has("watchlist"));
    if (personal && !(nobody && old.personal === "unrated")) add(...personal);
    if (old.personal === "unlisted" && !nobody) rules.push({match: "none", rules: [one("watchlist", "is", true), one("watched", "is", true)]});
    // Before several tags could be chosen there was one, as `tag`.
    const tags = [...new Set((Array.isArray(old.tags) ? old.tags : [old.tag]).map(chosen).filter(Boolean))];
    if (tags.length) add("tag", old.tagMatch === "all" && tags.length > 1 ? "all" : "any", tags);

    // "Movies" only said not to group them, which is not a question about a film.
    if (old.itemType === "container") add("container_type", "set");
    else if (["box_set", "collection", "vault"].includes(old.itemType)) add("container_type", "any", [old.itemType]);
    if (chosen(old.location)) add("location", "any", [chosen(old.location)]);
    if (chosen(old.originCountry)) add("origin_country", "any", [chosen(old.originCountry).toUpperCase()]);
    if (chosen(old.originalLanguage)) add("original_language", "any", [chosen(old.originalLanguage).replace(/^[^-]+/, (code) => code.toLowerCase())]);

    rules.push(...oldCustomRules(old.custom, field));
    if (isGroup(old.rules)) {
      if (old.rules.match === "all") rules.push(...old.rules.rules);
      else rules.push(old.rules);
    }
    return rules.length ? {match: "all", rules} : null;
  }
  // A constraint on a custom field was asked of the film and of the container
  // it applied to, each about its own value, and all of them of the same one.
  function oldCustomRules(custom, field) {
    const clauses = Object.entries(custom && typeof custom === "object" ? custom : {}).map(([key, entry]) => {
      const clause = entry && typeof entry === "object" ? entry : {op: "is", value: entry};
      return {key, op: clause.op || "is", value: clause.value};
    }).filter(({op, value}) => NO_VALUE.includes(op) || !blank(value));
    if (!clauses.length) return [];
    const on = (target) => {
      if (!clauses.every(({key}) => field(`${target}:${key}`))) return null;
      return clauses.map(({key, op, value}) => {
        const type = field(`${target}:${key}`).type;
        if (NO_VALUE.includes(op)) return {field: `${target}:${key}`, op, value: null};
        if (type === "boolean") return {field: `${target}:${key}`, op: "is", value: String(value).toLowerCase() === "true"};
        if (type === "choice") return {field: `${target}:${key}`, op: "any", value: [String(value)]};
        return {field: `${target}:${key}`, op, value: String(value)};
      });
    };
    const film = on("custom");
    const container = on("container");
    // "Has no value" is true of every container without one, so next to a film
    // field it would bring in all of their films, value or not.
    if (film && container && clauses.some(({op}) => op === "unset")) return film.length > 1 ? [{match: "all", rules: film}] : film;
    if (film && container) return [{match: "any", rules: [film, container].map((rules) => (rules.length > 1 ? {match: "all", rules} : rules[0]))}];
    // A field that is gone found nothing: naming it keeps it that way and lets
    // the page say why. Fields that never sit on the same thing found nothing
    // either; together they now ask for the film and the container it is in.
    return film || container || clauses.map(({key, op, value}) => (
      {field: field(`container:${key}`) ? `container:${key}` : `custom:${key}`, op, value: NO_VALUE.includes(op) ? null : value}
    ));
  }

  const api = {
    treeFromOldFilters, isGroup, countConditions, isComplete, prune, depthOf, at, wrap, unwrap,
    operatorsFor, newCondition, changeOperator,
  };
  if (typeof module !== "undefined" && module.exports) { module.exports = api; return; }

  const host = () => window.DiscVaultFilterHost;
  const t = (key, fallback) => host().t(key, fallback);
  const esc = (value) => String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => (
    {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch]
  ));
  const byId = (id) => document.getElementById(id);
  const fill = (text, values) => Object.entries(values).reduce((out, [key, value]) => out.replace(`{${key}}`, () => String(value)), text);

  // --- the match set -------------------------------------------------------

  const NOTHING = new Set();
  const matches = new Map();      // JSON of a tree -> entry
  const entryOf = new WeakMap();  // the same, without writing the JSON per film
  let epoch = 1;

  function entryFor(rules) {
    let entry = entryOf.get(rules);
    if (entry) return entry;
    const key = JSON.stringify(rules);
    entry = matches.get(key);
    if (!entry) {
      entry = {key, ids: null, containers: null, unknown: [], error: "", epoch: 0, asking: 0};
      matches.set(key, entry);
      while (matches.size > 6) matches.delete(matches.keys().next().value);
    }
    entryOf.set(rules, entry);
    return entry;
  }
  async function fetchMatch(rules) {
    const payload = await host().api("/api/next/collection/rules/match", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({rules}),
    });
    return {
      ids: new Set(payload.movieIds || []),
      // Only when the question was about the containers themselves.
      containers: payload.containerIds ? new Set(payload.containerIds) : null,
      unknown: payload.unknownFields || [],
      error: "",
    };
  }
  async function ask(entry, rules) {
    const asked = epoch;
    entry.asking = asked;
    try {
      Object.assign(entry, await fetchMatch(rules));
    } catch (error) {
      // An earlier answer stays: offline it is still the best there is.
      if (!entry.ids) entry.error = error.message || String(error);
    }
    entry.epoch = asked;
    entry.asking = 0;
    host().render();
  }
  // The films that match. Until the answer is there, none: showing the whole
  // library in the meantime would read as "everything matches".
  api.matchingIds = (rules) => {
    const entry = entryFor(rules);
    if (entry.epoch !== epoch && !entry.asking) ask(entry, rules);
    return entry.ids || NOTHING;
  };
  // The containers that are the answer themselves, or null when films are.
  api.matchingContainers = (rules) => {
    api.matchingIds(rules);
    return entryFor(rules).containers;
  };
  // Something was saved, so what matched may have changed. The next render asks
  // again and keeps drawing the previous answer until the new one is in.
  api.markStale = () => { epoch += 1; };
  window.addEventListener("online", () => { api.markStale(); api.upgradeApplied(); host().render(); });
  // Why the library is empty while a tree is applied, or "" when it simply is.
  api.statusText = (rules) => {
    if (!rules) return upgrade.error ? fill(t("rules.failed", "The filter could not be applied: {error}"), {error: upgrade.error}) : t("rules.applying", "Applying the filter...");
    const entry = entryFor(rules);
    if (entry.error) return fill(t("rules.failed", "The filter could not be applied: {error}"), {error: entry.error});
    if (!entry.ids) return t("rules.applying", "Applying the filter...");
    if (entry.unknown.length) return unknownText(entry.unknown);
    return "";
  };
  function unknownText(keys) {
    return fill(t("rules.unknownField", "This filter uses a field that no longer exists ({field}), so it shows nothing. Edit the filter to remove it."), {
      field: keys.map((key) => key.replace(/^(custom|container):/, "")).join(", "),
    });
  }

  // --- words ---------------------------------------------------------------

  const catalogue = {fields: new Map(), operators: {}, limits: {depth: 8, conditions: 100}, loaded: false, loading: null};

  function loadFields() {
    if (!catalogue.loading) {
      catalogue.loading = host().api("/api/next/collection/rules/fields").then((payload) => {
        catalogue.fields = new Map((payload.fields || []).map((field) => [field.key, field]));
        catalogue.operators = payload.operators || {};
        catalogue.limits = payload.limits || catalogue.limits;
        catalogue.loaded = true;
      }).finally(() => { catalogue.loading = null; });
    }
    return catalogue.loading;
  }
  // The unit is part of the question for a number of minutes, and "min" is the
  // same word everywhere.
  const fieldLabel = (field) => field.label || `${t(field.labelKey, field.key)}${field.key === "runtime" ? " (min)" : ""}`;
  const GROUP_LABEL = {
    film: ["importCenter.candidateFilm", "Film"],
    release: ["movieDetail.edition", "Edition"],
    av: ["movieDetail.audioVideo", "Audio & Video"],
    collection: ["collection.title", "Collection"],
    personal: ["rules.groupPersonal", "Personal"],
    custom: ["movieDetail.customFields", "Custom fields"],
    containerCustom: ["rules.groupContainerCustom", "Custom fields of its box set or collection"],
  };
  const groupLabel = (group) => t(...(GROUP_LABEL[group] || [group, group]));
  const MATCH_LABEL = {
    all: ["rules.matchAll", "All of these (AND)"],
    any: ["rules.matchAny", "At least one of these (OR)"],
    none: ["rules.matchNone", "None of these (NOT)"],
  };
  function operatorLabel(op, type) {
    const dates = {gte: ["rules.opFrom", "on or after"], lte: ["rules.opUntil", "on or before"]};
    const labels = {
      contains: ["collection.customFilterContains", "contains"],
      not_contains: ["rules.opNotContains", "does not contain"],
      is: ["collection.customFilterIs", "is"],
      is_not: ["rules.opIsNot", "is not"],
      starts: ["rules.opStarts", "starts with"],
      any: ["rules.opAnyOf", "is one of"],
      none: ["rules.opNoneOf", "is none of"],
      all: ["rules.opAllOf", "has all of"],
      gte: ["collection.customFilterGte", "is at least"],
      lte: ["collection.customFilterLte", "is at most"],
      between: ["rules.opBetween", "is between"],
      last_days: ["rules.opLastDays", "in the last {count} days"],
      set: ["collection.customFilterSet", "Has a value"],
      unset: ["collection.customFilterUnset", "Has no value"],
    };
    const text = t(...((type === "date" && dates[op]) || labels[op] || [op, op]));
    // "Has a value" is a sentence of its own elsewhere; here it follows a field.
    return text.charAt(0).toLocaleLowerCase(host().locale() || undefined) + text.slice(1);
  }
  function choiceLabel(field, value) {
    const option = ((field && field.options) || []).find((entry) => String(entry.value) === String(value));
    if (option && option.label) return option.label;
    return (field && host().valueLabel(field.values, value)) || String(value);
  }
  function valueText(condition, field) {
    if (NO_VALUE.includes(condition.op)) return "";
    if (typeof condition.value === "boolean") return condition.value ? t("common.yes", "Yes") : t("common.no", "No");
    if (condition.op === "between") return (condition.value || []).map((part) => shown(part, field)).join(" – ");
    if (Array.isArray(condition.value)) return condition.value.map((value) => choiceLabel(field, value)).join(", ");
    return shown(condition.value, field);
  }
  const shown = (value, field) => (field && field.type === "date" ? host().formatDate(value) : String(value));
  function describe(node, nested) {
    if (!isGroup(node)) {
      const field = catalogue.fields.get(node.field);
      const label = field ? fieldLabel(field) : String(node.field).replace(/^(custom|container):/, "");
      const comparison = operatorLabel(node.op, field && field.type);
      if (node.op === "last_days") return `${label} ${fill(comparison, {count: node.value})}`;
      return [label, comparison, valueText(node, field)].filter(Boolean).join(" ");
    }
    const joined = node.rules.map((child) => describe(child, true))
      .join(` ${node.match === "all" ? t("rules.and", "AND") : t("rules.or", "OR")} `);
    if (node.match === "none") return `${t("rules.not", "NOT")} (${joined})`;
    return nested && node.rules.length > 1 ? `(${joined})` : joined;
  }

  // The strip in the Advanced panel: what is applied, in words.
  api.renderSummary = (rules) => {
    const text = byId("filterBuilderSummary");
    const remove = byId("filterBuilderRemoveButton");
    const open = byId("filterBuilderOpenButton");
    if (!text || !open) return;
    const active = Boolean(rules);
    byId("filterBuilderStrip").classList.toggle("active", active);
    remove.classList.toggle("hidden", !active);
    open.textContent = active ? t("rules.editFilter", "Edit filter") : t("rules.build", "Build a filter");
    if (!active) {
      text.textContent = t("rules.intro", "Combine any field with AND, OR and NOT, also dates and your own custom fields.");
      return;
    }
    if (catalogue.loaded) { text.textContent = describe(prune(rules)); return; }
    text.textContent = `${countConditions(rules)} ${t("collection.activeFilters", "active filters")}`;
    loadFields().then(() => host().render()).catch(() => { /* the number says enough */ });
  };

  // --- the dialog ----------------------------------------------------------

  const ICON = {
    wrap: "M17.62,3C19.13,5.27 20,8.55 20,12C20,15.44 19.13,18.72 17.62,21L16,19.96C17.26,18.07 18,15.13 18,12C18,8.87 17.26,5.92 16,4.03L17.62,3M6.38,3L8,4.04C6.74,5.92 6,8.87 6,12C6,15.13 6.74,18.08 8,19.96L6.38,21C4.87,18.73 4,15.45 4,12C4,8.55 4.87,5.26 6.38,3Z",
    remove: "M19,6.41L17.59,5L12,10.59L6.41,5L5,6.41L10.59,12L5,17.59L6.41,19L12,13.41L17.59,19L19,17.59L13.41,12L19,6.41Z",
  };
  const draft = {tree: null, start: "", smartId: "", showGaps: false, timer: 0, turn: 0, busy: false};

  function iconButton(action, path, key, fallback) {
    const label = esc(t(key, fallback));
    return `<button type="button" class="filter-builder-icon" data-fb-action="${action}" data-path="${path}" aria-label="${label}" title="${label}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${ICON[action === "wrap" ? "wrap" : "remove"]}"/></svg></button>`;
  }
  function option(value, label, selected) {
    return `<option value="${esc(value)}"${selected ? " selected" : ""}>${esc(label)}</option>`;
  }
  function fieldSelect(condition, path) {
    const known = catalogue.fields.get(condition.field);
    const offered = [...catalogue.fields.values()].filter((field) => field === known || (!field.hidden && !field.archived));
    const locale = host().locale() || undefined;
    const groups = GROUPS.map((group) => {
      const fields = offered.filter((field) => field.group === group);
      if (!fields.length) return "";
      if (["custom", "containerCustom"].includes(group)) fields.sort((a, b) => fieldLabel(a).localeCompare(fieldLabel(b), locale));
      return `<optgroup label="${esc(groupLabel(group))}">${fields.map((field) => option(field.key, fieldLabel(field), field === known)).join("")}</optgroup>`;
    }).join("");
    const gone = known ? "" : option(condition.field, `${String(condition.field).replace(/^(custom|container):/, "")} (?)`, true);
    return `<select class="filter-builder-field" data-fb-field data-path="${path}" aria-label="${esc(t("rules.field", "Field"))}">${gone}${groups}</select>`;
  }
  function valueEditor(condition, field, path) {
    const label = esc(t("rules.value", "Value"));
    if (!field || NO_VALUE.includes(condition.op)) return "";
    if (field.type === "boolean") {
      return `<select data-fb-boolean data-path="${path}" aria-label="${label}">${option("true", t("common.yes", "Yes"), condition.value === true)}${option("false", t("common.no", "No"), condition.value === false)}</select>`;
    }
    if (field.type === "choice") {
      const chosen = (condition.value || []).map(String);
      const rest = (field.options || []).map((entry) => String(entry.value)).filter((value) => !chosen.includes(value))
        .map((value) => ({value, label: choiceLabel(field, value)}));
      if (!field.label && !["location"].includes(field.key)) {
        rest.sort((a, b) => a.label.localeCompare(b.label, host().locale() || undefined, {numeric: true}));
      }
      const chips = chosen.map((value, index) => {
        const name = choiceLabel(field, value);
        const text = esc(fill(t("rules.removeValue", "Remove {value}"), {value: name}));
        return `<button type="button" class="filter-builder-chip" data-fb-action="unchoose" data-path="${path}" data-index="${index}" aria-label="${text}" title="${text}"><span>${esc(name)}</span><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${ICON.remove}"/></svg></button>`;
      }).join("");
      const picker = rest.length
        ? `<select data-fb-choose data-path="${path}" aria-label="${label}">${option("", chosen.length ? t("rules.addValue", "Add another value") : t("rules.chooseValue", "Choose a value"), true)}${rest.map((entry) => option(entry.value, entry.label)).join("")}</select>`
        : "";
      return `<div class="filter-builder-choices">${chips}${picker}</div>`;
    }
    const type = condition.op === "last_days" ? "number" : {number: "number", date: "date"}[field.type] || "search";
    const extra = type === "number" ? (condition.op === "last_days" ? ' min="0" step="1" inputmode="numeric"' : ' step="any" inputmode="decimal"') : ' maxlength="200"';
    const input = (value, part, name) => `<input type="${type}"${extra} data-fb-value data-path="${path}" data-part="${part}" aria-label="${esc(name)}" value="${esc(value)}">`;
    if (condition.op === "between") {
      const [from, to] = condition.value || ["", ""];
      return `<div class="filter-builder-range">${input(from, 0, `${t("rules.value", "Value")} 1`)}<span aria-hidden="true">–</span>${input(to, 1, `${t("rules.value", "Value")} 2`)}</div>`;
    }
    return input(condition.value, "", t("rules.value", "Value"));
  }
  function conditionHtml(condition, path) {
    const field = catalogue.fields.get(condition.field);
    const operators = field ? operatorsFor(field, catalogue.operators) : [];
    if (field && !operators.includes(condition.op)) operators.push(condition.op);
    const gap = draft.showGaps && !isComplete(condition);
    return `<div class="filter-builder-row${gap ? " incomplete" : ""}" data-row="${path}">
      ${fieldSelect(condition, path)}
      ${field ? `<select class="filter-builder-op" data-fb-op data-path="${path}" aria-label="${esc(t("rules.operator", "Comparison"))}">${operators.map((op) => option(op, fill(operatorLabel(op, field.type), {count: "…"}), op === condition.op)).join("")}</select>` : ""}
      <div class="filter-builder-value">${valueEditor(condition, field, path)}</div>
      <div class="filter-builder-tools">${iconButton("wrap", path, "rules.wrap", "Put in a new group")}${iconButton("remove", path, "rules.removeCondition", "Remove condition")}</div>
    </div>`;
  }
  function groupHtml(group, path) {
    const nested = path !== "";
    const glue = group.match === "all" ? t("rules.and", "AND") : t("rules.or", "OR");
    const children = group.rules.map((child, index) => {
      const childPath = nested ? `${path}.${index}` : String(index);
      const body = isGroup(child) ? groupHtml(child, childPath) : conditionHtml(child, childPath);
      return `${index ? `<div class="filter-builder-glue" aria-hidden="true">${esc(glue)}</div>` : ""}${body}`;
    }).join("");
    const label = esc(t("rules.groupMatch", "Which conditions must be true"));
    return `<div class="filter-builder-group${nested ? " nested" : ""} match-${group.match}" role="group">
      <div class="filter-builder-group-head">
        <select data-fb-match data-path="${path}" aria-label="${label}">${Object.keys(MATCH_LABEL).map((key) => option(key, t(...MATCH_LABEL[key]), key === group.match)).join("")}</select>
        ${nested ? `<div class="filter-builder-tools">${group.rules.length ? `<button type="button" class="filter-builder-link" data-fb-action="unwrap" data-path="${path}">${esc(t("rules.unwrap", "Dissolve group"))}</button>` : ""}${iconButton("remove", path, "rules.removeGroup", "Remove group")}</div>` : ""}
      </div>
      ${children || `<p class="filter-builder-empty">${esc(t("rules.addFirst", "Add a condition to begin."))}</p>`}
      <div class="filter-builder-add">
        <button type="button" class="secondary-button compact-button" data-fb-action="add" data-path="${path}">${esc(t("rules.addCondition", "Add condition"))}</button>
        <button type="button" class="secondary-button compact-button" data-fb-action="add-group" data-path="${path}">${esc(t("rules.addGroup", "Add group"))}</button>
      </div>
    </div>`;
  }

  function dialog() {
    let node = byId("filterBuilderDialog");
    if (node) return node;
    node = document.createElement("dialog");
    node.id = "filterBuilderDialog";
    node.className = "filter-builder-dialog";
    node.setAttribute("aria-labelledby", "filterBuilderTitle");
    document.body.appendChild(node);
    node.addEventListener("click", onClick);
    node.addEventListener("change", onChange);
    node.addEventListener("input", onInput);
    node.addEventListener("cancel", (event) => { event.preventDefault(); close(); });
    return node;
  }
  function draw() {
    const node = dialog();
    const smart = host().smartFilters().find((entry) => entry.id === draft.smartId);
    node.innerHTML = `
      <div class="filter-builder-head">
        <h2 id="filterBuilderTitle" tabindex="-1">${esc(t("rules.title", "Filter builder"))}</h2>
        <button type="button" class="filter-builder-icon" data-fb-action="close" aria-label="${esc(t("common.close", "Close"))}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${ICON.remove}"/></svg></button>
      </div>
      <div class="filter-builder-body" id="filterBuilderBody"></div>
      <div class="filter-builder-foot">
        <p class="filter-builder-count" id="filterBuilderCount" role="status"></p>
        <div class="filter-builder-save">
          <input id="filterBuilderName" type="text" maxlength="120" value="${esc(smart ? smart.name : "")}" placeholder="${esc(t("rules.namePlaceholder", "Name, to keep it as a smart filter"))}" aria-label="${esc(t("rules.namePlaceholder", "Name, to keep it as a smart filter"))}">
          <button type="button" class="secondary-button compact-button" data-fb-action="save">${esc(t("common.save", "Save"))}</button>
          ${smart ? `<button type="button" class="secondary-button compact-button" data-fb-action="save-new">${esc(t("rules.saveAsNew", "Save as new"))}</button>` : ""}
        </div>
        <button type="button" class="primary-button compact-button" data-fb-action="apply">${esc(t("rules.show", "Show results"))}</button>
      </div>`;
    drawTree();
  }
  function drawTree(focus) {
    const body = byId("filterBuilderBody");
    const scroll = body.scrollTop;
    body.innerHTML = groupHtml(draft.tree, "");
    body.scrollTop = scroll;
    const target = focus && body.querySelector(focus);
    if (target) {
      target.focus({preventScroll: true});
      target.scrollIntoView({block: "nearest"});
    }
    countSoon();
  }
  const pathOf = (node) => (node.dataset.path ? node.dataset.path.split(".").map(Number) : []);

  function setStatus(text, bad) {
    const node = byId("filterBuilderCount");
    if (!node) return;
    node.textContent = text;
    node.classList.toggle("bad", Boolean(bad));
  }
  // Every change is counted against the real library, so a filter that finds
  // nothing is noticed here and not after it was saved.
  function countSoon() {
    clearTimeout(draft.timer);
    draft.timer = setTimeout(count, 300);
  }
  async function count() {
    const turn = (draft.turn += 1);
    const conditions = [];
    eachCondition(draft.tree, (condition) => conditions.push(condition));
    if (!conditions.length) { setStatus(t("rules.addFirst", "Add a condition to begin.")); return; }
    if (!conditions.every(isComplete)) { setStatus(t("rules.incomplete", "A condition has no value yet."), draft.showGaps); return; }
    const rules = prune(draft.tree);
    const entry = entryFor(rules);
    if (entry.epoch !== epoch || !entry.ids) {
      try {
        // Keep it: "Show results" then draws at once.
        Object.assign(entry, await fetchMatch(rules), {epoch});
      } catch (error) {
        if (turn === draft.turn) setStatus(error.message || String(error), true);
        return;
      }
    }
    if (turn !== draft.turn) return;
    if (entry.unknown.length) { setStatus(unknownText(entry.unknown), true); return; }
    const films = fill(t("rules.count", "Films found: {count}"), {count: host().formatNumber(entry.ids.size)});
    setStatus(entry.containers ? `${t("collection.containers", "Containers")}: ${host().formatNumber(entry.containers.size)} · ${films}` : films);
  }

  function onClick(event) {
    const button = event.target.closest("[data-fb-action]");
    if (!button || draft.busy) return;
    const path = pathOf(button);
    const text = button.dataset.path || "";
    const child = (index) => (text ? `${text}.${index}` : String(index));
    const node = at(draft.tree, path);
    const remove = () => at(draft.tree, path.slice(0, -1)).rules.splice(path[path.length - 1], 1);
    const parentAdd = `[data-fb-action="add"][data-path="${path.slice(0, -1).join(".")}"]`;
    const actions = {
      close: () => close(),
      add: () => {
        if (countConditions(draft.tree) >= catalogue.limits.conditions) return;
        node.rules.push(newCondition(catalogue.fields.get("title"), catalogue.operators));
        drawTree(`[data-fb-field][data-path="${child(node.rules.length - 1)}"]`);
      },
      "add-group": () => {
        if (path.length + 2 > catalogue.limits.depth) return;
        node.rules.push({match: node.match === "any" ? "all" : "any", rules: [newCondition(catalogue.fields.get("title"), catalogue.operators)]});
        drawTree(`[data-fb-field][data-path="${child(node.rules.length - 1)}.0"]`);
      },
      wrap: () => {
        if (path.length + 1 > catalogue.limits.depth) return;
        wrap(draft.tree, path);
        drawTree(`[data-fb-match][data-path="${text}"]`);
      },
      unwrap: () => { unwrap(draft.tree, path); drawTree(parentAdd); },
      remove: () => { remove(); drawTree(parentAdd); },
      unchoose: () => { node.value.splice(Number(button.dataset.index), 1); drawTree(`[data-fb-choose][data-path="${text}"]`); },
      apply: () => apply(),
      save: () => save(false),
      "save-new": () => save(true),
    };
    actions[button.dataset.fbAction]?.();
  }
  function onChange(event) {
    const node = event.target;
    if (node.id === "filterBuilderName" || node.dataset.fbValue !== undefined) return;
    const target = at(draft.tree, pathOf(node));
    if (!target) return;
    const same = (name) => `[data-fb-${name}][data-path="${node.dataset.path}"]`;
    if (node.dataset.fbMatch !== undefined) { target.match = node.value; drawTree(same("match")); return; }
    if (node.dataset.fbField !== undefined) {
      const field = catalogue.fields.get(node.value);
      if (!field) return;
      Object.assign(target, newCondition(field, catalogue.operators));
      drawTree(same("field"));
      return;
    }
    const field = catalogue.fields.get(target.field);
    if (node.dataset.fbOp !== undefined) { changeOperator(target, field, node.value); drawTree(same("op")); return; }
    if (node.dataset.fbBoolean !== undefined) { target.value = node.value === "true"; countSoon(); return; }
    if (node.dataset.fbChoose !== undefined && node.value) {
      target.value = [...(target.value || []), node.value];
      drawTree(same("choose"));
    }
  }
  function onInput(event) {
    const node = event.target;
    if (node.dataset.fbValue === undefined) return;
    const target = at(draft.tree, pathOf(node));
    if (!target) return;
    const value = node.type === "search" ? node.value : node.value.trim();
    if (node.dataset.part) target.value[Number(node.dataset.part)] = value;
    else target.value = value;
    if (isComplete(target)) node.closest(".filter-builder-row").classList.remove("incomplete");
    countSoon();
  }

  // A condition without a value is never quietly left out: the filter would
  // then show more than the screen says.
  function finished() {
    const rules = prune(draft.tree);
    let gap = !rules.rules.length;
    eachCondition(rules, (condition) => { if (!isComplete(condition)) gap = true; });
    if (!gap) return rules;
    draft.showGaps = true;
    drawTree();
    dialog().querySelector(".filter-builder-row.incomplete .filter-builder-value :is(input, select)")?.focus();
    return null;
  }
  function apply() {
    // Taking the last condition out is how a filter is cleared from here.
    if (!countConditions(draft.tree)) { finish(null, ""); return; }
    const rules = finished();
    if (!rules) return;
    const smart = host().smartFilters().find((entry) => entry.id === draft.smartId);
    const same = smart && JSON.stringify(smart.filters && smart.filters.rules) === JSON.stringify(rules);
    finish(rules, same ? draft.smartId : "");
  }
  function finish(rules, smartId) {
    dialog().close();
    host().applyRules(rules, smartId);
  }
  async function save(asNew) {
    const rules = finished();
    if (!rules) return;
    const input = byId("filterBuilderName");
    const name = input.value.trim();
    if (!name) {
      setStatus(t("rules.nameFirst", "Give the filter a name to save it."), true);
      input.focus();
      return;
    }
    draft.busy = true;
    try {
      const id = asNew || !draft.smartId ? api.newId() : draft.smartId;
      await api.saveSmartFilter({id, name, filters: {rules}});
      finish(rules, id);
    } catch (error) {
      clearTimeout(draft.timer);
      draft.turn += 1;
      setStatus(fill(t("rules.saveFailed", "Your smart filters were not changed: {error}"), {error: error.message || String(error)}), true);
    } finally {
      draft.busy = false;
    }
  }
  function close() {
    if (JSON.stringify(draft.tree) !== draft.start
        && !window.confirm(t("rules.discard", "Close without using your changes?"))) return;
    clearTimeout(draft.timer);
    draft.turn += 1;
    dialog().close();
  }
  api.open = async (rules, smartId) => {
    const button = byId("filterBuilderOpenButton");
    if (button) button.disabled = true;
    try {
      // Read again every time: the choices follow what is in the library now.
      await loadFields();
    } catch (error) {
      byId("filterBuilderSummary").textContent = fill(t("rules.failed", "The filter could not be applied: {error}"), {error: error.message || String(error)});
      return;
    } finally {
      if (button) button.disabled = false;
    }
    Object.assign(draft, {
      tree: rules ? clone(rules) : {match: "all", rules: [newCondition(catalogue.fields.get("title"), catalogue.operators)]},
      smartId: host().smartFilters().some((entry) => entry.id === smartId) ? smartId : "",
      showGaps: false, busy: false,
    });
    draft.start = JSON.stringify(draft.tree);
    draw();
    dialog().showModal();
    (rules ? byId("filterBuilderTitle") : byId("filterBuilderBody").querySelector("[data-fb-field]"))?.focus();
  };

  // --- smart filters on the account ----------------------------------------

  // They used to live in this browser only, 24 at most. The first time an
  // account is seen here its browser's filters are added to it once; from then
  // on the account's list is the list. A second account in the same browser
  // does not get the first one's.
  const MERGED_KEY = "dv_next_smart_filters_account";
  let stored = false;
  const urlOf = (id) => `/api/next/collection/smart-filters/${encodeURIComponent(id)}`;
  const put = (item, extra) => host().api(urlOf(item.id), {
    method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify({...item, ...extra}),
  });

  // An old filter is written as a tree once, when it is first needed. What it
  // was stays next to it as `previous`, so a wrong translation can be repaired.
  const upgrade = {error: ""};
  async function upgraded(old) {
    const custom = old.custom && Object.keys(old.custom).length;
    const asks = custom || ["plex", "jellyfin"].includes(old.digital) || ["unlisted", "unrated"].includes(old.personal);
    if (asks && !catalogue.loaded) await loadFields();
    return {rules: treeFromOldFilters(old, catalogue.fields), previous: old};
  }
  async function upgradeList(list, keep) {
    const next = [];
    for (const item of list) {
      const old = item && host().oldFilters(item.filters);
      const entry = old ? {...item, filters: await upgraded(old)} : item;
      if (old && keep) await keep(entry);
      next.push(entry);
    }
    return next;
  }
  // The filter that is applied right now. Nothing matches it until it is done.
  api.upgradeApplied = async () => {
    const old = host().appliedOldFilters();
    if (!old) return;
    try {
      const filters = await upgraded(old);
      upgrade.error = "";
      if (host().appliedOldFilters() === old) host().setFilters(filters);
    } catch (error) {
      upgrade.error = error.message || String(error);
      host().render();
    }
  };

  api.newId = () => `smart_${Date.now()}_${Math.random().toString(16).slice(2)}`;
  api.syncSmartFilters = async (userId) => {
    await api.upgradeApplied();
    try {
      let payload = userId ? await host().api("/api/next/collection/smart-filters") : {};
      stored = payload.stored === true;
      if (!stored) {
        if (host().smartFilters().some((item) => item && host().oldFilters(item.filters))) {
          host().setSmartFilters(await upgradeList(host().smartFilters()));
        }
        return;
      }
      if (!localStorage.getItem(MERGED_KEY)) {
        for (const item of await upgradeList(host().smartFilters())) {
          if (item && item.id && item.name && item.filters) payload = await put(item, {onlyNew: true});
        }
      }
      localStorage.setItem(MERGED_KEY, String(userId));
      host().setSmartFilters(payload.filters || []);
      if (host().smartFilters().some((item) => host().oldFilters(item.filters))) {
        host().setSmartFilters(await upgradeList(host().smartFilters(), put));
      }
    } catch (error) { /* offline: the browser's copy keeps working */ }
  };
  api.saveSmartFilter = async (item) => {
    const list = host().smartFilters();
    const index = list.findIndex((entry) => entry.id === item.id);
    let next = index < 0 ? [...list, item] : list.map((entry) => (entry.id === item.id ? item : entry));
    const payload = await put(item);
    if (payload.stored) next = payload.filters;
    host().setSmartFilters(next);
  };
  api.deleteSmartFilter = async (id) => {
    const payload = await host().api(urlOf(id), {method: "DELETE"});
    host().setSmartFilters(payload.stored ? payload.filters : host().smartFilters().filter((entry) => entry.id !== id));
  };

  window.DiscVaultFilterBuilder = api;
  // The page drew before this file was there, so an applied tree matched
  // nothing yet and the account's filters were not read.
  host()?.ready();
})();
