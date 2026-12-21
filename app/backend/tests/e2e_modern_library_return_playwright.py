"""Run from the repo root: python -m app.backend.tests.e2e_modern_library_return_playwright

Use the real app router and browser history with an in-memory library. No server.
"""

import os
import secrets
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def check_modern_invitation(browser, respond):
    page = browser.new_page(viewport={"width": 320, "height": 600})
    page.set_default_timeout(5000)
    page.route("**/*", respond)
    page.clock.install()
    prompt = page.locator("#modernPrompt")

    def visit(path="/", before_prompt=None):
        page.goto("http://localhost" + path)
        expect(page.locator("#libraryShell")).to_be_visible()
        if before_prompt:
            page.evaluate(before_prompt)
        page.clock.fast_forward(2000)

    visit()
    page.locator("#supportPromptCloseButton").click()
    page.evaluate("refreshAppFlow()")
    page.clock.fast_forward(3000)
    expect(prompt).not_to_be_visible()
    visit("/movies/15")
    expect(page.locator("#movieDetailPage")).to_be_visible()
    expect(prompt).not_to_be_visible()
    for action in ("openCommandPalette()", "toggleSelectMode(true)", "document.querySelector('#previewSearch').focus()"):
        visit(before_prompt=action)
        expect(prompt).not_to_be_visible()
    assert page.evaluate("localStorage.getItem('dv_next_modern_prompt_seen')") is None

    for key in ("Escape", "Enter"):
        visit()
        expect(page.locator("#modernPromptCloseButton")).to_be_focused()
        assert prompt.evaluate("el => el.scrollWidth <= el.clientWidth")
        page.keyboard.press(key)
        expect(prompt).not_to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-ui-style", "classic")
        visit()
        expect(prompt).not_to_be_visible()
        page.evaluate("localStorage.removeItem('dv_next_modern_prompt_seen')")

    for button, style in (("Classic", "classic"), ("Try", "modern")):
        visit()
        page.locator(f"#modernPrompt{button}Button").press("Enter")
        expect(prompt).not_to_be_visible()
        expect(page.locator(f'[data-ui-style-choice="{style}"]')).to_have_attribute("aria-pressed", "true")
        assert page.evaluate("localStorage.dv_next_ui_style") == style
        if style == "modern":
            expect(page.locator("#collectionQuickFormats")).to_be_visible()
        page.evaluate("localStorage.removeItem('dv_next_modern_prompt_seen')")
        visit()
        expect(prompt).not_to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-ui-style", style)
        page.evaluate("localStorage.removeItem('dv_next_ui_style')")

    for method in ("getItem", "setItem"):
        visit(before_prompt=f"""() => {{
          const original = Storage.prototype.{method};
          Storage.prototype.{method} = function(key, ...args) {{
            if (key === 'dv_next_modern_prompt_seen') throw new Error('blocked');
            return original.call(this, key, ...args);
          }};
        }}""")
        expect(prompt).not_to_be_visible()
    page.close()


def main():
    os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))
    from app.backend import next_app, next_views_ui

    movies = [
        {"id": str(i), "title": f"Disc {i:03}", "format": "DVD", "year": 2000 + i % 10}
        for i in range(180)
    ]
    box = {"id": "box", "title": "Disc 015", "container_type": "box_set"}
    series = {"id": "show", "title": "Disc 025"}
    movies[25]["series"] = series
    snapshot = next_app.empty_collection_dashboard_snapshot()
    snapshot.update(
        movies=movies, moviesTotal=len(movies), containers=[box], series=[series],
        containerMembership=[{"container_id": "box", "movie_id": "15"}],
        preferences={"collectors_mode": True, "merge_editions_as_title": True},
        user={"id": "reader"},
    )
    with patch.dict(os.environ, DISCVAULT_IMAGE_CHANNEL="beta"):
        html = next_views_ui.ui_preview_html(app_mode=True)

    def respond(route):
        path = urlsplit(route.request.url).path
        if route.request.resource_type == "document":
            route.fulfill(content_type="text/html", body=html)
        elif path == "/api/next/auth/status":
            route.fulfill(json={"authenticated": True, "user_id": "reader",
                                "permissions": ["collection.view_all", "collection.edit_all", "containers.edit"]})
        elif path == "/api/next/startup/status":
            route.fulfill(json={"startup": {"ready": True}})
        elif path == "/api/next/app/snapshot":
            route.fulfill(json={"snapshot": snapshot})
        elif path == "/api/next/containers/box":
            route.fulfill(json={"detail": {"container": box, "memberMovies": [movies[15]]}})
        elif path == "/api/next/series/show/detail":
            route.fulfill(json={"detail": {"series": series, "discs": [movies[25]]}})
        elif path.startswith("/api/next/movies/") and path.rsplit("/", 1)[1].isdigit():
            route.fulfill(json={"detail": {"movie": movies[int(path.rsplit("/", 1)[1])]}})
        elif route.request.resource_type == "script":
            route.fulfill(status=204)
        else:
            route.fulfill(json={})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"))
        check_modern_invitation(browser, respond)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", respond)
        page.add_init_script("localStorage.setItem('dv_next_ui_style', 'modern')")
        page.goto("http://localhost/")
        page.locator("#supportPromptCloseButton").click()
        search = page.locator("#previewSearch")
        search.fill("Disc")
        dvd = page.locator('[data-quick-format="DVD"]')
        dvd.click()
        page.locator("#collectionSortTrigger").click()
        page.locator('#collectionSortPanel [data-sort-option="title_desc"]').click()
        page.evaluate("DiscVaultLibrary.growRenderLimit(); DiscVaultLibrary.render()")

        def round_trip(kind, item_id, action, control=".preview-poster"):
            target = page.locator(f'#posterRail {control}[data-preview-{kind}="{item_id}"]')
            before = target.evaluate("el => { el.scrollIntoView({block:'center'}); return scrollY; }")
            assert before > 1000
            if action == "button":
                target.click()
            else:
                target.press("Enter")
            back = page.locator(f"#{kind}DetailBackButton")
            expect(back).to_be_visible()
            page.wait_for_function("scrollY === 0")
            if action == "nested":
                page.locator('#containerDetailMovies [data-open-movie="15"]').first.click()
                expect(page.locator("#movieDetailBackButton")).to_be_visible()
                page.go_back()
                expect(back).to_be_visible()
            if action == "escape":
                page.keyboard.press("Control+k")
                expect(page.locator("#commandPaletteInput")).to_be_focused()
                page.keyboard.press("Escape")
                expect(back).to_be_visible()
                page.locator(f"#{kind}EditToggleButton").click()
                back.focus()
                page.keyboard.press("Escape")
                expect(page.locator(f"#{kind}EditCancelTopButton")).to_be_visible()
                page.locator(f"#{kind}EditCancelTopButton").click()
                page.keyboard.press("Escape")
            elif action == "button":
                back.click()
            else:
                page.go_back()
            expect(target).to_be_focused()
            expect(target).to_be_in_viewport()
            assert abs(page.evaluate("scrollY") - before) <= 1
            expect(search).to_have_value("Disc")
            expect(dvd).to_have_attribute("aria-pressed", "true")
            if control != ".preview-poster":
                expect(page.locator("#posterRail th.library-list-title-column")).to_have_attribute("aria-sort", "descending")
            return target

        round_trip("movie", "10", "escape")
        round_trip("container", "box", "nested")
        round_trip("series", "show", "button")
        page.set_viewport_size({"width": 390, "height": 800})
        page.locator('#collectionToolbar [data-library-view-mode="list"]').click()
        page.locator('#posterRail [data-detail-sort-key="title"]').click()
        round_trip("movie", "10", "browser", ".library-list-poster-target")
        round_trip("container", "box", "button", ".library-list-title-target")
        target = round_trip("series", "show", "escape", ".library-list-title-target")

        # A refresh drops the rendered slice to 120 and replaces every button.
        page.evaluate("loadAppSnapshot()")
        expect(target).to_be_focused()
        target.press("Enter")
        expect(page.locator("#seriesDetailBackButton")).to_be_visible()
        snapshot.update(movies=movies[:20], moviesHasMore=True)
        page.evaluate("loadAppSnapshot()")
        page.go_back()
        expect(target).to_have_count(0)
        page.evaluate("""rows => {
            DiscVaultLibrary.appendMovies(rows);
            DiscVaultLibrary.setHydrationComplete();
            DiscVaultLibrary.render();
        }""", movies[20:])
        expect(target).to_be_focused()
        expect(target).to_be_in_viewport()
        search.focus()
        search.fill("Disc 17")
        page.evaluate("DiscVaultLibrary.render()")
        expect(search).to_be_focused()
        expect(target).to_have_count(0)
        search.fill("Disc")
        target.click()
        expect(page.locator("#seriesDetailBackButton")).to_be_visible()
        snapshot.update(movies=movies, moviesHasMore=False, user={"id": "another-reader"})
        page.evaluate("loadAppSnapshot()")
        page.go_back()
        expect(page.locator("#libraryView")).to_be_visible()
        page.evaluate("DiscVaultLibrary.growRenderLimit(); DiscVaultLibrary.render()")
        page.wait_for_function("document.activeElement === document.body")
        expect(target).not_to_be_focused()

        # A direct link has history, but its Back button must not leave the app.
        page.goto("http://localhost/profile")
        expect(page.locator("#profileView")).to_be_visible()
        page.goto("http://localhost/movies/15")
        page.locator("#movieDetailBackButton").click()
        expect(page).to_have_url("http://localhost/")
        expect(search).to_have_value("")
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
