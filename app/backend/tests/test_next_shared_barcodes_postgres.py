"""Barcodes of a collection shared with MovieVault, against PostgreSQL.

What matters: nothing goes out without both consents, only numbers MovieVault does not know go
out, and everything that may no longer be shared is taken back.
"""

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
        self.error = None
        for name, value in (
            ("submit_shared_barcodes", self.submit),
            ("registration_state", lambda conn: {"registered": True}),
        ):
            patcher = patch.object(shared.contributions, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def submit(self, conn, barcodes, *, withdraw=False):
        if self.error:
            raise self.error
        self.calls.append(("withdraw" if withdraw else "share", sorted(barcodes)))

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
            self.assertEqual(self.step(), {"sent": 0, "withdrawn": 0})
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

    def test_the_numbers_somebody_sees(self):
        self.film(barcode())
        self.known(self.film(barcode()))
        self.allow(owner=True, user=False)
        self.assertEqual(
            shared.overview(self.conn, self.user),
            {
                "available": True, "ownerAllows": True, "opensServer": False,
                "answered": True, "enabled": False,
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
            answer = client.put(url, json={"enabled": True})
            self.assertEqual(answer.status_code, 200, answer.data)
            self.assertTrue(answer.get_json()["sharedBarcodes"]["enabled"])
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
        self.assertEqual(sent[0][1], b'{"barcodes":["8717418530792"],"protocolVersion":"shared-barcodes-1"}')
        self.assertTrue(sent[0][0].endswith("/v2/contributions/barcodes"))
        self.assertTrue(sent[1][0].endswith("/v2/contributions/barcodes/withdraw"))
        self.assertIn("Authorization", sent[0][2])


if __name__ == "__main__":
    unittest.main()
