"""One artwork lock button, one pin -- the three stores behind it kept in step.

Setting a poster as the primary one pins it, and the server has recorded that
pin in three places since long before the lock button existed:
``movies.metadata.field_locks`` (what the button reads and writes),
``movies.metadata.{kind}_locked`` (the sync-contract §4.8b stored truth that
every refresh guard and the PWA's "Locked" badge consult) and
``lockedPrimary`` / ``userSelectedPrimary`` on the primary media asset (what
``has_locked_primary_media`` reads).

"Set primary" wrote the last two and not the first. The badge therefore locked
every poster of the film while the button, reading only ``field_locks``, went
on offering to "Lock poster"; clicking it and clicking it back added and
removed a lock the user could not see and left the real pin exactly where it
was (#957). There was no way to unpin a poster short of deleting it or
replacing it with another.

The route tests are the whole chain -- HTTP in, rows out -- because the bug was
never in one function: each store was written correctly by whichever path owned
it, and the defect was that no path owned all three. A fake cursor would assert
the SQL this module is here to run.

The source assertions cover the browser half, which is an inline script inside
``next_views_ui.py`` with no DOM to run it in, as in the other ``*_ui`` modules.

Skipped without ``DATABASE_URL``, like every other route suite here.
"""

import json
import os
import sys
import unittest
import uuid
from unittest.mock import patch


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:  # pragma: no cover - depends on environment
    psycopg = None
    dict_row = None
    Jsonb = None

from app.backend import next_app


DATABASE_URL = os.environ.get("DATABASE_URL")
PREFIX = "artwork-lock-pin-test"

NEXT_VIEWS_UI_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "next_views_ui.py")
)


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class _ArtworkLockFixture(unittest.TestCase):
    """A film with two posters and a backdrop, and the routes to drive them."""

    def setUp(self):
        self.client = next_app.app.test_client()
        self.tag = uuid.uuid4().hex[:12]
        self.movie_id = uuid.uuid4()
        self.actor = {
            "id": "00000000-0000-0000-0000-0000000000d7",
            "role": "owner",
            "permissions": ["*"],
        }
        self.permission = patch(
            "app.backend.next_app.require_next_permission", return_value=self.actor
        )
        self.permission.start()
        self.addCleanup(self.permission.stop)
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (id, username) VALUES (%s,%s) ON CONFLICT (id) DO NOTHING",
                    (self.actor["id"], f"{PREFIX}-actor-{self.tag}"),
                )
                cur.execute(
                    """
                    INSERT INTO movies (id, public_id, title, metadata)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (
                        self.movie_id,
                        f"{PREFIX}-{self.tag}",
                        "Artwork Lock Example",
                        Jsonb(
                            {
                                # What "set primary" leaves behind: the pin, and
                                # the URL it pinned. Plus an unrelated field lock
                                # that must survive every write below.
                                "poster_url": "https://image.example/pinned-poster.jpg",
                                "poster_locked": True,
                                "field_locks": ["title"],
                            }
                        ),
                    ),
                )
            conn.commit()
        # The poster the user picked, the one they did not, and a backdrop whose
        # own provenance is a real upload rather than a pin.
        self.pinned = self.add_asset(
            kind="poster",
            primary=True,
            metadata={
                "lockedPrimary": True,
                "userSelectedPrimary": True,
                "source": "manual_selection",
                "width": 1000,
            },
        )
        self.alternative = self.add_asset(kind="poster", primary=False, metadata={"source": "tmdb"})
        self.uploaded = self.add_asset(
            kind="backdrop",
            primary=True,
            metadata={"userSelectedPrimary": True, "source": "upload"},
        )

    def connect(self):
        return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)

    def add_asset(self, *, kind, primary, metadata, provider_id="tmdb", sort_order=None):
        media_id = uuid.uuid4()
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO media_assets (id, kind, variant, storage_backend, storage_key, source_url, provider_id, sha256, metadata)
                    VALUES (%s, %s, 'original', 'remote', %s, %s, %s, %s, %s)
                    """,
                    (
                        media_id,
                        kind,
                        f"{PREFIX}/{self.tag}/{media_id}",
                        f"https://image.example/{PREFIX}/{self.tag}/{media_id}.jpg",
                        provider_id,
                        f"{PREFIX}-{media_id.hex}",
                        Jsonb(metadata),
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO entity_media (entity_type, entity_id, media_id, role, is_primary, sort_order)
                    VALUES ('movie', %s, %s, %s, %s, %s)
                    """,
                    (
                        self.movie_id,
                        media_id,
                        kind,
                        primary,
                        sort_order if sort_order is not None else (0 if primary else 1),
                    ),
                )
            conn.commit()
        return media_id

    def tearDown(self):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM entity_media WHERE entity_type='movie' AND entity_id=%s", (self.movie_id,))
                cur.execute("DELETE FROM movies WHERE id=%s", (self.movie_id,))
                cur.execute("DELETE FROM media_assets WHERE storage_key LIKE %s", (f"{PREFIX}/{self.tag}/%",))
            conn.commit()

    # -- helpers ----------------------------------------------------------

    def put_locks(self, locks):
        got = self.client.put(
            f"/api/next/movies/{self.movie_id}/field-locks",
            data=json.dumps({"fieldLocks": locks}),
            content_type="application/json",
        )
        self.assertEqual(got.status_code, 200, got.get_data(as_text=True))
        return got.get_json()

    def movie_metadata(self):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT metadata FROM movies WHERE id=%s", (self.movie_id,))
                return cur.fetchone()["metadata"]

    def asset(self, media_id):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT ma.metadata, em.is_primary
                    FROM media_assets ma
                    JOIN entity_media em ON em.media_id = ma.id
                    WHERE ma.id=%s AND em.entity_type='movie' AND em.entity_id=%s
                    """,
                    (media_id, self.movie_id),
                )
                return cur.fetchone()


class ArtworkLockPinRouteTests(_ArtworkLockFixture):
    # -- the reported defect ----------------------------------------------

    def test_unlocking_clears_the_pin_set_by_choosing_a_primary_poster(self):
        # "title" stays locked: this is an unlock of the poster, nothing else.
        self.assertEqual(self.put_locks(["title"])["fieldLocks"], ["title"])

        metadata = self.movie_metadata()
        self.assertFalse(metadata["poster_locked"], "the §4.8b pin must be cleared, not left standing")
        self.assertEqual(metadata["field_locks"], ["title"], "an unrelated field lock must survive")

        pinned = self.asset(self.pinned)
        for flag in ("lockedPrimary", "locked_primary", "userSelectedPrimary", "user_selected_primary"):
            self.assertNotIn(flag, pinned["metadata"], f"{flag} keeps has_locked_primary_media() locked")
        self.assertNotIn(
            "source",
            pinned["metadata"],
            "`manual_selection` is written by the pin and by nothing else, so it goes with it",
        )

    def test_unlocking_keeps_the_chosen_poster_chosen(self):
        """Unlock means "stop protecting it", never "stop using it"."""
        self.put_locks([])

        self.assertEqual(
            self.movie_metadata()["poster_url"],
            "https://image.example/pinned-poster.jpg",
            "the pinned URL is the poster on the shelf -- unlocking must not clear it",
        )
        self.assertTrue(self.asset(self.pinned)["is_primary"], "the chosen poster stays primary")
        self.assertEqual(self.asset(self.pinned)["metadata"].get("width"), 1000, "unrelated asset metadata survives")
        self.assertIsNotNone(self.asset(self.alternative), "no artwork row is removed")
        self.assertEqual(self.asset(self.alternative)["metadata"], {"source": "tmdb"}, "other posters are untouched")

    def test_unlocking_preserves_a_real_provenance(self):
        """`upload` says where the file came from; only the pin's own keys go."""
        self.put_locks([])

        backdrop = self.asset(self.uploaded)
        self.assertEqual(backdrop["metadata"].get("source"), "upload", "a user's own file keeps its provenance")
        self.assertNotIn("userSelectedPrimary", backdrop["metadata"], "but its pin flag is still cleared")

    def test_locking_writes_the_pin_the_badge_and_the_refresh_guards_read(self):
        self.put_locks([])
        self.assertFalse(self.movie_metadata()["poster_locked"])

        self.put_locks(["poster"])
        metadata = self.movie_metadata()
        self.assertTrue(metadata["poster_locked"], "locking must pin, or a refresh replaces the poster anyway")
        self.assertEqual(metadata["field_locks"], ["poster"])
        self.assertFalse(metadata["backdrop_locked"], "locking the poster must not pin the backdrop")


class UnlockRestoresTheSourceDefaultTests(_ArtworkLockFixture):
    """Releasing a pin hands the primary place back to the catalogue's cover.

    Unlocking a poster the operator chose means the poster they chose stops
    being the poster. Leaving it primary-but-unprotected satisfied the lock
    flags and nothing the operator asked for: the film still showed their pick
    until some later refresh happened to replace it.

    The candidate is picked by the precedence `apply_media_update` already
    applies, so the gallery and the refresh cannot disagree about which image is
    this film's own.
    """

    def test_unlocking_makes_the_source_cover_primary_again(self):
        movievault = self.add_asset(
            kind="poster", primary=False, metadata={"source": "movievault_v2"},
            provider_id="movievault_v2", sort_order=5,
        )
        # The operator pins their own pick, displacing the catalogue cover.
        got = self.client.post(
            f"/api/next/movies/{self.movie_id}/media/primary",
            data=json.dumps({"mediaId": str(self.alternative), "kind": "poster"}),
            content_type="application/json",
        )
        self.assertEqual(got.status_code, 200, got.get_data(as_text=True))
        self.assertTrue(self.asset(self.alternative)["is_primary"])

        self.put_locks([])

        self.assertTrue(self.asset(movievault)["is_primary"], "the MovieVault cover must come back")
        self.assertFalse(self.asset(self.alternative)["is_primary"], "their pick stops being the poster")
        self.assertIn(
            str(movievault),
            self.movie_metadata()["poster_url"],
            "`poster_url` is the shelf cover and has to follow the primary",
        )
        self.assertIsNotNone(self.asset(self.alternative), "their pick stays in the gallery as an option")

    def test_movievault_wins_over_another_provider(self):
        movievault = self.add_asset(
            kind="poster", primary=False, metadata={}, provider_id="movievault_v2", sort_order=9,
        )
        self.add_asset(kind="poster", primary=False, metadata={}, provider_id="tmdb", sort_order=2)
        self.client.post(
            f"/api/next/movies/{self.movie_id}/media/primary",
            data=json.dumps({"mediaId": str(self.alternative), "kind": "poster"}),
            content_type="application/json",
        )

        self.put_locks([])

        self.assertTrue(
            self.asset(movievault)["is_primary"],
            "MovieVault leads the artwork rule even on a higher sort_order",
        )

    def test_an_operators_own_upload_is_not_a_source_default(self):
        """A film whose only other artwork is theirs has nothing to fall back to."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE media_assets SET metadata = %s WHERE id = ANY(%s)",
                    (Jsonb({"source": "upload"}), [self.pinned, self.alternative]),
                )
            conn.commit()
        self.client.post(
            f"/api/next/movies/{self.movie_id}/media/primary",
            data=json.dumps({"mediaId": str(self.alternative), "kind": "poster"}),
            content_type="application/json",
        )

        self.put_locks([])

        self.assertTrue(
            self.asset(self.alternative)["is_primary"],
            "with no catalogue cover to return to, their image is left as the poster",
        )

    def test_locking_the_backdrop_does_not_unpin_the_poster(self):
        """The bug the complete-set write hid.

        `field_locks` is written whole, but a kind pinned by "set primary" is
        locked without appearing in it. Sending only what the list holds
        therefore released the other kind: locking the backdrop silently
        unpinned the poster and handed its place back. The client now seeds the
        set from the real lock state, which is what this drives.
        """
        self.client.post(
            f"/api/next/movies/{self.movie_id}/media/primary",
            data=json.dumps({"mediaId": str(self.alternative), "kind": "poster"}),
            content_type="application/json",
        )
        self.assertTrue(self.movie_metadata()["poster_locked"])

        # What the UI now sends when the backdrop button is pressed: every kind
        # that is really locked, not just the ones already in `field_locks`.
        self.put_locks(["poster", "backdrop"])

        self.assertTrue(self.movie_metadata()["poster_locked"], "the poster pin must survive")
        self.assertTrue(self.asset(self.alternative)["is_primary"], "and the poster must not move")

    def test_a_caller_that_never_pinned_cannot_move_the_poster(self):
        """Re-election needs the pin to have been set, not merely absent."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE movies SET metadata = metadata - 'poster_locked' WHERE id=%s",
                    (self.movie_id,),
                )
            conn.commit()
        movievault = self.add_asset(
            kind="poster", primary=False, metadata={}, provider_id="movievault_v2", sort_order=7,
        )

        self.put_locks(["title"])

        self.assertFalse(
            self.asset(movievault)["is_primary"],
            "an unrelated field-lock write must not re-elect artwork it was never told about",
        )
        self.assertTrue(self.asset(self.pinned)["is_primary"], "the primary stays where it was")


class EditFormKeepsTheStoresInStepTests(_ArtworkLockFixture):
    """The movie edit form was the one writer of `field_locks` that did not.

    `write_movie_edit_record` merges a metadata patch that carries
    `field_locks`, so the pin and the lock list drifted apart again on every
    save. Wiring the sync in is only half of it: the form submits the list
    whole, and a poster pinned by "set primary" does not appear in it, so the
    form has to carry the pin too -- otherwise fixing the writer would make an
    ordinary title edit release somebody's poster.
    """

    def patch_movie(self, body):
        got = self.client.patch(
            f"/api/next/movies/{self.movie_id}",
            data=json.dumps(body),
            content_type="application/json",
        )
        self.assertEqual(got.status_code, 200, got.get_data(as_text=True))
        return got.get_json()

    def test_an_ordinary_edit_carrying_the_pin_leaves_the_poster_alone(self):
        self.client.post(
            f"/api/next/movies/{self.movie_id}/media/primary",
            data=json.dumps({"mediaId": str(self.alternative), "kind": "poster"}),
            content_type="application/json",
        )
        # What the form now submits: the pin folded into the lock list.
        self.patch_movie({"title": "Renamed", "fieldLocks": ["title", "poster"]})

        self.assertTrue(self.movie_metadata()["poster_locked"], "the pin must survive a title edit")
        self.assertTrue(self.asset(self.alternative)["is_primary"], "and the poster must not move")

    def test_clearing_the_lock_through_the_form_releases_the_pin_too(self):
        self.client.post(
            f"/api/next/movies/{self.movie_id}/media/primary",
            data=json.dumps({"mediaId": str(self.alternative), "kind": "poster"}),
            content_type="application/json",
        )
        self.patch_movie({"title": "Renamed", "fieldLocks": []})

        metadata = self.movie_metadata()
        self.assertFalse(metadata["poster_locked"], "the form is a writer of the lock like any other")
        self.assertNotIn("lockedPrimary", self.asset(self.alternative)["metadata"])


class SyncPinMarkerCarriesTheOtherStoresTests(_ArtworkLockFixture):
    """The fourth writer: a §4.8b pin marker pushed over sync.

    `apply_pin_marker_writes` folds `posterIsPinned` onto `{kind}_locked` and
    stopped there, so the sync path wrote one of the pin's three stores. A
    mobile client unpinning a poster cleared the flag the badge reads and left
    `lockedPrimary` / `userSelectedPrimary` on the asset: `has_locked_primary_media`
    stayed true, the refresh guard stayed shut, and the catalogue cover never
    came back. The same user action would have behaved one way on the web and
    another on iOS and Android.
    """

    def push(self, payload, *, mutation_id):
        with self.connect() as conn:
            result = next_app.apply_movie_upsert(
                conn,
                client_id=f"{PREFIX}-device",
                idem_key=f"{PREFIX}-{self.tag}-{mutation_id}",
                mutation={
                    "clientMutationId": mutation_id,
                    "clientEntityId": f"{PREFIX}-client-{mutation_id}",
                    "entityId": str(self.movie_id),
                    "payload": payload,
                },
            )
            conn.commit()
        return result

    def test_unpinning_over_sync_lands_where_a_web_unlock_lands(self):
        movievault = self.add_asset(
            kind="poster", primary=False, metadata={}, provider_id="movievault_v2", sort_order=6,
        )
        self.client.post(
            f"/api/next/movies/{self.movie_id}/media/primary",
            data=json.dumps({"mediaId": str(self.alternative), "kind": "poster"}),
            content_type="application/json",
        )

        self.push({"title": "Artwork Lock Example", "metadata": {"posterIsPinned": False}},
                  mutation_id="unpin")

        self.assertFalse(self.movie_metadata()["poster_locked"])
        self.assertNotIn(
            "lockedPrimary",
            self.asset(self.alternative)["metadata"],
            "the asset-level pin is the store that kept the refresh guard shut",
        )
        self.assertTrue(
            self.asset(movievault)["is_primary"],
            "and the catalogue cover comes back, exactly as it does on the web",
        )

    def test_pinning_over_sync_marks_the_primary_asset(self):
        # Start from genuinely unpinned, or the fixture's own flags would make
        # this pass without the sync path writing anything.
        self.put_locks([])
        self.assertNotIn("lockedPrimary", self.asset(self.pinned)["metadata"])

        self.push({"title": "Artwork Lock Example", "metadata": {"posterIsPinned": True}},
                  mutation_id="pin")

        self.assertTrue(self.movie_metadata()["poster_locked"])
        self.assertTrue(
            self.asset(self.pinned)["metadata"].get("lockedPrimary"),
            "a pin the clients can read back has to reach the asset too, or the "
            "refresh guard never sees it",
        )

    def test_a_client_that_states_no_marker_changes_no_store(self):
        """Presence-keyed: a build predating §4.8b must not unpin a collection."""
        self.client.post(
            f"/api/next/movies/{self.movie_id}/media/primary",
            data=json.dumps({"mediaId": str(self.alternative), "kind": "poster"}),
            content_type="application/json",
        )

        self.push({"title": "Renamed by an old client"}, mutation_id="silent")

        self.assertTrue(self.movie_metadata()["poster_locked"], "the pin must survive")
        self.assertTrue(
            self.asset(self.alternative)["metadata"].get("lockedPrimary"),
            "and so must the asset-level store",
        )
        self.assertTrue(self.asset(self.alternative)["is_primary"], "and the poster must not move")


class ArtworkLockButtonSourceTests(unittest.TestCase):
    """The button has to read the pin it is offering to remove."""

    @classmethod
    def setUpClass(cls):
        with open(NEXT_VIEWS_UI_PATH, encoding="utf-8") as handle:
            cls.source = handle.read()

    def body(self, start_marker, end_marker):
        start = self.source.index(start_marker)
        return self.source[start : self.source.index(end_marker, start)]

    def test_the_pin_reader_matches_the_keys_the_badge_reads(self):
        body = self.body("function movieArtworkPinned(detail, kind)", "function artworkLockState")
        for key in ("primary_artwork_locked", "artwork_locked", "${kind}_locked"):
            self.assertIn(key, body, "the button and the badge must not disagree about one poster")

    def test_the_lock_state_is_the_field_lock_or_the_pin(self):
        body = self.body("function artworkLockState(entity, kind)", "function reflectArtworkLockButtons")
        self.assertIn("movieArtworkPinned(activeDetailPayload, kind)", body)
        self.assertNotIn(
            "return movieArtworkLockSet(activeDetailPayload).has(kind);\n",
            body,
            "field_locks alone is the defect: a pinned poster is not in it",
        )

    def test_the_button_label_reflects_the_pin(self):
        body = self.body("function reflectArtworkLockButtons(detail, entity)", "async function toggleArtworkLock")
        self.assertIn("movieArtworkPinned(detail, kind)", body)

    def test_the_locked_badge_belongs_to_the_primary_alone(self):
        body = self.body("function artworkLockedState(asset, kind, metadata = {})", "function artworkLockBadgeHtml")
        self.assertIn("if (!asset?.is_primary) return false;", body,
                      "one pin painted 'Locked' on every card while only one image carried it")

    def test_the_card_offers_the_lock_of_the_poster_it_is_on(self):
        body = self.body("function openMovieArtworkActionsMenu(tile)", "function openArtworkActionSheet")
        self.assertIn('tile.dataset.artworkPrimary === "true"', body)
        self.assertIn('tile.dataset.artworkLocked === "true"', body)
        self.assertIn('toggleArtworkLock("movie", kind)', body)

    def test_the_edit_form_seeds_its_lock_set_from_the_pin(self):
        body = self.body("function movie_locked_fields_from_metadata(metadata)", "function renderMovieListState")
        self.assertIn('["poster", "backdrop"].forEach((kind) => {', body)
        self.assertIn("if (pinned && !fields.includes(kind)) fields.push(kind);", body,
                      "the form submits fieldLocks whole, so an omitted pin reads as an unlock")

    def test_the_toggle_sends_every_kind_that_is_really_locked(self):
        """`field_locks` is written whole, so an omitted kind is an unlock."""
        body = self.body("async function toggleArtworkLock(entity, kind)", "async function copyArtworkUrl")
        self.assertIn('["poster", "backdrop"].forEach((other) => {', body)
        self.assertIn('if (artworkLockState("movie", other)) locks.add(other);', body,
                      "omitting a kind pinned by 'set primary' unpinned it: locking the backdrop "
                      "released the poster")

    def test_the_toggle_derives_its_next_state_from_the_same_reading(self):
        body = self.body("async function toggleArtworkLock(entity, kind)", "async function copyArtworkUrl")
        self.assertIn('const nextLocked = !artworkLockState("movie", kind);', body)
        self.assertNotIn(
            "const nextLocked = !locks.has(kind);",
            body,
            "deriving it from field_locks made the first click a re-lock nobody could see",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
