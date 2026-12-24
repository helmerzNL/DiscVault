"""Run from the repo root: python -m app.backend.tests.e2e_library_wall_playwright

Drives the poster wall (third library view) in the preview shell: no running server or
database. Requires Playwright Chromium or PLAYWRIGHT_CHROMIUM_EXECUTABLE.
"""

import json
import os
import secrets
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
POSTER = "https://img.example/p.jpg"


def main():
    os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))
    from app.backend import next_app, next_views_ui

    snapshot = next_app.empty_collection_dashboard_snapshot()
    snapshot["movies"] = [
        {"id": str(i), "title": f"Film {i:02d}", "year": 2000 + i, "format": "DVD",
         "poster_url": "" if i in (3, 4) else POSTER}
        for i in range(1, 41)
    ]
    with patch.dict(os.environ, DISCVAULT_IMAGE_CHANNEL="beta"):
        html = next_views_ui.ui_preview_html(snapshot)
    catalogues = FRONTEND / "i18n" / "next"
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000d49444154789c6360f8cfc0f01f0005000201a2d53cd10000000049454e44ae426082")

    def respond(route):
        url = route.request.url
        if route.request.resource_type == "document":
            route.fulfill(content_type="text/html", body=html)
        elif "/api/next/app/js/" in url:
            route.fulfill(content_type="application/javascript", body=(FRONTEND / "js" / url.split("/")[-1]).read_text())
        elif "/api/next/i18n/" in url:
            locale = url.split("/")[-1]
            messages = json.loads((catalogues / f"{locale}.json").read_text(encoding="utf-8"))
            route.fulfill(json={"locale": locale, "messages": messages})
        elif url.startswith("https://img.example/"):
            route.fulfill(content_type="image/png", body=png)
        else:
            route.fulfill(status=204)

    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"))
        page = browser.new_page(locale="en-US", viewport={"width": 1024, "height": 800})
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", respond)
        page.goto("http://localhost/")
        rail = page.locator("#posterRail")
        size_menu = page.locator("#collectionWallSizeMenu")

        # Posters is still the default; the size button belongs to the wall only.
        expect(page.locator('[data-library-view-mode="poster"]').first).to_have_attribute("aria-pressed", "true")
        expect(size_menu).to_be_hidden()
        expect(rail.locator(".preview-poster").first).to_be_visible()

        page.locator('#libraryViewModeControl [data-library-view-mode="wall"]').click()
        expect(rail).to_have_class(__import__("re").compile(r"library-wall"))
        tiles = rail.locator(".library-wall-tile")
        expect(tiles).to_have_count(40)
        expect(rail.locator(".preview-poster")).to_have_count(0)
        expect(size_menu).to_be_visible()

        def columns():
            return rail.evaluate("n => getComputedStyle(n).gridTemplateColumns.split(' ').length")

        # Medium is the default: floor(width / 124) clamped to 3..10.
        width = rail.evaluate("n => n.clientWidth")
        assert columns() == min(10, max(3, width // 124)), (columns(), width)
        # Edge to edge: no gap, 2:3, no corners.
        geometry = rail.evaluate("""n => {
            const [a, b] = [...n.querySelectorAll('.library-wall-tile')].slice(0, 2).map(t => t.getBoundingClientRect());
            const cs = getComputedStyle(n);
            return {gap: cs.columnGap + '/' + cs.rowGap, flush: Math.abs(b.left - a.right) < 0.01,
                    ratio: a.width / a.height, radius: getComputedStyle(n.firstElementChild).borderRadius};
        }""")
        assert geometry["gap"] in ("0px/0px", "normal/normal"), geometry
        assert geometry["flush"] and abs(geometry["ratio"] - 2 / 3) < 0.01 and geometry["radius"] == "0px", geometry
        # A row ends exactly at the container's right edge.
        assert rail.evaluate("""n => {
            const last = [...n.querySelectorAll('.library-wall-tile')].slice(0, parseInt(n.style.getPropertyValue('--wall-columns'))).pop();
            return Math.abs(last.getBoundingClientRect().right - n.getBoundingClientRect().right) < 0.51;
        }""")

        # Titles: only a poster-less film shows its title; the label is always the title.
        expect(rail.locator(".library-wall-title")).to_have_count(2)
        expect(rail.locator('[aria-label="Film 03"] .library-wall-title')).to_have_text("Film 03")
        expect(rail.locator('[aria-label="Film 01"]')).to_have_count(1)
        expect(rail.locator('[aria-label="Film 01"] .library-wall-title')).to_have_count(0)
        assert rail.evaluate("n => n.textContent.trim().replace(/ +/g, ' ')").count("Film") == 2

        # Sizes.
        def pick(size):
            page.locator("#collectionWallSizeTrigger").click()
            expect(page.locator("#collectionWallSizePanel")).to_be_visible()
            page.locator(f'#collectionWallSizePanel [data-wall-size-option="{size}"]').click()
            expect(page.locator("#collectionWallSizePanel")).to_be_hidden()

        pick("small")
        width = rail.evaluate("n => n.clientWidth")
        assert columns() == min(14, max(4, width // 92))
        small_columns = columns()
        pick("large")
        assert columns() == min(7, max(2, width // 180))
        assert columns() < small_columns
        assert page.evaluate("localStorage.getItem('dv_next_library_wall_size')") == "large"
        expect(page.locator('#collectionWallSizePanel [data-wall-size-option="large"]')).to_have_attribute("aria-checked", "true")

        # A phone-width container: the lower bounds keep the sizes apart, 4 / 3 / 2 columns. The
        # page has a sidebar-free layout at this width, so the rail is the full viewport minus padding.
        page.set_viewport_size({"width": 390, "height": 800})
        for size in ("small", "medium", "large"):
            pick(size)
            usable = rail.evaluate("n => n.clientWidth")
            target = {"small": 92, "medium": 124, "large": 180}[size]
            lower = {"small": 4, "medium": 3, "large": 2}[size]
            upper = {"small": 14, "medium": 10, "large": 7}[size]
            assert columns() == min(upper, max(lower, usable // target)), (size, usable, columns())
            assert columns() == lower, (size, usable, columns())
        page.set_viewport_size({"width": 1024, "height": 800})

        # The preference survives a reload, and medium is what an unknown value becomes.
        page.reload()
        assert page.evaluate("libraryWallSize") == "large"
        page.evaluate("localStorage.setItem('dv_next_library_wall_size', 'bogus')")
        page.reload()
        assert page.evaluate("libraryWallSize") == "medium"
        assert page.evaluate("libraryViewMode") == "wall"

        # Pinch: spread = one size larger, pinch together = one smaller, ends stay put, <15% ignored.
        page.evaluate("setLibraryWallSize('medium')")
        def pinch(scale):
            page.evaluate("""scale => {
                const rail = document.getElementById('posterRail');
                const fire = (type, id, x) => rail.dispatchEvent(new PointerEvent(type, {pointerId: id, pointerType: 'touch', clientX: x, clientY: 300, bubbles: true}));
                fire('pointerdown', 1, 400); fire('pointerdown', 2, 500);
                fire('pointermove', 2, 400 + 100 * scale);
                fire('pointerup', 2, 400 + 100 * scale); fire('pointerup', 1, 400);
            }""", scale)
        pinch(1.5); assert page.evaluate("libraryWallSize") == "large"
        pinch(1.5); assert page.evaluate("libraryWallSize") == "large"
        pinch(0.5); assert page.evaluate("libraryWallSize") == "medium"
        pinch(1.1); assert page.evaluate("libraryWallSize") == "medium"
        pinch(0.9); assert page.evaluate("libraryWallSize") == "medium"
        pinch(0.5); pinch(0.5); assert page.evaluate("libraryWallSize") == "small"

        # Selection: long press starts it, accent border and a tick; a series is never selectable.
        tile = rail.locator('[data-preview-movie="5"]')
        tile.dispatch_event("pointerdown", {"button": 0, "pointerType": "touch", "clientX": 10, "clientY": 10})
        page.wait_for_timeout(700)
        tile.dispatch_event("pointerup")
        expect(tile).to_have_class(__import__("re").compile(r"bulk-selected"))
        expect(tile).to_have_attribute("aria-pressed", "true")
        assert page.evaluate("document.body.classList.contains('select-mode')")

        # Back to Posters and to the list: nothing of the wall lingers.
        page.locator('#libraryViewModeControl [data-library-view-mode="poster"]').click()
        expect(size_menu).to_be_hidden()
        expect(rail).not_to_have_class(__import__("re").compile(r"library-wall"))
        expect(rail.locator(".preview-poster").first).to_be_visible()
        page.locator('#libraryViewModeControl [data-library-view-mode="list"]').click()
        expect(rail.locator("table.library-list-table")).to_be_visible()
        expect(size_menu).to_be_hidden()
        browser.close()
    assert not errors, errors
    print("poster wall: ok")


if __name__ == "__main__":
    main()
