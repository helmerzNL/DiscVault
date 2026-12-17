"""Run from the repo root: python -m app.backend.tests.e2e_modern_detail_actions_playwright"""

import json
import os
import secrets
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def main():
    os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))
    from app.backend import next_app, next_views_ui

    with patch.dict(os.environ, DISCVAULT_IMAGE_CHANNEL="beta"):
        html = next_views_ui.ui_preview_html(app_mode=True)
    messages = json.loads(
        (Path(__file__).parents[2] / "frontend/i18n/next/nl-NL.json").read_text(encoding="utf-8")
    )
    movie = {"id": "disc", "title": "Disc", "format": "DVD"}
    box = {"id": "box", "title": "Box", "container_type": "box_set"}
    vault = {"id": "vault", "title": "Vault", "container_type": "vault"}
    series = {"id": "show", "title": "Show"}
    snapshot = next_app.empty_collection_dashboard_snapshot()
    snapshot.update(movies=[movie], moviesTotal=1, containers=[box, vault], series=[series],
                    preferences={"collectors_mode": True}, user={"id": "reader"})
    permissions = ["collection.view_all", "collection.edit_all", "collection.delete_all",
                   "containers.edit", "containers.delete", "metadata.refresh_one"]
    details = {
        "/movies/disc": {"movie": movie},
        "/containers/box": {"container": box},
        "/containers/vault": {"container": vault},
        "/series/show/detail": {"series": series, "discs": [movie]},
    }
    confirmations, deletes, errors = [], [], []

    def respond(route):
        path = urlsplit(route.request.url).path.removeprefix("/api/next")
        if route.request.method == "DELETE":
            deletes.append(path)
        if route.request.resource_type == "document":
            route.fulfill(content_type="text/html", body=html)
        elif path == "/auth/status":
            route.fulfill(json={"authenticated": True, "user_id": "reader", "permissions": permissions})
        elif path == "/startup/status":
            route.fulfill(json={"startup": {"ready": True}})
        elif path.startswith("/i18n/"):
            route.fulfill(json={"locale": "nl-NL", "messages": messages})
        elif path == "/app/snapshot":
            route.fulfill(json={"snapshot": snapshot})
        elif path in details:
            route.fulfill(json={"detail": details[path]})
        elif path == "/movievault/contributions/eligibility":
            route.fulfill(json={"mode": "correction", "changedFields": ["title"], "ownerEnabled": False})
        elif route.request.resource_type == "script":
            route.fulfill(status=204)
        else:
            route.fulfill(json={})

    def dismiss(dialog):
        confirmations.append(dialog.message)
        dialog.dismiss()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"))
        page = browser.new_page(viewport={"width": 320, "height": 640})
        page.set_default_timeout(5000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("dialog", dismiss)
        page.route("**/*", respond)
        page.goto("http://localhost/movies/disc")
        expect(page.locator("#movieDetailBackButton")).to_be_visible()
        expect(page.locator("html")).to_have_attribute("data-ui-style", "classic")

        def choose(style):
            page.locator(f'[data-ui-style-choice="{style}"]').evaluate("button => button.click()")

        def check_row(*buttons):
            boxes = [button.bounding_box() for button in buttons]
            assert all(b["height"] >= 44 and b["width"] >= 44 for b in boxes), boxes
            assert max(b["y"] for b in boxes) - min(b["y"] for b in boxes) <= 1, boxes
            assert boxes[0]["x"] >= 0 and boxes[-1]["x"] + boxes[-1]["width"] <= page.viewport_size["width"]
            assert all(a["x"] + a["width"] < b["x"] for a, b in zip(boxes, boxes[1:])), boxes
            for button in buttons:
                assert button.evaluate("b => b.scrollWidth <= b.clientWidth && b.innerText.trim().length > 0")

        def classic_actions(hero):
            return hero.locator(".movie-detail-hero-actions button").evaluate_all(
                "buttons => buttons.map(b => [b.id, b.textContent.trim(), b.title, b.ariaLabel, !!b.closest('.hidden')])"
            )

        for kind, item in [("movie", movie), ("container", box), ("container", vault), ("series", series)]:
            page.evaluate(f"openApp{kind.title()}Detail('{item['id']}')")
            hero = page.locator(f"#{kind}DetailHero")
            back = page.locator(f"#{kind}DetailBackButton")
            edit = page.locator(f"#{kind}EditToggleButton")
            cancel = page.locator(f"#{kind}EditCancelTopButton")
            more = page.locator(f"#{kind}DetailMoreButton")
            panel = page.locator(f"#{kind}DetailMorePanel")
            delete = page.locator(f"#{kind}DeleteButton")
            refresh = hero.locator(".metadata")
            contribute = page.locator(f"#{kind}ContributeButton")
            expect(delete).to_be_visible()
            if item in (movie, box):
                expect(contribute).to_be_visible()
            original = classic_actions(hero)
            choose("modern")
            expect(more).to_have_accessible_name("Meer")
            check_row(back, edit, more)
            expect(refresh).to_be_hidden()
            expect(page.locator(f"#{kind}DetailPage > #{kind}DeleteButton:last-child")).to_be_visible()
            more.press("Enter")
            expect(refresh).to_be_focused()
            expect(more).to_have_attribute("aria-expanded", "true")
            if item in (movie, box):
                page.keyboard.press("Tab")
                expect(contribute).to_be_focused()
                expect(contribute).to_have_accessible_name("Bijdragen aan MovieVault")
            else:
                expect(contribute).to_be_hidden()
            page.keyboard.press("Escape")
            expect(more).to_be_focused()
            expect(panel).to_be_hidden()
            expect(more).to_have_attribute("aria-expanded", "false")
            if item in (movie, box):
                more.press("Space")
                contribute.click()
                expect(panel).to_be_hidden()
                page.locator(".contribute-modal button").click()
            more.click()
            back.focus()
            expect(panel).to_be_hidden()
            edit.click()
            expect(edit).to_have_accessible_name(messages["common.save"])
            expect(more).to_be_hidden()
            expect(delete).to_be_hidden()
            check_row(back, edit, cancel)
            choose("classic")
            expect(more).to_have_count(0)
            expect(cancel).to_be_visible()
            expect(delete).to_be_hidden()
            choose("modern")
            cancel.click()
            expect(edit).to_have_accessible_name(messages["common.edit"])
            delete.click()
            assert item["title"] in confirmations[-1] and not deletes
            more.click()
            choose("classic")
            expect(panel).to_have_count(0)
            assert classic_actions(hero) == original
            if item is series:
                choose("modern")
                hero.locator(".button-label").evaluate_all(
                    "labels => labels.forEach(label => label.textContent = label.textContent.repeat(5))"
                )
                check_row(back, edit, more)
                more.click()
                assert panel.evaluate("""el => {
                    const bounds = el.getBoundingClientRect();
                    const parent = el.parentElement.getBoundingClientRect();
                    return bounds.left >= parent.left && bounds.right <= parent.right &&
                           bounds.bottom <= parent.bottom && el.scrollWidth <= el.clientWidth;
                }""")

        page.evaluate("openAppMovieDetail('disc')")
        page.locator("#movieDetailMoreButton").click()
        with page.expect_request("**/movies/disc/metadata/refresh"):
            page.locator("#movieMetadataApplyButton").click()
        expect(page.locator("#movieDetailMorePanel")).to_be_hidden()

        # With no metadata permission, eligibility alone can reveal More;
        # a Vault must never inherit the previous box set's contribution.
        permissions.remove("metadata.refresh_one")
        page.goto("http://localhost/containers/box")
        page.locator("#containerDetailMoreButton").click()
        expect(page.locator("#containerContributeButton")).to_be_focused()
        expect(page.locator("#containerMetadataApplyButton")).to_be_hidden()
        page.evaluate("openAppContainerDetail('vault')")
        expect(page.locator("#containerDetailMoreButton")).to_be_hidden()
        expect(page.locator("#containerDetailMorePanel")).to_be_hidden()
        permissions[:] = ["collection.view_all"]
        page.goto("http://localhost/movies/disc")
        expect(page.locator("#movieDetailBackButton")).to_be_visible()
        for action in ("EditToggle", "Delete", "DetailMore"):
            expect(page.locator(f"#movie{action}Button")).to_be_hidden()
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
