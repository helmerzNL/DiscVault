"""Run from the repo root: python -m app.backend.tests.e2e_movie_spec_view_playwright [screenshot-dir]"""

import json
import os
import secrets
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

APP = Path(__file__).parents[2]


def track(language, codec, channels, immersive=None):
    return {"languageCode": language, "codec": codec, "channels": channels, "immersiveFormat": immersive}


def main():
    os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))
    from app.backend import next_app, next_views_ui

    html = next_views_ui.ui_preview_html(app_mode=True)
    messages = json.loads((APP / "frontend/i18n/next/nl-NL.json").read_text(encoding="utf-8"))
    shots = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    movie = {
        "id": "one", "title": "Orbit of Ash", "original_title": "Orbit of Ash", "year": 2024, "format": "4K UHD",
        "runtime_minutes": 128, "barcode": "8712345678906", "release_date": "2024-11-05", "country": "NL",
        "edition": "Limited Edition", "disc_count": 1, "genres": ["science_fiction", "drama"],
        "overview": "A salvage crew follows a dead beacon to a moon that should not be there.",
        "poster_url": "/api/next/media/DemoPoster01OrbitOfAsh.jpg", "backdrop_url": "/api/next/media/DemoBackdrop101.jpg",
        "estimated_value": "32.50", "estimated_value_currency": "EUR", "notes": "Sticker on the slip.\nCard 12 of 500.",
        "metadata": {"director": "Mara Lindqvist", "studios": ["Northlight", "Halcyon Pictures"], "distributor": "Fictional Home Video"},
        "custom_values": [{"key": "verified", "value": True}, {"key": "subs", "value": "hd"},
                          {"key": "fps", "value": "23.976"}, {"key": "x", "value": "<b>raw</b>"}],
    }
    subs = [{"languageCode": code, "subtitleType": "full"} for code in ("nl", "fr", "de", "da", "sv")]
    uhd = {"id": "d1", "discType": "uhd_bluray", "discRole": "feature", "videoResolution": "2160p", "hdr": ["hdr10", "dolby_vision"],
           "videoCodecs": ["hevc"], "screenRatios": ["2.39:1"], "regions": ["FREE"],
           "audioTracks": [track("en", "dolby_truehd", "7.1", "dolby_atmos"), track("fr", "dts_hd_ma", "5.1"), track("de", "dts_hd_ma", "5.1")],
           "subtitles": [{"languageCode": "en", "subtitleType": "sdh"}, *subs]}
    bluray = {"id": "d2", "discType": "bluray", "discRole": "bonus", "videoResolution": "1080p", "videoCodecs": ["h264"],
              "screenRatios": ["2.39:1"], "regions": ["B"], "audioTracks": [track("en", "dts_hd_ma", "5.1")], "subtitles": subs[:2]}
    base = {
        "purchase": {"date": "2024-11-09", "price": "29.99", "currency": "EUR", "place": {"id": "p", "name": "Bol.com"}},
        "technicalSpecs": {"carrier_type": "steelbook", "outer_packaging": ["slipcover"], "finishes": ["embossed", "matte"]},
        "identifiers": [{"provider_id": "imdb", "identifier_type": "movie_id", "identifier": "tt0000001"}],
        "credits": [], "containers": [], "mediaAssets": [],
    }
    details = {
        "/movies/one": {**base, "movie": movie, "discs": [uhd]},
        "/movies/two": {**base, "movie": {**movie, "id": "two", "disc_count": 2}, "discs": [uhd, bluray]},
        "/movies/bare": {"movie": {"id": "bare", "title": "Bare"}, "actions": {"canEdit": True}},
    }
    snapshot = next_app.empty_collection_dashboard_snapshot()
    snapshot.update(
        movies=[item["movie"] for item in details.values()], moviesTotal=3, preferences={}, user={"id": "reader"},
        customFields=[
            {"id": "1", "key": "verified", "name": "Specs gecontroleerd", "fieldType": "boolean"},
            {"id": "2", "key": "subs", "name": "Nederlandse ondertitels", "fieldType": "select", "options": [{"key": "hd", "label": "HD"}]},
            {"id": "3", "key": "fps", "name": "Framerate", "fieldType": "text"},
            {"id": "4", "key": "x", "name": "Vrij veld", "fieldType": "text"},
            {"id": "5", "key": "leeg", "name": "Leeg veld", "fieldType": "text"},
        ],
    )
    saved, errors = [], []
    fail_save = False

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path.removeprefix("/api/next")
        if request.resource_type == "document":
            route.fulfill(content_type="text/html", body=html)
        elif path.startswith("/app/js/"):
            route.fulfill(content_type="text/javascript", body=(APP / "frontend/js" / path.rsplit("/", 1)[1]).read_text(encoding="utf-8"))
        elif request.resource_type == "image":
            name = path.rsplit("/", 1)[1]
            found = next((f for folder in ("frontend", "frontend/flags", "backend/demo_library/covers")
                          if (f := APP / folder / name).is_file()), None)
            route.fulfill(path=found) if found else route.fulfill(status=404)
        elif path == "/auth/status":
            route.fulfill(json={"authenticated": True, "user_id": "reader", "permissions": ["collection.view_all", "collection.edit_all"]})
        elif path == "/startup/status":
            route.fulfill(json={"startup": {"ready": True}})
        elif path.startswith("/i18n/"):
            route.fulfill(json={"locale": "nl-NL", "messages": messages})
        elif path == "/app/snapshot":
            route.fulfill(json={"snapshot": snapshot})
        elif path == "/preferences" and request.method == "PATCH":
            saved.append(request.post_data_json["preferences"])
            if fail_save:
                route.fulfill(status=500, json={"error": "no"})
            else:
                snapshot["preferences"].update(saved[-1])
                route.fulfill(json={"preferences": saved[-1]})
        elif path in details:
            route.fulfill(json={"detail": details[path]})
        else:
            route.fulfill(json={})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"))
        page = browser.new_page(viewport={"width": 1360, "height": 1000}, device_scale_factor=2 if shots else 1, service_workers="block")
        page.set_default_timeout(8000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", respond)

        def shot(name, **options):
            if shots:
                page.wait_for_timeout(400)
                page.screenshot(path=str(shots / f"{name}.png"), **options)

        def fits():
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.viewport_size
            clipped = page.locator("#movieDetailSpecs dd").evaluate_all("rows => rows.filter(r => r.scrollWidth > r.clientWidth + 1).length")
            assert clipped == 0, clipped

        page.goto("http://localhost/movies/one")
        specs = page.locator("#movieDetailSpecs")
        switch = page.locator(".movie-detail-view-switch")
        expect(page.locator("#movieDetailReleasePanel")).to_be_visible()
        expect(specs).to_be_hidden()
        backdrop = page.locator("#movieDetailBackdrop")
        expect(backdrop).to_be_hidden()
        shot("tabs-desktop")

        # The backdrop is asked for in the preferences, and then shows in both views.
        for style in ("classic", "modern"):
            page.evaluate("style => document.querySelector(`[data-ui-style-choice='${style}']`).click()", style)
            for on in (True, False):
                page.evaluate("on => updatePreference('show_movie_backdrop', on)", on)
                (expect(backdrop).to_be_visible if on else expect(backdrop).to_be_hidden)()
                for name, width in (("desktop", 1360), ("telefoon", 390)):
                    page.set_viewport_size({"width": width, "height": 900})
                    shot(f"tabs-{style}-backdrop-{'aan' if on else 'uit'}-{name}")
                    if on:
                        page.evaluate("preferences.movie_detail_view = 'specs'; renderMovieDetail(activeDetailPayload)")
                        expect(backdrop).to_be_visible()
                        shot(f"specs-{style}-backdrop-aan-{name}")
                        page.evaluate("preferences.movie_detail_view = 'tabs'; renderMovieDetail(activeDetailPayload)")
        assert saved == [{"show_movie_backdrop": True}, {"show_movie_backdrop": False}] * 2, saved
        saved.clear()
        page.set_viewport_size({"width": 1360, "height": 1000})
        page.evaluate("document.querySelector(`[data-ui-style-choice='classic']`).click()")

        switch.get_by_role("button", name="Specificaties").click()
        expect(specs).to_be_visible()
        expect(page.locator("#movieDetailReleasePanel")).to_be_hidden()
        expect(page.locator("#movieDetailReleaseTab")).to_be_hidden()
        assert saved == [{"movie_detail_view": "specs"}], saved
        for text in ("2160p", "Dolby Atmos", "Specs gecontroleerd", "Bol.com", "8712345678906", "<b>raw</b>", "Card 12 of 500."):
            expect(specs).to_contain_text(text)
        expect(specs).not_to_contain_text("Leeg veld")
        expect(specs.locator(".spec-part")).to_have_count(0)
        # The switch keeps the focus, so the keyboard can go straight back.
        expect(switch.get_by_role("button", name="Specificaties")).to_be_focused()

        for style in ("classic", "modern"):
            page.evaluate("style => document.querySelector(`[data-ui-style-choice='${style}']`).click()", style)
            for theme in ("light", "dark"):
                page.evaluate("theme => setTheme(theme)", theme)
                for name, width, height in (("desktop", 1360, 1000), ("tablet", 820, 1100), ("telefoon", 390, 844), ("smal", 320, 640)):
                    page.set_viewport_size({"width": width, "height": height})
                    fits()
                    if width == 1360 or theme == "light":
                        shot(f"specs-{style}-{theme}-{name}", full_page=width < 1000)
            page.set_viewport_size({"width": 1360, "height": 1000})
        page.evaluate("setTheme('light')")

        # The choice survives a reload, and two discs are two blocks.
        page.goto("http://localhost/movies/two")
        expect(specs.locator(".spec-part")).to_have_count(2)
        fits()
        shot("specs-twee-schijven", full_page=True)
        # Another film never shows the previous film's facts.
        page.evaluate("openAppMovieDetail('bare')")
        expect(page.locator("#movieDetailTitle")).to_have_text("Bare")
        expect(specs).not_to_contain_text("2160p")

        page.locator("#movieEditToggleButton").click()
        expect(specs).to_be_hidden()
        page.locator("#movieEditCancelTopButton").click()
        expect(specs).to_be_visible()

        fail_save = True
        switch.get_by_role("button", name="Tabbladen").click()
        expect(page.locator("#movieDetailMessage")).to_contain_text("niet")
        expect(page.locator("#movieDetailReleasePanel")).to_be_visible()
        assert not errors, errors
        browser.close()
    print("ok")


if __name__ == "__main__":
    main()
