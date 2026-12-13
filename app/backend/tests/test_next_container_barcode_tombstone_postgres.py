"""A deleted box-set must not keep its barcode: saving the live one has to work.

The container routes refuse a second box-set with the same barcode (409, "A box-set
with this barcode already exists"). That check used to count every row, including
tombstones -- a box-set that had been deleted, or merged away by the dedup, stays in
`containers` with `deleted_at` set and keeps its barcode. The list, the bootstrap
and the sync ladder (`find_container_by_barcode`) all ignore a tombstone, so the
conflict was real in the database and invisible everywhere a person can look.

The symptom is what makes it hard to find: with one box-set on screen, *every* edit
of it fails on save, whatever was changed, because the edit form always sends the
barcode back and the check always runs.

What these tests pin down, on every route that carries the check:

* a tombstone with the same barcode does **not** block the save, and
* a live box-set with the same barcode still does -- the guard is narrowed, not
  removed, so a real duplicate is still a 409.

Point `DATABASE_URL` at a database with every migration applied; without it these
skip.
"""

import os
import sys
import uuid

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from .sync_wizard_support import WizardCase, needs_database

CONFLICT = "A box-set with this barcode already exists"


@needs_database
class ContainerBarcodeTombstoneTestCase(WizardCase):
    def setUp(self):
        super().setUp()
        # Unique per run: the database is shared with every other module, and a
        # fixed barcode would collide with whatever they left behind.
        self.barcode = str(uuid.uuid4().int)[:13]

    # -- fixtures -----------------------------------------------------------

    def make_box_set(self, label, *, barcode=None, deleted=False):
        with self.db.cursor() as cur:
            cur.execute(
                """
                INSERT INTO containers (public_id, title, container_type, barcode, deleted_at)
                VALUES (%s, %s, 'box_set', %s, CASE WHEN %s THEN now() ELSE NULL END)
                RETURNING id
                """,
                (
                    f"{self.prefix}-{label}-{uuid.uuid4().hex[:6]}",
                    f"{self.prefix} {label}",
                    self.barcode if barcode is None else barcode,
                    deleted,
                ),
            )
            return str(cur.fetchone()["id"])

    def edit_form(self, **overrides):
        """What the container edit form sends: every field, the barcode included."""
        body = {
            "title": f"{self.prefix} edited",
            "containerType": "box_set",
            "year": "",
            "barcode": self.barcode,
            "badgeLabel": "",
            "description": "",
            "locationId": None,
            "estimatedValue": "",
            "estimatedValueCurrency": "",
        }
        body.update(overrides)
        return body

    def patch(self, container_id, body):
        with self.actor(permissions=("containers.edit",)):
            return self.client.patch(f"/api/next/containers/{container_id}", json=body)

    def create(self, body):
        with self.actor(permissions=("containers.edit",)):
            return self.client.post("/api/next/containers", json=body)

    def create_through_public_api(self, body):
        with self.actor(permissions=("api.write",)):
            return self.client.post("/api/next/api/v1/containers", json=body)

    def assert_conflict(self, response):
        self.assertEqual(response.status_code, 409, response.get_data(as_text=True))
        self.assertIn(CONFLICT, response.get_data(as_text=True))

    # -- editing a box-set --------------------------------------------------

    def test_edit_is_not_blocked_by_a_deleted_box_set_with_the_same_barcode(self):
        live = self.make_box_set("live")
        self.make_box_set("deleted", deleted=True)

        response = self.patch(live, self.edit_form())

        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

    def test_edit_is_still_blocked_by_a_live_box_set_with_the_same_barcode(self):
        live = self.make_box_set("live")
        self.make_box_set("duplicate")

        self.assert_conflict(self.patch(live, self.edit_form()))

    def test_edit_to_a_barcode_held_only_by_a_deleted_box_set_is_allowed(self):
        live = self.make_box_set("live", barcode="")
        self.make_box_set("deleted", deleted=True)

        response = self.patch(live, self.edit_form())

        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

    # -- creating a box-set -------------------------------------------------

    def test_create_is_not_blocked_by_a_deleted_box_set_with_the_same_barcode(self):
        self.make_box_set("deleted", deleted=True)

        response = self.create(self.edit_form(title=f"{self.prefix} created"))

        self.assertIn(response.status_code, (200, 201), response.get_data(as_text=True))

    def test_create_is_still_blocked_by_a_live_box_set_with_the_same_barcode(self):
        self.make_box_set("live")

        self.assert_conflict(self.create(self.edit_form(title=f"{self.prefix} created")))

    def test_public_api_create_is_not_blocked_by_a_deleted_box_set(self):
        self.make_box_set("deleted", deleted=True)

        response = self.create_through_public_api(self.edit_form(title=f"{self.prefix} created"))

        self.assertIn(response.status_code, (200, 201), response.get_data(as_text=True))

    def test_public_api_create_is_still_blocked_by_a_live_box_set(self):
        self.make_box_set("live")

        self.assert_conflict(self.create_through_public_api(self.edit_form(title=f"{self.prefix} created")))


if __name__ == "__main__":
    import unittest

    unittest.main()
