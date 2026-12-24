/*
 * DiscVault - library poster wall
 *
 * The wall is the library's third view (next to Posters and List): posters edge to
 * edge, no titles, no gaps, so the shelf reads as one wall of artwork. This module
 * owns how many columns a given width gets for a given poster size - the same rule as
 * the iOS and Android apps, with the PWA's own target widths - and the pinch gesture that steps
 * between the three sizes. The markup and the persisted preference live in the
 * inline SPA, which reaches this file through `window.DiscVaultLibraryWall`.
 *
 * The rule is specified in App-Guidance, projects/discvault/specs/library-poster-wall.md
 * (sections 3 and 6). Keep the table below and that document in step.
 *
 *   columns = clamp(floor(width / targetWidth), minColumns, maxColumns)
 *
 * so a row always ends exactly at the edge: no half column, no gap at the end. The
 * width is the width of the *container* (a sidebar, a narrow window, a rotated
 * phone all give a fitting count by themselves), never the screen's.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root) root.DiscVaultLibraryWall = api;
})(typeof window !== "undefined" ? window : null, function () {
  "use strict";

  // Ordered from the smallest poster to the largest; pinching steps along this order.
  const WALL_SIZES = ["small", "medium", "large"];
  // The default of a new install, and what an unknown stored value becomes.
  const DEFAULT_WALL_SIZE = "medium";
  // Larger than the apps' small and medium: a browser window is wider and further from the
  // eye. The lower bounds keep the three sizes apart on a phone (4 / 3 / 2 columns); large's
  // upper bound keeps its posters nearly 1.5 times as wide as medium's on a wide screen.
  const WALL_SIZE_SPECS = Object.freeze({
    small: Object.freeze({target: 92, minColumns: 4, maxColumns: 14}),
    medium: Object.freeze({target: 124, minColumns: 3, maxColumns: 10}),
    large: Object.freeze({target: 180, minColumns: 2, maxColumns: 7})
  });
  // A pinch only counts once the fingers have moved this far apart (or together).
  const PINCH_THRESHOLD = 0.15;

  // An unknown or missing stored value is medium, never an error.
  function normalizeWallSize(value) {
    return WALL_SIZES.indexOf(value) >= 0 ? value : DEFAULT_WALL_SIZE;
  }

  // A width of 0, negative, NaN or infinite gets the lower bound.
  function wallColumnCount(width, size) {
    const spec = WALL_SIZE_SPECS[normalizeWallSize(size)];
    const usable = Number(width);
    if (!Number.isFinite(usable) || usable <= 0) return spec.minColumns;
    const fitting = Math.floor(usable / spec.target);
    return Math.min(spec.maxColumns, Math.max(spec.minColumns, fitting));
  }

  // One size up (+1) or down (-1); the ends stay where they are.
  function steppedWallSize(size, direction) {
    const index = WALL_SIZES.indexOf(normalizeWallSize(size));
    const next = Math.min(WALL_SIZES.length - 1, Math.max(0, index + (direction > 0 ? 1 : -1)));
    return WALL_SIZES[next];
  }

  // Spreading the fingers (scale > 1) makes the posters one size larger, pinching
  // them together one size smaller. Below the threshold nothing changes.
  function sizeAfterPinch(size, scale) {
    const current = normalizeWallSize(size);
    const ratio = Number(scale);
    if (!Number.isFinite(ratio) || ratio <= 0) return current;
    if (ratio >= 1 + PINCH_THRESHOLD) return steppedWallSize(current, 1);
    if (ratio <= 1 - PINCH_THRESHOLD) return steppedWallSize(current, -1);
    return current;
  }

  // Two-finger pinch on `element`. Reports once, when the second finger lifts, with
  // the final scale of the gesture. Tracks pointers rather than touch events so it
  // needs no passive-listener opt-outs; the element must carry `touch-action: pan-y`
  // (see `.library-wall` in the SPA) so the browser does not zoom the page itself.
  function bindPinch(element, onPinch) {
    if (!element || typeof element.addEventListener !== "function") return function () {};
    const pointers = new Map();
    let startDistance = 0;
    let lastScale = 1;
    const distance = function () {
      const points = Array.from(pointers.values());
      if (points.length < 2) return 0;
      return Math.hypot(points[0].x - points[1].x, points[0].y - points[1].y);
    };
    const onDown = function (event) {
      if (event.pointerType === "mouse") return;
      pointers.set(event.pointerId, {x: event.clientX, y: event.clientY});
      if (pointers.size === 2) {
        startDistance = distance();
        lastScale = 1;
      }
    };
    const onMove = function (event) {
      if (!pointers.has(event.pointerId)) return;
      pointers.set(event.pointerId, {x: event.clientX, y: event.clientY});
      if (pointers.size === 2 && startDistance > 0) lastScale = distance() / startDistance;
    };
    const onEnd = function (event) {
      if (!pointers.has(event.pointerId)) return;
      const wasPinch = pointers.size === 2 && startDistance > 0;
      pointers.delete(event.pointerId);
      if (wasPinch) {
        const scale = event.type === "pointercancel" ? 1 : lastScale;
        startDistance = 0;
        lastScale = 1;
        onPinch(scale);
      }
    };
    element.addEventListener("pointerdown", onDown);
    element.addEventListener("pointermove", onMove);
    element.addEventListener("pointerup", onEnd);
    element.addEventListener("pointercancel", onEnd);
    return function unbind() {
      element.removeEventListener("pointerdown", onDown);
      element.removeEventListener("pointermove", onMove);
      element.removeEventListener("pointerup", onEnd);
      element.removeEventListener("pointercancel", onEnd);
    };
  }

  return {
    WALL_SIZES: WALL_SIZES,
    DEFAULT_WALL_SIZE: DEFAULT_WALL_SIZE,
    WALL_SIZE_SPECS: WALL_SIZE_SPECS,
    PINCH_THRESHOLD: PINCH_THRESHOLD,
    normalizeWallSize: normalizeWallSize,
    wallColumnCount: wallColumnCount,
    steppedWallSize: steppedWallSize,
    sizeAfterPinch: sizeAfterPinch,
    bindPinch: bindPinch
  };
});
