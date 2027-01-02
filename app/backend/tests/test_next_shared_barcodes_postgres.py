"""Barcodes of a collection shared with MovieVault, against PostgreSQL.

What matters: nothing goes out without both consents, only numbers MovieVault does not know go
out, and everything that may no longer be shared is taken back.
"""

import json
import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

try:
    import psycopg
    from psycopg.rows import dict_row

    try:
        from app.backend import next_app
        from app.backend import next_shared_barcodes as shared
    except ModuleNotFoundError as exc:
        if exc.name != "app":
            raise
        import next_app
        import next_shared_barcodes as shared
except ModuleNotFoundError:
    psycopg = None

DATABASE_URL = os.environ.get("DATABASE_URL")
NOW = datetime.now(timezone.utc)
SETTINGS = (shared.contributions.CONTRIBUTION_ENABLED_KEY, shared.STATE_KEY) if psycopg else ()


def barcode(length=13):
    """A random valid number that does not start with 0."""
    body = "9" + "".join(str(uuid.uuid4().int % 10) for _ in range(length - 2))
    total = sum(int(digit) * (3 if index % 2 == 0 else 1) for index, digit in enumerate(reversed(body)))
    return body + str(-total % 10)


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class SharedBarcodePostgresTests(unittest.TestCase):
    def setUp(self):
        # Every test runs in one transaction that is rolled back.
        self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        self.generation = uuid.uuid4()
        self.execute("DELETE FROM app_settings WHERE key = ANY(%s)", list(SETTINGS))
        self.execute(f"DELETE FROM {shared.TABLE}")
        self.execute(f"DELETE FROM {shared.CONSENTS}")
        self.execute(
            "INSERT INTO movievault_v2_sync_state (plugin_id, origin, active_generation, status)"
            " VALUES ('movievault_v2', 'https://api.discvault.eu', %s, 'current')"
            " ON CONFLICT (plugin_id) DO UPDATE SET active_generation = EXCLUDED.active_generation",
            self.generation,
        )
        self.user = self.new_user()
        self.calls = []
        self.error = self.discs_error = None
        self.discs = []
        for name, value in (
            ("submit_shared_barcodes", self.submit),
            ("submit_shared_discs", self.submit_discs),
            ("registration_state", lambda conn: {"registered": True}),
        ):
            patcher = patch.object(shared.contributions, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def submit(self, conn, barcodes, *, withdraw=False):
        if self.error:
            raise self.error
        self.calls.append(("withdraw" if withdraw else "share", sorted(barcodes)))

    def submit_discs(self, conn, items):
        if self.discs_error:
            raise self.discs_error
        self.discs.extend(items)

    def execute(self, sql, *values):
        with self.conn.cursor() as cur:
            cur.execute(sql, values or None)
            return cur.fetchall() if cur.description else []

    def new_user(self):
        name = f"barcodes-{uuid.uuid4().hex[:12]}"
        return self.execute("INSERT INTO users (username) VALUES (%s) RETURNING id", name)[0]["id"]

    def film(self, code, *, user=None, days=3, metadata="{}"):
        public_id = f"barcodes-{uuid.uuid4()}"
        self.execute(
            "INSERT INTO movies (public_id, title, barcode, owner_id, created_at, metadata)"
            " VALUES (%s, 'Film', %s, %s, %s, %s::jsonb)",
            public_id, code, user or self.user, NOW - timedelta(days=days), metadata,
        )
        return code

    def allow(self, owner=True, user=True):
        shared._set_setting(self.conn, shared.contributions.CONTRIBUTION_ENABLED_KEY, owner)
        shared.set_consent(self.conn, self.user, user)

    def step(self, minutes=0):
        return shared.run_pass(self.conn, now=NOW + timedelta(minutes=minutes))

    def known(self, code):
        columns = {
            "generation": self.generation,
            "lookup_hash": shared._barcode_lookup_hashes(code)[0],
            "entity_type": "release",
            "entity_id": uuid.uuid4(),
            "source_type": "release_ean",
        }
        self.execute(
            f"INSERT INTO movievault_v2_lookup_hashes ({', '.join(columns)})"
            f" VALUES ({', '.join(['%s'] * len(columns))})",
            *columns.values(),
        )

    def test_nothing_leaves_without_both_consents(self):
        self.film(barcode())
        for owner, user in ((False, False), (True, False), (False, True)):
            self.allow(owner, user)
            self.assertEqual(self.step(), {"sent": 0, "withdrawn": 0, "discs": 0})
        self.assertEqual(self.calls, [])

    def test_only_settled_unknown_barcodes_of_this_user_go(self):
        unknown = self.film(barcode())
        upc = barcode(12)
        self.film("0" + upc)
        self.known(self.film(barcode()))
        self.film(barcode(), user=self.new_user())
        self.film(barcode(), days=0)
        self.film(barcode(), metadata='{"demo_library": true}')
        self.film("1234567890123")
        self.film("ABC")
        box = barcode()
        for kind, code in (("box_set", box), ("vault", barcode())):
            self.execute(
                "INSERT INTO containers (public_id, container_type, title, barcode, owner_id, created_at)"
                " VALUES (%s, %s, 'Box', %s, %s, %s)",
                f"barcodes-{uuid.uuid4()}", kind, code, self.user, NOW - timedelta(days=3),
            )
        self.allow()
        self.step()
        self.assertEqual(self.calls, [("share", sorted([unknown, upc, box]))])
        # What was sent is not sent again.
        self.step(minutes=60)
        self.assertEqual(len(self.calls), 1)

    def test_batches_are_spread_out(self):
        for _ in range(shared.BATCH + 5):
            self.film(barcode())
        self.allow()
        self.assertEqual(self.step()["sent"], shared.BATCH)
        self.assertEqual(self.step(minutes=5)["sent"], 0)
        self.assertEqual(self.step(minutes=30)["sent"], 5)

    def test_without_a_catalogue_nobody_can_tell_what_is_unknown(self):
        self.film(barcode())
        self.allow()
        self.execute("UPDATE movievault_v2_sync_state SET active_generation = NULL")
        self.assertEqual(self.step()["sent"], 0)
        self.assertIsNone(shared.overview(self.conn, self.user)["unknown"])

    def test_everything_that_may_no_longer_be_shared_is_taken_back(self):
        kept, removed = self.film(barcode()), self.film(barcode())
        self.allow()
        self.step()
        self.execute("UPDATE movies SET deleted_at = now() WHERE barcode = %s", removed)
        self.step(minutes=1)
        self.assertEqual(self.calls[-1], ("withdraw", [removed]))
        # A number MovieVault has learned meanwhile stays shared.
        self.known(kept)
        self.assertEqual(self.step(minutes=2)["withdrawn"], 0)
        for owner, user in ((True, False), (False, True)):
            with self.subTest(owner=owner, user=user):
                self.execute(f"INSERT INTO {shared.TABLE} (barcode) VALUES (%s) ON CONFLICT DO NOTHING", kept)
                self.allow(owner, user)
                self.step(minutes=3)
                self.assertEqual(self.calls[-1], ("withdraw", [kept]))
                self.assertEqual(shared._sent(self.conn), set())

    def test_a_barcode_somebody_else_still_shares_stays(self):
        # A film and a box set can carry the same number.
        code = self.film(barcode())
        other = self.new_user()
        self.execute(
            "INSERT INTO containers (public_id, container_type, title, barcode, owner_id, created_at)"
            " VALUES (%s, 'box_set', 'Box', %s, %s, %s)",
            f"barcodes-{uuid.uuid4()}", code, other, NOW - timedelta(days=3),
        )
        self.allow()
        shared.set_consent(self.conn, other, True)
        self.step()
        self.allow(user=False)
        self.assertEqual(self.step(minutes=1)["withdrawn"], 0)

    def test_a_failure_waits_and_loses_nothing(self):
        error = shared.contributions.MovieVaultContributionError
        self.film(barcode())
        self.allow()
        self.error = error("contribution_network_error", retryable=True)
        self.step()
        self.assertEqual(shared.overview(self.conn, self.user)["lastError"], "contribution_network_error")
        self.error = None
        self.assertEqual(self.step(minutes=30)["sent"], 0)
        self.assertEqual(self.step(minutes=61)["sent"], 1)
        self.assertIsNone(shared.overview(self.conn, self.user)["lastError"])
        for code, retryable in (("rate_limited", True), ("http_404", False)):
            self.assertEqual(shared._wait_after(error(code, retryable=retryable)), timedelta(days=1))

    def test_a_blocked_installation_stops(self):
        self.film(barcode())
        self.allow()
        self.error = shared.contributions.MovieVaultContributionError("instance_blocked")
        self.step()
        self.assertFalse(shared.contributions.owner_contribution_enabled(self.conn))

    def test_a_reset_withdraws_first(self):
        code = self.film(barcode())
        self.allow()
        self.step()
        self.assertTrue(shared.withdraw_all(self.conn))
        self.assertEqual(self.calls[-1], ("withdraw", [code]))
        self.assertEqual(shared._sent(self.conn), set())
        # The new identity shares again, at once.
        self.assertEqual(self.step()["sent"], 1)
        self.error = shared.contributions.MovieVaultContributionError("token_invalid")
        self.assertFalse(shared.withdraw_all(self.conn))
        self.assertEqual(shared._sent(self.conn), set())

    def test_no_identity_is_made_to_withdraw(self):
        self.execute(f"INSERT INTO {shared.TABLE} (barcode) VALUES (%s)", barcode())
        with patch.object(shared.contributions, "registration_state", return_value={"registered": False}):
            self.assertEqual(self.step()["withdrawn"], 1)
        self.assertEqual(self.calls, [])

    ENGLISH = {"languageCode": "en", "codec": "dts_hd_ma", "channels": "5.1", "immersiveFormat": None}
    DUTCH = {"languageCode": "nl", "codec": "dolby_digital", "channels": "2.0", "immersiveFormat": None}

    def specified(self, *tracks, source=None, count=None, discs=(), **film):
        """A film with audio tracks, and with discs that have their own."""
        code = self.film(barcode(), metadata=json.dumps({"import_source": source} if source else {}), **film)
        movie = self.execute("UPDATE movies SET disc_count = %s WHERE barcode = %s RETURNING id", count, code)[0]["id"]
        self.execute(
            "INSERT INTO movie_technical_specs (movie_id, audio_tracks) VALUES (%s, %s::jsonb)",
            movie, json.dumps(tracks),
        )
        for position, disc in enumerate(discs):
            self.execute(
                "INSERT INTO movie_discs (public_id, movie_id, sort_order, disc_type, disc_role, audio_tracks)"
                " VALUES (%s, %s, %s, %s, %s, %s::jsonb)",
                f"disc-{uuid.uuid4()}", movie, position, *disc[:2], json.dumps(disc[2]),
            )
        return code, movie

    def send_all(self):
        """The barcodes first, then what is on the discs, a step each."""
        self.step()
        self.step(minutes=30)
        return {item["barcode"]: item for item in self.discs}

    def test_what_is_on_the_discs_follows_the_barcode(self):
        plain, _ = self.specified(self.ENGLISH, self.DUTCH, count=2)
        split, _ = self.specified(
            self.ENGLISH, self.DUTCH,
            discs=[("uhd_bluray", "feature", [self.ENGLISH]), ("dvd", "bonus", [self.DUTCH])],
        )
        self.film(barcode())
        self.allow()
        self.step()
        self.assertEqual(self.discs, [])
        self.assertEqual(self.step(minutes=30)["discs"], 2)
        sent = {item["barcode"]: item for item in self.discs}
        self.assertEqual(
            sent[plain],
            {"barcode": plain, "origin": "own", "audioTracks": [self.ENGLISH, self.DUTCH], "discCount": 2},
        )
        self.assertEqual(
            sent[split]["discs"],
            [
                {"discType": "uhd_bluray", "discRole": "feature", "audioTracks": [self.ENGLISH]},
                {"discType": "dvd", "discRole": "bonus", "audioTracks": [self.DUTCH]},
            ],
        )
        self.assertEqual(sent[split]["discCount"], 2)

    def test_discs_are_sent_again_only_when_they_changed(self):
        _, movie = self.specified(self.ENGLISH)
        self.allow()
        self.send_all()
        self.assertEqual(self.step(minutes=60)["discs"], 0)
        self.execute(
            "UPDATE movie_technical_specs SET audio_tracks = %s::jsonb WHERE movie_id = %s",
            json.dumps([self.DUTCH]), movie,
        )
        # Not on every pass: the whole collection is looked through.
        self.assertEqual(self.step(minutes=90)["discs"], 0)
        self.assertEqual(self.step(minutes=130)["discs"], 1)
        self.assertEqual(self.discs[-1]["audioTracks"], [self.DUTCH])

    def test_what_cannot_be_told_in_full_or_came_from_a_source_stays_home(self):
        text, _ = self.specified("English (DTS-HD MA 5.1)", self.DUTCH, count=2)
        half, _ = self.specified(self.ENGLISH, discs=[("bluray", None, ["Commentary"]), ("dvd", None, [])])
        looked_up, movie = self.specified(self.ENGLISH, count=1)
        self.execute(
            "INSERT INTO metadata_plugins (id, name, version, manifest)"
            " VALUES ('test_source', 'Test', '1', '{}') ON CONFLICT DO NOTHING"
        )
        self.execute(
            "INSERT INTO metadata_field_provenance (entity_type, entity_id, field_name, plugin_id)"
            " VALUES ('movie', %s, 'audio_tracks', 'test_source')", movie,
        )
        self.allow()
        sent = self.send_all()
        self.assertEqual(sent[text], {"barcode": text, "origin": "own", "discCount": 2})
        self.assertEqual(sent[half], {"barcode": half, "origin": "own", "audioTracks": [self.ENGLISH]})
        self.assertEqual(sent[looked_up], {"barcode": looked_up, "origin": "own", "discCount": 1})

    def test_a_clz_import_waits_for_the_declaration(self):
        own, _ = self.specified(self.ENGLISH)
        clz, _ = self.specified(self.ENGLISH, source="import_clz_movies")
        other, _ = self.specified(self.ENGLISH, source="import_icollect")
        self.allow()
        self.assertEqual(set(self.send_all()), {own})
        self.assertEqual(sorted(self.calls[0][1]), sorted([own, clz, other]))
        state = shared.overview(self.conn, self.user)
        self.assertEqual((state["clzFilms"], state["ownCopies"]), (1, None))

        shared.set_consent(self.conn, self.user, True, True)
        self.assertEqual(self.step(minutes=60)["discs"], 1)
        self.assertEqual((self.discs[-1]["barcode"], self.discs[-1]["origin"]), (clz, "clz"))
        # The switch for sharing does not touch the declaration.
        shared.set_consent(self.conn, self.user, True)
        self.assertTrue(shared.overview(self.conn, self.user)["ownCopies"])

    def test_a_movievault_without_the_route_still_gets_barcodes(self):
        self.specified(self.ENGLISH)
        self.allow()
        self.discs_error = shared.contributions.MovieVaultContributionError("http_404", retryable=False)
        self.send_all()
        self.film(barcode())
        self.assertEqual(self.step(minutes=60)["sent"], 1)
        self.discs_error = None
        self.assertEqual(self.step(minutes=120)["discs"], 0)
        self.assertEqual(self.step(minutes=60 * 25)["discs"], 1)

    def test_a_request_stays_under_the_size_the_route_takes(self):
        for _ in range(4):
            self.specified(self.ENGLISH, self.DUTCH)
        self.allow()
        self.step()
        with patch.object(shared, "DISC_BYTES", 500):
            self.assertLess(self.step(minutes=30)["discs"], 4)

    def test_the_numbers_somebody_sees(self):
        self.film(barcode())
        self.known(self.film(barcode()))
        self.allow(owner=True, user=False)
        self.assertEqual(
            shared.overview(self.conn, self.user),
            {
                "available": True, "ownerAllows": True, "opensServer": False,
                "answered": True, "enabled": False, "clzFilms": 0, "ownCopies": None,
                "total": 2, "unknown": 1, "sent": 0, "lastError": None,
            },
        )

    def test_the_owner_answers_for_a_server_where_nobody_chose_yet(self):
        code = self.film(barcode())
        with patch.object(shared, "actor_or_instance_owner_id", lambda conn, actor=None: self.user):
            before = shared.overview(self.conn, self.user)
            self.assertEqual(
                (before["ownerAllows"], before["opensServer"], before["answered"]), (True, True, False)
            )
            # Unanswered is not a yes.
            self.assertEqual(self.step()["sent"], 0)
            client = self.client({"id": self.user, "role": "owner", "permissions": []})
            answer = client.put(self.URL, json={"enabled": True})
            self.assertEqual(answer.status_code, 200, answer.data)
            self.assertTrue(shared.contributions.owner_contribution_enabled(self.conn))
            self.assertEqual(self.step()["sent"], 1)
            self.assertEqual(self.calls, [("share", [code])])
            # Turned off on purpose: the question does not turn it on again.
            self.allow(owner=False, user=False)
            self.assertFalse(shared.overview(self.conn, self.user)["ownerAllows"])
            self.assertEqual(client.put(self.URL, json={"enabled": True}).status_code, 409)

    def test_a_member_cannot_open_the_server(self):
        member = self.new_user()
        with patch.object(shared, "actor_or_instance_owner_id", lambda conn, actor=None: (actor or {}).get("id") or self.user):
            self.assertFalse(shared.overview(self.conn, member)["ownerAllows"])
            client = self.client({"id": member, "role": "user", "permissions": []})
            self.assertEqual(client.put(self.URL, json={"enabled": True}).status_code, 409)

    URL = "/api/next/movievault/shared-barcodes"

    def client(self, actor):
        class Borrowed:
            """The route's own connection, inside this test's transaction."""

            def __enter__(inner):
                return self.conn

            def __exit__(inner, *_):
                return False

        flask_app = next_app.Flask("shared-barcodes")
        shared.register_shared_barcode_routes(flask_app, connect=Borrowed, api=next_app)
        flask_app.register_error_handler(
            next_app.NextApiError, lambda exc: ({"error": str(exc)}, exc.status_code)
        )
        patcher = patch.object(next_app, "require_next_authenticated_user", return_value=actor)
        patcher.start()
        self.addCleanup(patcher.stop)
        return flask_app.test_client()

    def test_route(self):
        client, url = self.client({"id": self.user, "role": "user", "permissions": []}), self.URL
        self.film(barcode())
        with self.subTest("off, on, off"):
            self.assertEqual(client.put(url, json={"enabled": True}).status_code, 409)
            self.allow(user=False)
            self.assertEqual(client.put(url, json={"enabled": "yes"}).status_code, 422)
            self.assertEqual(client.put(url, json={"enabled": True, "ownCopies": "yes"}).status_code, 422)
            answer = client.put(url, json={"enabled": True, "ownCopies": False})
            self.assertEqual(answer.status_code, 200, answer.data)
            self.assertTrue(answer.get_json()["sharedBarcodes"]["enabled"])
            self.assertIs(answer.get_json()["sharedBarcodes"]["ownCopies"], False)
            # Off always works, also after the owner's switch went off.
            self.allow(owner=False)
            self.assertFalse(client.put(url, json={"enabled": False}).get_json()["sharedBarcodes"]["enabled"])
        self.assertEqual(self.calls, [])


@unittest.skipUnless(psycopg is not None, "psycopg is not installed")
class SharedBarcodeWireTests(unittest.TestCase):
    def test_the_body_holds_numbers_and_nothing_else(self):
        wire = shared.contributions
        sent = []

        def http(url, *, body, headers, timeout_seconds):
            sent.append((url, body, headers))
            return 202, b'{"protocolVersion":"shared-barcodes-1","received":1}'

        private_key, _ = wire._generate_key_pair()
        with (
            patch.object(wire, "ensure_registration", return_value={"registered": True}),
            patch.object(wire, "_setting_value", return_value="key"),
            patch.object(wire, "_decrypt_secret_value", return_value=private_key),
            patch.object(wire, "_http", http),
        ):
            wire.submit_shared_barcodes(None, ["8717418530792"])
            wire.submit_shared_barcodes(None, ["8717418530792"], withdraw=True)
            wire.submit_shared_discs(None, [{"barcode": "8717418530792", "origin": "own", "discCount": 2}])
        self.assertEqual(sent[0][1], b'{"barcodes":["8717418530792"],"protocolVersion":"shared-barcodes-1"}')
        self.assertTrue(sent[0][0].endswith("/v2/contributions/barcodes"))
        self.assertTrue(sent[1][0].endswith("/v2/contributions/barcodes/withdraw"))
        self.assertIn("Authorization", sent[0][2])
        self.assertEqual(
            sent[2][1],
            b'{"items":[{"barcode":"8717418530792","discCount":2,"origin":"own"}],"protocolVersion":"shared-discs-1"}',
        )
        self.assertTrue(sent[2][0].endswith("/v2/contributions/discs"))


if __name__ == "__main__":
    unittest.main()
