"""An own cover scan sent to MovieVault, through the real route and table.

The unit tests next door pin the decisions against fakes. These pin the parts
only a database can show: that the unique triple really makes a repeated POST
the same send, that the worker finishes it with the `assetId` the route minted,
that the verdict is recorded once, and that the hourly guard counts what it
says it counts. MovieVault itself is replaced at the two network calls.
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

try:
    import psycopg
    from psycopg.rows import dict_row
except ModuleNotFoundError:
    psycopg = None
    dict_row = None

from PIL import Image

from app.backend import next_app
from app.backend import next_movievault_v2_assets as assets
from app.backend import next_worker
from app.backend.next_movievault_v2 import ASSET_CONTRIBUTION_JOB_TYPE, CONTRIBUTION_STATUS_JOB_TYPE
from app.backend.next_movievault_v2_contributions import CONTRIBUTION_ENABLED_KEY
from app.backend.next_settings_store import _set_setting


DATABASE_URL = os.environ.get("DATABASE_URL")
PREFIX = "mv-asset-test"


def _png(size, colour):
    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, "PNG")
    return buffer.getvalue()


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class AssetContributionPostgresTests(unittest.TestCase):
    def connect(self):
        return psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)

    def setUp(self):
        self.client = next_app.app.test_client()
        self.data_dir = tempfile.mkdtemp(prefix="mv-asset-")
        self.addCleanup(shutil.rmtree, self.data_dir, True)
        env = patch.dict(os.environ, {"DISCVAULT_LEGACY_DATA_DIR": self.data_dir})
        env.start()
        self.addCleanup(env.stop)

        self.movie_id = uuid.uuid4()
        self.release_id = uuid.uuid4()
        self.generation = uuid.uuid4()
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO movies (id, public_id, title, sort_title) VALUES (%s, %s, 'Heat', 'Heat')",
                (self.movie_id, f"{PREFIX}-{self.movie_id}"),
            )
            cur.execute(
                "INSERT INTO movie_identifiers (movie_id, provider_id, identifier, identifier_type) "
                "VALUES (%s, 'movievault_v2', %s, 'movie_id')",
                (self.movie_id, str(self.release_id)),
            )
            cur.execute("SELECT active_generation FROM movievault_v2_sync_state WHERE plugin_id = 'movievault_v2'")
            row = cur.fetchone()
            self.previous_generation = row["active_generation"] if row else None
            self.had_sync_state = row is not None
            cur.execute(
                """
                INSERT INTO movievault_v2_sync_state (plugin_id, origin, active_generation, status)
                VALUES ('movievault_v2', 'https://api.discvault.eu', %s, 'current')
                ON CONFLICT (plugin_id) DO UPDATE SET active_generation = EXCLUDED.active_generation
                """,
                (self.generation,),
            )
            cur.execute(
                """
                INSERT INTO movievault_v2_releases (
                    generation, release_id, film_id, canonical_title, release_title, edition, format, revision
                )
                VALUES (%s, %s, %s, 'Heat', 'Heat (4K Ultra HD)', 'Director''s Definitive Edition', '4K UHD', 3)
                """,
                (self.generation, self.release_id, uuid.uuid4()),
            )
            cur.execute("SELECT value FROM app_settings WHERE key = %s", (CONTRIBUTION_ENABLED_KEY,))
            setting = cur.fetchone()
            self.previous_switch = setting["value"] if setting else None
            conn.commit()
        self._switch(True)
        self.addCleanup(self._cleanup)

    def _switch(self, enabled):
        with self.connect() as conn:
            _set_setting(conn, CONTRIBUTION_ENABLED_KEY, enabled)
            conn.commit()

    def _cleanup(self):
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM movievault_v2_asset_contributions WHERE movie_id = %s OR release_id = %s",
                        (self.movie_id, self.release_id))
            cur.execute("DELETE FROM background_jobs WHERE job_type IN (%s, %s)",
                        (ASSET_CONTRIBUTION_JOB_TYPE, CONTRIBUTION_STATUS_JOB_TYPE))
            cur.execute("DELETE FROM movievault_v2_releases WHERE generation = %s", (self.generation,))
            if self.had_sync_state:
                cur.execute("UPDATE movievault_v2_sync_state SET active_generation = %s WHERE plugin_id = 'movievault_v2'",
                            (self.previous_generation,))
            else:
                cur.execute("DELETE FROM movievault_v2_sync_state WHERE plugin_id = 'movievault_v2'")
            if self.previous_switch is None:
                cur.execute("DELETE FROM app_settings WHERE key = %s", (CONTRIBUTION_ENABLED_KEY,))
            else:
                cur.execute("UPDATE app_settings SET value = %s WHERE key = %s",
                            (psycopg.types.json.Jsonb(self.previous_switch), CONTRIBUTION_ENABLED_KEY))
            cur.execute("DELETE FROM entity_media WHERE entity_type = 'movie' AND entity_id = %s", (self.movie_id,))
            cur.execute("DELETE FROM media_assets WHERE storage_key LIKE %s", ("media/scans/%",))
            cur.execute("DELETE FROM movies WHERE id = %s", (self.movie_id,))
            conn.commit()

    def _upload(self, label, size=(700, 1000), colour=(90, 20, 30)):
        response = self.client.post(
            f"/api/next/movies/{self.movie_id}/images",
            data={"file": (io.BytesIO(_png(size, colour)), "scan.png"), "label": label},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201, response.data[:300])
        return response.get_json()["mediaId"]

    def _route(self, media_id):
        return f"/api/next/movies/{self.movie_id}/images/{media_id}/movievault-contribution"

    def _rows(self):
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM movievault_v2_asset_contributions WHERE movie_id = %s", (self.movie_id,))
            return cur.fetchall()

    def _jobs(self, job_type):
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM background_jobs WHERE job_type = %s ORDER BY created_at", (job_type,))
            return cur.fetchall()

    # --- the route ----------------------------------------------------------

    def test_get_names_the_release_and_the_check(self):
        media_id = self._upload("front")
        payload = self.client.get(self._route(media_id)).get_json()
        self.assertEqual(payload["assetType"], "front_cover")
        self.assertEqual(payload["offer"], {"available": True, "reason": None})
        self.assertEqual(payload["release"]["releaseId"], str(self.release_id))
        self.assertEqual(payload["release"]["title"], "Heat (4K Ultra HD)")
        self.assertEqual(payload["release"]["format"], "4K UHD")
        self.assertEqual((payload["check"]["width"], payload["check"]["height"]), (700, 1000))
        self.assertTrue(payload["check"]["passes"])
        self.assertIsNone(payload["contribution"])

    def test_a_repeated_post_is_the_same_send(self):
        media_id = self._upload("back")
        first = self.client.post(self._route(media_id), json={"confirmedOriginal": True})
        self.assertEqual(first.status_code, 202, first.data[:300])
        second = self.client.post(self._route(media_id), json={"confirmedOriginal": True})
        self.assertEqual(second.status_code, 202)
        self.assertTrue(first.get_json()["queued"])
        self.assertFalse(second.get_json()["queued"])
        self.assertEqual(first.get_json()["contribution"]["assetId"], second.get_json()["contribution"]["assetId"])
        self.assertEqual(first.get_json()["contribution"]["assetType"], "back_cover")
        self.assertEqual(len(self._rows()), 1)
        self.assertEqual(len(self._jobs(ASSET_CONTRIBUTION_JOB_TYPE)), 1)

    def test_a_spine_is_not_a_cover(self):
        media_id = self._upload("spine")
        self.assertEqual(self.client.get(self._route(media_id)).get_json()["offer"]["reason"], "not_a_cover")
        response = self.client.post(self._route(media_id), json={"confirmedOriginal": True})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["errorCode"], "not_a_cover")
        self.assertEqual(self._rows(), [])

    def test_a_landscape_scan_is_refused_before_anything_is_sent(self):
        media_id = self._upload("front", size=(1000, 700))
        response = self.client.post(self._route(media_id), json={"confirmedOriginal": True})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json()["errorCode"], "image_aspect_invalid")
        self.assertEqual(self._rows(), [])

    def test_the_owner_switch_off_refuses(self):
        media_id = self._upload("front")
        self._switch(False)
        response = self.client.post(self._route(media_id), json={"confirmedOriginal": True})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["errorCode"], "contribution_disabled")

    def test_the_hourly_guard_counts_new_sends(self):
        with self.connect() as conn, conn.cursor() as cur:
            for _ in range(assets.SENDS_PER_HOUR):
                cur.execute(
                    "INSERT INTO movievault_v2_asset_contributions (id, media_id, release_id, asset_type, asset_id, movie_id) "
                    "VALUES (%s, %s, %s, 'front_cover', %s, %s)",
                    (uuid.uuid4(), uuid.uuid4(), self.release_id, uuid.uuid4(), self.movie_id),
                )
            conn.commit()
        media_id = self._upload("front")
        response = self.client.post(self._route(media_id), json={"confirmedOriginal": True})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json()["errorCode"], "rate_limited")
        self.assertTrue(1 <= int(response.headers["Retry-After"]) <= 3600)

    # --- the worker ---------------------------------------------------------

    def test_the_worker_sends_both_legs_and_the_verdict_settles_once(self):
        media_id = self._upload("front")
        posted = self.client.post(self._route(media_id), json={"confirmedOriginal": True}).get_json()
        asset_id = posted["contribution"]["assetId"]
        job = self._jobs(ASSET_CONTRIBUTION_JOB_TYPE)[0]

        sent = {"submit": [], "upload": []}

        def fake_submit(conn, payload):
            sent["submit"].append(payload)
            return {"contributionId": "contribution_abc", "status": "pending", "duplicateOf": None}

        def fake_upload(conn, upload_asset_id, body):
            sent["upload"].append((upload_asset_id, body))
            return {"status": "processing"}

        with patch.object(next_worker, "submit_asset", side_effect=fake_submit), \
                patch.object(next_worker, "upload_asset", side_effect=fake_upload):
            result = next_worker.process_movievault_v2_asset_contribution(
                {"id": job["id"], "attempts": 0}, job["payload"], "test-worker"
            )

        self.assertEqual(result["outcome"], "uploaded")
        self.assertEqual(sent["submit"][0]["assetId"], asset_id)
        self.assertEqual(sent["submit"][0]["releaseId"], str(self.release_id))
        self.assertEqual(sent["upload"][0][0], asset_id)
        with Image.open(io.BytesIO(sent["upload"][0][1])) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (700, 1000))
            self.assertFalse(image.info.get("exif"))

        state = self.client.get(self._route(media_id)).get_json()["contribution"]
        self.assertEqual(state["contributionId"], "contribution_abc")
        self.assertEqual(state["status"], "pending")
        self.assertTrue(state["uploaded"])
        self.assertEqual(len(self._jobs(CONTRIBUTION_STATUS_JOB_TYPE)), 1)

        # Uploaded: a further POST returns the state and queues nothing.
        again = self.client.post(self._route(media_id), json={"confirmedOriginal": True}).get_json()
        self.assertFalse(again["queued"])
        self.assertEqual(len(self._jobs(ASSET_CONTRIBUTION_JOB_TYPE)), 1)

        poll = self._jobs(CONTRIBUTION_STATUS_JOB_TYPE)[0]
        self.assertEqual(poll["payload"].get("log"), "asset")
        announced = []
        with patch.object(next_worker, "read_contribution",
                          return_value={"contributionId": "contribution_abc", "status": "accepted"}), \
                patch.object(next_worker, "notify_asset_contribution_settled",
                             side_effect=lambda conn, settled: announced.append(settled)):
            for _ in range(2):
                next_worker.process_movievault_v2_contribution_status(
                    {"id": poll["id"], "attempts": 0}, poll["payload"], "test-worker"
                )
        # Polled twice, announced once: the update guards the transition.
        self.assertEqual(len(announced), 1)
        self.assertEqual(announced[0]["status"], "accepted")
        self.assertEqual(announced[0]["asset_type"], "front_cover")
        state = self.client.get(self._route(media_id)).get_json()["contribution"]
        self.assertEqual(state["status"], "accepted")
        self.assertTrue(state["settled"])


if __name__ == "__main__":
    unittest.main()
