"""Run from the repo root: python -m app.backend.tests.e2e_modern_toolbar_playwright

Uses the preview shell and local catalogues; no running server or database.
Requires Playwright Chromium or PLAYWRIGHT_CHROMIUM_EXECUTABLE.
"""

import json
import os
import secrets
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright


def check_detail_locations(page):
    shelf = {"id": "a", "publicId": "shelf-a", "path": ["Room", "Rack / 1", "A3"], "pathLabel": "Room / Rack / 1 / A3"}
    long_name = "B" * 100 + " <em>2</em>"
    first = {"id": "1", "title": "Film", "format": "DVD", "edition": "First", "location_id": "a", "location": shelf}
    second = {"id": "5", "title": "Film", "format": "Blu-ray", "edition": "Second", "location": {"id": "b", "name": long_name}}
    members = [{key: row[key] for key in ("id", "title", "format", "edition")} for row in (first, second)]
    page.evaluate("""movie => {
        preferences.collectors_mode = true;
        locations = [movie.location];
        movies = [movie, {id: "other", title: movie.title, location: {name: "Unrelated"}}];
        showMovieDetailPage();
        renderMovieDetail({movie, series: {id: "tv"}, discs: [{id: "other"}]});
    }""", first)
    panel = page.locator(".modern-locations")
    expect(panel).to_have_count(0)
    page.locator('[data-ui-style-choice="modern"]').dispatch_event("click")
    expect(page.locator("#movieDetailHero + .modern-locations")).to_be_visible()
    expect(panel.locator("summary")).to_have_count(0)
    expect(panel.locator("[data-app-location-link]")).to_be_visible()
    expect(panel.locator("[data-app-location-link]")).to_have_text("Room · Rack / 1 · A3")
    expect(panel.locator("a")).to_have_attribute("href", "/app/locations/shelf-a")
    page.evaluate("movie => renderMovieDetail({movie: {...movie, location: null, location_id: null}})", first)
    expect(panel).to_have_count(0)
    page.evaluate("""members => {
        showContainerDetailPage();
        renderContainerDetail({container: {id: "v", container_type: "vault", title: "Film"}, memberMovies: members});
    }""", members)
    rows = page.locator("#containerDetailHero + .modern-locations .modern-location-row")
    expect(rows).to_have_count(1)
    expect(rows.locator('[data-open-movie="1"]')).to_be_visible()
    page.evaluate("movie => window.DiscVaultLibrary.appendMovies([movie])", second)
    expect(rows).to_have_count(2)
    toggle = panel.locator("summary")
    expect(toggle).to_have_accessible_name("Storage locations 2 Show")
    expect(rows.first).to_be_hidden()
    toggle.press("Enter")
    expect(toggle).to_have_accessible_name("Storage locations 2 Hide")
    expect(rows.first).to_be_visible()
    expect(rows.first.locator("[data-open-movie]")).to_have_text("Film · DVD · First")
    expect(rows.last.locator("[data-open-movie]")).to_have_attribute("href", "/movies/5")
    expect(rows.last.locator("[data-app-location-link]")).to_have_text(long_name)
    assert panel.evaluate("node => node.scrollWidth <= node.clientWidth && node.getBoundingClientRect().right <= innerWidth")
    page.evaluate("window.DiscVaultLibrary.appendMovies([{id: 'extra', title: 'Another film'}])")
    expect(rows.last).to_be_visible()
    toggle.press("Space")
    expect(rows.last).to_be_hidden()
    page.evaluate("""() => {
        activeCollectionGroupFilter = "__ungrouped";
        movies[0].media_groups = [{id: "private"}];
        renderContainerDetail(activeContainerPayload);
    }""")
    expect(rows).to_have_count(1)
    expect(toggle).to_have_count(0)
    expect(rows.locator('[data-open-movie="5"]')).to_be_visible()
    expect(panel).not_to_contain_text("Rack")
    page.evaluate('activeCollectionGroupFilter = ""')
    page.evaluate("""members => renderContainerDetail({
        container: {id: "box", container_type: "box_set", title: "Set", location: {name: "Shelf C"}},
        memberMovies: members
    })""", members)
    expect(rows).to_have_count(3)
    expect(toggle).to_have_accessible_name("Storage locations 3 Show")
    toggle.click()
    expect(rows.first).to_be_visible()
    expect(rows.first).to_contain_text("Shelf C")
    expect(rows.first.locator("a")).to_have_count(0)
    page.evaluate("""discs => {
        showSeriesDetailPage();
        renderSeriesDetail({series: {id: "s", title: "Show"}, discs, seasonCoverage: [{movieId: "5", seasonNumber: 2}]});
    }""", members)
    expect(page.locator("#seriesDetailHero + .modern-locations .modern-location-row")).to_have_count(2)
    expect(toggle).to_have_accessible_name("Storage locations 2 Show")
    toggle.click()
    expect(panel.locator('[data-open-movie="5"]')).to_be_visible()
    expect(panel.locator('[data-open-movie="5"]')).to_contain_text("Seasons 2")
    expect(panel).not_to_contain_text("Shelf C")
    page.locator('[data-ui-style-choice="classic"]').dispatch_event("click")
    expect(panel).to_have_count(0)
    expect(page.locator("#seriesDetailDiscs [data-open-movie]").first).to_be_visible()
    page.locator('[data-ui-style-choice="modern"]').dispatch_event("click")
    page.evaluate("""async movie => {
        const original = authApiJson;
        let finish;
        authApiJson = url => url === "/api/next/movies/slow"
            ? new Promise(resolve => { finish = resolve; })
            : Promise.resolve({detail: {movie}});
        const slow = openAppMovieDetail("slow");
        await openAppMovieDetail(movie.id);
        finish({detail: {movie: {id: "slow", title: "Old", location: {name: "Old shelf"}}}});
        await slow;
        authApiJson = original;
    }""", first)
    expect(page.locator("#movieDetailHero + .modern-locations [data-app-location-link]")).to_have_text("Room · Rack / 1 · A3")
    panel.locator("[data-app-location-link]").click()
    expect(page.locator("#locationDetailTitle")).to_have_text(shelf["pathLabel"])
    expect(panel).to_have_count(0)


def main():
    os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))
    from app.backend import next_app, next_views_ui

    snapshot = next_app.empty_collection_dashboard_snapshot()
    snapshot["movies"] = [
        {"id": str(i), "title": title, "format": title}
        for i, title in enumerate(("4K UHD", "Blu-ray", "4K UHD + Blu-ray", "DVD"), 1)
    ]
    with patch.dict(os.environ, DISCVAULT_IMAGE_CHANNEL="beta"):
        html = next_views_ui.ui_preview_html(snapshot)
    catalogues = Path(__file__).resolve().parents[2] / "frontend" / "i18n" / "next"

    def respond(route):
        if route.request.resource_type == "document":
            route.fulfill(content_type="text/html", body=html)
        elif "/api/next/i18n/" in route.request.url:
            locale = route.request.url.split("/")[-1]
            messages = json.loads((catalogues / f"{locale}.json").read_text(encoding="utf-8"))
            route.fulfill(json={"locale": locale, "messages": messages})
        else:
            route.fulfill(status=204)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"))
        page = browser.new_page(locale="nl-NL", viewport={"width": 1440, "height": 900})
        page.route("**/*", respond)
        page.goto("http://localhost/")
        label = page.locator("#collectionSortLabel")
        uhd = page.locator('[data-quick-format="4K UHD"]')
        bluray = page.locator('[data-quick-format="Blu-ray"]')
        expect(label).to_have_count(0)
        page.locator('[data-ui-style-choice="modern"]').dispatch_event("click")
        expect(label).to_have_text("Naam (A-Z)")
        page.locator("#collectionSortTrigger").press("Enter")
        page.locator('#collectionSortPanel [data-sort-option="year_desc"]').press("Enter")
        expect(label).to_have_text("Releasejaar (nieuwste)")
        uhd.press("Space")
        expect(uhd).to_be_focused()
        expect(uhd).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#posterRail .preview-poster")).to_have_count(2)
        page.locator("#collectionFilterTrigger").click()
        expect(page.locator('#collectionFormatSwitches [data-format-switch="4K UHD"]')).to_be_checked()
        page.locator('#collectionFormatSwitches [data-format-switch="Blu-ray"]').click()
        expect(bluray).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#collectionFilterBadge")).to_have_text("2")
        page.reload()
        expect(uhd).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#posterRail .preview-poster")).to_have_count(3)
        page.locator('#collectionToolbar [data-library-view-mode="list"]').click()
        expect(page.locator("#collectionSortTrigger")).to_be_disabled()
        page.locator('#posterRail [data-detail-sort-key="title"]').click()
        expect(label).to_have_text("Titel (aflopend)")
        column = page.locator("#posterRail th.library-list-format-column")
        column.get_by_role("button").click()
        expect(column).to_have_attribute("aria-sort", "ascending")
        expect(label).to_have_text("Formaat (oplopend)")
        page.set_viewport_size({"width": 390, "height": 800})
        expect(column).to_be_visible()
        expect(column).to_have_attribute("aria-sort", "ascending")
        expect(label).to_have_text("Formaat (oplopend)")
        column.get_by_role("button").click()
        expect(label).to_have_text("Formaat (aflopend)")
        page.set_viewport_size({"width": 1440, "height": 900})
        expect(page.locator('#posterRail [data-detail-sort-key="director"]')).to_be_visible()
        expect(column).to_have_attribute("aria-sort", "descending")
        expect(label).to_have_text("Formaat (aflopend)")
        page.evaluate("loadLocale('en-US')")
        expect(label).to_have_text("Format (descending)")
        page.set_viewport_size({"width": 320, "height": 720})
        page.locator('#collectionToolbar [data-library-view-mode="poster"]').click()
        expect(label).to_have_text("Release Year (newest)")
        expect(bluray).to_be_in_viewport(ratio=1)
        page.locator("#collectionFilterTrigger").click()
        page.locator("#collectionFilterResetButton").click()
        expect(uhd).to_have_attribute("aria-pressed", "false")
        expect(bluray).to_have_attribute("aria-pressed", "false")
        page.locator('[data-ui-style-choice="classic"]').dispatch_event("click")
        expect(label).to_have_count(0)
        expect(uhd).to_have_count(0)
        expect(page.locator("#collectionSortTrigger")).to_have_accessible_name("Sort")
        check_detail_locations(page)
        browser.close()


if __name__ == "__main__":
    main()
