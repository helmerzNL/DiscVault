"""An own cover scan sent to MovieVault through the server.

App-Guidance `contributing-own-photos-as-posters.md` §5b is the contract. What
these tests hold in place, each for the failure it prevents:

- **The payload and the key.** The idempotency key is taken over the payload,
  never the envelope; a key that moved with `sourceVersion` would turn the
  re-send after an upgrade into a second contribution of the same photograph.
- **The upload signature.** MovieVault verifies the exact bytes
  `asset-upload-1.<ts>.<nonce>.<assetId>.<sha256>`; one character off and every
  upload is a 401 that looks like a key problem.
- **No metadata leaves.** A phone photograph carries the GPS position of the
  user's home. The re-encode must drop it and everything like it.
- **The size and shape window, to the pixel.** Integer arithmetic, both ends
  inclusive, as MovieVault compares.
- **One contribution.** The same `assetId` on every attempt, leg 1 repeated
  until the upload has gone through, and an upload that already arrived read
  as arrived.
- **The route.** The permission it asks for, the confirmation it insists on,
  and that a repeated POST never queues a second send.
"""

import base64
import hashlib
import io
import json
import os
import sys
import unittest
import uuid
from unittest.mock import MagicMock, patch

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from PIL import Image

from app.backend import next_movievault_v2_assets as assets
from app.backend import next_movievault_v2_contributions as contributions
from app.backend.next_movievault_v2_contributions import MovieVaultContributionError

try:
    from app.backend.next_app import create_app
    from app.backend.next_common import NextApiError
except ModuleNotFoundError as exc:  # Local minimal test environments may omit Flask.
    if exc.name != "flask":
        raise
    create_app = None
    NextApiError = None


ASSET_ID = "6f1c4b6e-3f2a-4d7b-9c1e-2a5b8d9e0f11"
RELEASE_ID = "0b7d2c3e-1a4f-4e5d-8c6b-7a9e0d1f2a33"
MEDIA_ID = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
MOVIE_ID = "1d2c3b4a-5f6e-4d7c-8b9a-0f1e2d3c4b5a"


def _jpeg(width, height, *, exif=None, icc=None, comment=None):
    buffer = io.BytesIO()
    kwargs = {"quality": 90}
    if exif is not None:
        kwargs["exif"] = exif
    if icc is not None:
        kwargs["icc_profile"] = icc
    if comment is not None:
        kwargs["comment"] = comment
    Image.new("RGB", (width, height), (120, 30, 40)).save(buffer, "JPEG", **kwargs)
    return buffer.getvalue()


def _row(**overrides):
    row = {
        "id": uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001"),
        "media_id": uuid.UUID(MEDIA_ID),
        "movie_id": uuid.UUID(MOVIE_ID),
        "release_id": uuid.UUID(RELEASE_ID),
        "asset_type": "front_cover",
        "asset_id": uuid.UUID(ASSET_ID),
        "job_id": None,
        "contribution_id": None,
        "status": "queued",
        "uploaded": False,
        "last_error": None,
    }
    row.update(overrides)
    return row


class PayloadTests(unittest.TestCase):
    def test_payload_is_the_contract_shape_and_nothing_else(self):
        self.assertEqual(
            assets.asset_payload(_row()),
            {
                "assetId": ASSET_ID,
                "releaseId": RELEASE_ID,
                "assetType": "front_cover",
                "attestation": "original",
                "rightsAttestationVersion": "asset-rights-1",
                "license": "cc0-1.0",
            },
        )

    def test_a_back_travels_as_back_cover(self):
        self.assertEqual(assets.asset_payload(_row(asset_type="back_cover"))["assetType"], "back_cover")

    def test_only_front_and_back_are_covers(self):
        self.assertEqual(assets.asset_type_for_label("front"), "front_cover")
        self.assertEqual(assets.asset_type_for_label(" Back "), "back_cover")
        for label in ("spine", "insert", "disc", "other", "", None):
            self.assertIsNone(assets.asset_type_for_label(label), label)

    def test_envelope_is_contribution_1_asset_with_a_discvault_asset_reference(self):
        envelope = contributions.asset_envelope(assets.asset_payload(_row()))
        self.assertEqual(envelope["protocolVersion"], "contribution-1")
        self.assertEqual(envelope["entityType"], "asset")
        self.assertEqual(envelope["sourceClient"], "discvault")
        self.assertEqual(envelope["sourceReference"]["type"], "discvault_asset")
        self.assertRegex(envelope["sourceReference"]["key"], r"^as1\.[0-9a-f]{32}$")
        # The reference names nothing local: no media id, no film id.
        self.assertNotIn(MEDIA_ID, json.dumps(envelope))
        self.assertNotIn(MOVIE_ID, json.dumps(envelope))
        self.assertEqual(envelope["payload"], assets.asset_payload(_row()))

    def test_idempotency_key_is_derived_from_the_payload_only(self):
        payload = assets.asset_payload(_row())
        with patch.object(contributions, "backend_version", return_value="27.0.1"):
            first = contributions.asset_envelope(payload)["idempotencyKey"]
        with patch.object(contributions, "backend_version", return_value="28.4.0"):
            after_upgrade = contributions.asset_envelope(payload)["idempotencyKey"]
        self.assertEqual(first, after_upgrade)
        digest = hashlib.sha256(contributions.canonical_json(payload)).hexdigest()
        self.assertEqual(first, f"dv-as1-{digest[:56]}")
        other = contributions.asset_envelope(assets.asset_payload(_row(asset_type="back_cover")))
        self.assertNotEqual(first, other["idempotencyKey"])


class UploadSignatureTests(unittest.TestCase):
    def test_signed_bytes_are_exactly_the_contract_string(self):
        self.assertEqual(
            contributions.asset_upload_signed_bytes("2026-12-19T10:00:00Z", "nonce-abc", ASSET_ID, "ab" * 32),
            f"asset-upload-1.2026-12-19T10:00:00Z.nonce-abc.{ASSET_ID}.{'ab' * 32}".encode("utf-8"),
        )

    def test_upload_puts_the_body_signed_over_its_digest(self):
        private_pem, public_raw_b64 = contributions._generate_key_pair()
        settings = {
            contributions.TOKEN_KEY: "token-1",
            contributions.KEY_ID_KEY: "key-1",
            contributions.PRIVATE_KEY_KEY: private_pem,
        }
        body = _jpeg(700, 1000)
        captured = {}

        def fake_put(url, *, body, content_type, headers, timeout_seconds):
            captured.update(url=url, body=body, content_type=content_type, headers=headers)
            return 202, json.dumps({"assetId": ASSET_ID, "status": "processing"}).encode()

        with patch.object(contributions, "_setting_value", side_effect=lambda conn, key, default="", include_secret=False: settings.get(key, default)), \
                patch.object(contributions, "_decrypt_secret_value", side_effect=lambda value: value), \
                patch.object(contributions, "enforced_origin", return_value="https://api.discvault.eu"), \
                patch.object(contributions, "_http_put_binary", side_effect=fake_put):
            result = contributions.upload_asset(object(), ASSET_ID, body)

        self.assertEqual(result["status"], "processing")
        self.assertEqual(captured["url"], f"https://api.discvault.eu/v2/contributions/assets/{ASSET_ID}")
        self.assertEqual(captured["content_type"], "image/jpeg")
        self.assertIs(captured["body"], body)
        headers = captured["headers"]
        digest = hashlib.sha256(body).hexdigest()
        self.assertEqual(headers["X-Content-SHA256"], digest)
        self.assertEqual(headers["Authorization"], "Bearer token-1")
        self.assertEqual(headers["X-DiscVault-Key-Id"], "key-1")
        self.assertTrue(headers["X-DiscVault-Signature"].startswith("key-v1="))

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        def unb64(value):
            return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

        public_key = Ed25519PublicKey.from_public_bytes(unb64(public_raw_b64))
        signed = f"asset-upload-1.{headers['X-DiscVault-Timestamp']}.{headers['X-DiscVault-Nonce']}.{ASSET_ID}.{digest}"
        # Raises InvalidSignature when the bytes differ by anything at all.
        public_key.verify(unb64(headers["X-DiscVault-Signature"][len("key-v1="):]), signed.encode("utf-8"))


class MetadataStrippingTests(unittest.TestCase):
    def test_exif_gps_icc_and_comment_do_not_survive(self):
        exif = Image.Exif()
        exif[0x010F] = "PhoneMaker"  # Make
        exif[0x0110] = "PhoneModel"  # Model
        exif[0x8825] = {1: "N", 2: (52.0, 22.0, 0.0), 3: "E", 4: (4.0, 53.0, 0.0)}  # GPS
        source = _jpeg(700, 1000, exif=exif.tobytes(), icc=b"\x00" * 128, comment=b"taken at home")
        with Image.open(io.BytesIO(source)) as original:
            self.assertTrue(original.info.get("exif"))
            self.assertTrue(original.info.get("icc_profile"))

        clean, width, height = assets.strip_metadata(source)

        with Image.open(io.BytesIO(clean)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual((image.width, image.height), (700, 1000))
            self.assertFalse(image.info.get("exif"))
            self.assertFalse(image.info.get("icc_profile"))
            self.assertFalse(image.info.get("comment"))
            self.assertFalse(image.info.get("xmp"))
            self.assertEqual(len(image.getexif()), 0)
        self.assertNotIn(b"Exif\x00\x00", clean)
        self.assertNotIn(b"ICC_PROFILE", clean)
        self.assertNotIn(b"taken at home", clean)
        self.assertNotIn(b"PhoneMaker", clean)
        self.assertEqual((width, height), (700, 1000))

    def test_rotation_is_applied_before_the_tag_is_dropped(self):
        exif = Image.Exif()
        exif[0x0112] = 6  # rotate 90 CW: stored landscape, shown upright
        source = _jpeg(1000, 700, exif=exif.tobytes())
        clean, width, height = assets.strip_metadata(source)
        self.assertEqual((width, height), (700, 1000))
        with Image.open(io.BytesIO(clean)) as image:
            self.assertEqual(image.size, (700, 1000))

    def test_measure_reads_dimensions_after_rotation(self):
        import tempfile

        exif = Image.Exif()
        exif[0x0112] = 6
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as handle:
            handle.write(_jpeg(1000, 700, exif=exif.tobytes()))
        self.addCleanup(os.unlink, handle.name)
        from pathlib import Path

        self.assertEqual(assets.measure_image(Path(handle.name)), (700, 1000))

    def test_stored_path_must_stay_inside_the_data_directory(self):
        import tempfile
        from pathlib import Path

        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        (root / "media").mkdir()
        (root / "media" / "a.jpg").write_bytes(b"x")
        self.assertEqual(assets.stored_image_path(root, "media/a.jpg"), (root / "media" / "a.jpg").resolve())
        self.assertIsNone(assets.stored_image_path(root, "../etc/passwd"))
        self.assertIsNone(assets.stored_image_path(root, "media/missing.jpg"))
        self.assertIsNone(assets.stored_image_path(root, ""))


class ShapeBoundaryTests(unittest.TestCase):
    def test_minimum_sides(self):
        self.assertIsNone(assets.cover_shape_problem(600, 850))
        self.assertEqual(assets.cover_shape_problem(599, 850), "image_too_small")
        self.assertEqual(assets.cover_shape_problem(600, 849), "image_too_small")
        self.assertEqual(assets.cover_shape_problem(0, 0), "image_too_small")
        self.assertEqual(assets.cover_shape_problem(None, 1000), "image_too_small")

    def test_ratio_ends_are_inclusive(self):
        self.assertIsNone(assets.cover_shape_problem(620, 1000))  # exactly 0.62
        self.assertEqual(assets.cover_shape_problem(619, 1000), "image_aspect_invalid")
        self.assertIsNone(assets.cover_shape_problem(850, 1000))  # exactly 0.85
        self.assertEqual(assets.cover_shape_problem(851, 1000), "image_aspect_invalid")

    def test_landscape_and_square_are_refused(self):
        self.assertEqual(assets.cover_shape_problem(1225, 1000), "image_aspect_invalid")
        self.assertEqual(assets.cover_shape_problem(1000, 1000), "image_aspect_invalid")

    def test_the_wizard_case_crops_pass(self):
        self.assertIsNone(assets.cover_shape_problem(1000, 1225))  # Blu-ray / 4K UHD
        self.assertIsNone(assets.cover_shape_problem(1300, 1840))  # DVD

    def test_integer_arithmetic_at_a_boundary_floats_get_wrong(self):
        # 0.62 is not exact in binary; 31/50 is exactly 0.62 and must pass.
        self.assertIsNone(assets.cover_shape_problem(1550, 2500))


class SendSequenceTests(unittest.TestCase):
    def _run(self, row, *, submit_results, upload_results, image=None):
        calls = {"submit": [], "upload": [], "update": []}
        submit_iter = iter(submit_results)
        upload_iter = iter(upload_results)

        def submit(payload):
            calls["submit"].append(payload)
            result = next(submit_iter)
            if isinstance(result, BaseException):
                raise result
            return result

        def upload(asset_id, body):
            calls["upload"].append((asset_id, hashlib.sha256(body).hexdigest()))
            result = next(upload_iter)
            if isinstance(result, BaseException):
                raise result
            return result

        def update(**values):
            calls["update"].append(values)
            row.update({key: value for key, value in values.items()})

        source = image if image is not None else _jpeg(700, 1000)
        try:
            outcome = assets.run_send(row, read_image=lambda: source, submit=submit, upload=upload, update=update)
        except MovieVaultContributionError as exc:
            outcome = exc
        return outcome, calls

    def test_both_legs_in_order_with_the_stored_asset_id(self):
        row = _row()
        outcome, calls = self._run(
            row,
            submit_results=[{"contributionId": "contribution_1", "status": "pending"}],
            upload_results=[{"status": "processing"}],
        )
        self.assertEqual(outcome["outcome"], "uploaded")
        self.assertEqual(calls["submit"][0]["assetId"], ASSET_ID)
        self.assertEqual(calls["upload"][0][0], ASSET_ID)
        self.assertTrue(row["uploaded"])
        self.assertEqual(row["contribution_id"], "contribution_1")

    def test_an_interrupted_send_repeats_leg_1_and_keeps_the_asset_id(self):
        row = _row()
        first, calls_first = self._run(
            row,
            submit_results=[{"contributionId": "contribution_1", "status": "pending"}],
            upload_results=[MovieVaultContributionError("contribution_network_error", retryable=True)],
        )
        self.assertIsInstance(first, MovieVaultContributionError)
        self.assertFalse(row["uploaded"])
        self.assertEqual(row["status"], "pending")
        self.assertTrue(assets.needs_send(row))

        second, calls_second = self._run(
            row,
            submit_results=[{"contributionId": "contribution_1", "status": "pending"}],
            upload_results=[{"status": "processing"}],
        )
        self.assertEqual(second["outcome"], "uploaded")
        # Leg 1 again, with the identical payload: the same key upstream.
        self.assertEqual(calls_first["submit"], calls_second["submit"])
        self.assertEqual(calls_first["upload"][0], calls_second["upload"][0])
        self.assertEqual(row["contribution_id"], "contribution_1")
        self.assertFalse(assets.needs_send(row))

    def test_the_bytes_sent_are_the_same_on_every_attempt(self):
        row = _row()
        _, a = self._run(row, submit_results=[{"contributionId": "c", "status": "pending"}],
                         upload_results=[MovieVaultContributionError("rate_limited", retryable=True)])
        _, b = self._run(row, submit_results=[{"contributionId": "c", "status": "pending"}],
                         upload_results=[{"status": "processing"}])
        self.assertEqual(a["upload"][0][1], b["upload"][0][1])

    def test_an_upload_that_already_arrived_counts_as_uploaded(self):
        row = _row(status="pending", contribution_id="contribution_1")
        outcome, _ = self._run(
            row,
            submit_results=[{"contributionId": "contribution_1", "status": "pending"}],
            upload_results=[MovieVaultContributionError("asset_upload_closed", status=409)],
        )
        self.assertEqual(outcome["outcome"], "uploaded")
        self.assertTrue(row["uploaded"])

    def test_a_quality_refusal_upstream_ends_the_send(self):
        row = _row()
        outcome, _ = self._run(
            row,
            submit_results=[{"contributionId": "contribution_1", "status": "pending"}],
            upload_results=[MovieVaultContributionError("asset_resolution_too_low", status=422)],
        )
        self.assertIsInstance(outcome, MovieVaultContributionError)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["last_error"], "asset_resolution_too_low")
        self.assertFalse(assets.needs_send(row))

    def test_a_contribution_decided_before_the_upload_is_not_uploaded(self):
        row = _row()
        outcome, calls = self._run(
            row,
            submit_results=[{"contributionId": "contribution_1", "status": "rejected"}],
            upload_results=[],
        )
        self.assertEqual(outcome["outcome"], "closed")
        self.assertEqual(calls["upload"], [])

    def test_a_finished_send_sends_nothing(self):
        for row in (_row(uploaded=True, status="pending"), _row(status="accepted"), _row(status="failed")):
            outcome, calls = self._run(row, submit_results=[], upload_results=[])
            self.assertEqual(outcome["outcome"], "nothing_to_do")
            self.assertEqual(calls["submit"], [])

    def test_the_shape_is_checked_on_the_bytes_actually_sent(self):
        row = _row()
        outcome, calls = self._run(row, submit_results=[], upload_results=[], image=_jpeg(1000, 700))
        self.assertEqual(outcome, {"outcome": "refused", "error": "image_aspect_invalid"})
        self.assertEqual(calls["submit"], [])
        self.assertEqual(row["status"], "failed")

    def test_an_unreadable_file_is_unavailable(self):
        row = _row()
        outcome, calls = self._run(row, submit_results=[], upload_results=[], image=b"not an image")
        self.assertEqual(outcome["error"], "image_unavailable")
        self.assertEqual(calls["submit"], [])


class StateShapeTests(unittest.TestCase):
    def test_state_is_the_spec_shape(self):
        state = assets.contribution_state(_row(contribution_id="contribution_1", status="pending", uploaded=True))
        for key in ("assetId", "assetType", "releaseId", "contributionId", "status", "uploaded", "settled", "error"):
            self.assertIn(key, state)
        self.assertEqual(state["assetId"], ASSET_ID)
        self.assertFalse(state["settled"])
        self.assertIsNone(assets.contribution_state(None))
        self.assertTrue(assets.contribution_state(_row(status="rejected"))["settled"])


_ROUTE = f"/api/next/movies/{MOVIE_ID}/images/{MEDIA_ID}/movievault-contribution"


@unittest.skipIf(create_app is None, "Flask is not installed in this test environment")
class RouteTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()
        self.actor = {"id": "00000000-0000-0000-0000-0000000000c1", "permissions": ["collection.edit_all"]}
        self.conn = MagicMock()
        context = MagicMock()
        context.__enter__.return_value = self.conn
        context.__exit__.return_value = False
        self.offer = {
            "assetType": "front_cover",
            "release": {"releaseId": RELEASE_ID, "title": "Heat (4K)", "edition": None, "format": "4K UHD"},
            "check": {"width": 1000, "height": 1225, "passes": True, "reason": None},
            "reason": None,
        }
        self.existing = None
        self.created_rows = []
        self.patches = [
            patch("app.backend.next_app.connect", return_value=context),
            patch("app.backend.next_app.next_auth_effective_enabled", return_value=False),
            patch("app.backend.next_app.movie_entity", return_value={"id": MOVIE_ID, "metadata": {}}),
            patch("app.backend.next_app.actor_can_edit_visible_movie", return_value=True),
            patch("app.backend.next_app._scan_link_row", return_value={"id": MEDIA_ID, "label": "front", "storage_key": "k"}),
            patch("app.backend.next_app.owner_contribution_enabled", return_value=True),
            patch("app.backend.next_app.audit_event"),
            patch.object(assets, "evaluate_offer", side_effect=lambda conn, **kw: dict(self.offer)),
            patch.object(assets, "find_contribution", side_effect=lambda conn, **kw: self.existing),
            patch.object(assets, "recent_send_count", return_value=(0, 0)),
            patch.object(assets, "send_in_flight", return_value=False),
            patch.object(assets, "update_contribution"),
            patch.object(assets, "contribution_by_id", side_effect=lambda conn, row_id: None),
            patch.object(assets, "create_contribution", side_effect=self._create),
        ]
        self.require = patch("app.backend.next_app.require_next_permission", return_value=self.actor)
        self.jobs = patch("app.backend.next_app.create_background_job", return_value={"id": "job-1"})
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.require_mock = self.require.start()
        self.addCleanup(self.require.stop)
        self.jobs_mock = self.jobs.start()
        self.addCleanup(self.jobs.stop)

    def _create(self, conn, **kwargs):
        if self.existing is not None:
            return self.existing, False
        self.existing = _row(**{"submitted_by": kwargs.get("submitted_by")})
        self.created_rows.append(kwargs)
        return self.existing, True

    def _post(self, body=None):
        return self.client.post(_ROUTE, json={"confirmedOriginal": True} if body is None else body)

    def test_the_route_asks_for_collection_edit_all(self):
        self._post()
        self.assertEqual(self.require_mock.call_args.args[1], "collection.edit_all")
        self.client.get(_ROUTE)
        self.assertEqual(self.require_mock.call_args.args[1], "collection.edit_all")

    def test_without_the_permission_nothing_is_queued(self):
        self.require_mock.side_effect = NextApiError("Permission required: collection.edit_all", 403)
        resp = self._post()
        self.assertEqual(resp.status_code, 403)
        self.jobs_mock.assert_not_called()
        self.assertEqual(self.created_rows, [])

    def test_a_film_the_caller_cannot_edit_is_not_found(self):
        with patch("app.backend.next_app.actor_can_edit_visible_movie", return_value=False):
            resp = self._post()
        self.assertEqual(resp.status_code, 404)
        self.jobs_mock.assert_not_called()

    def test_the_confirmation_must_be_the_value_true(self):
        for body in ({}, {"confirmedOriginal": "true"}, {"confirmedOriginal": 1}, {"confirmedOriginal": False}):
            resp = self._post(body)
            self.assertEqual(resp.status_code, 400, body)
            self.assertEqual(resp.get_json()["errorCode"], "confirmation_required")
        self.jobs_mock.assert_not_called()

    def test_first_post_records_and_queues_one_send(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 202)
        payload = resp.get_json()
        self.assertTrue(payload["queued"])
        self.assertEqual(payload["contribution"]["assetId"], ASSET_ID)
        self.assertEqual(payload["contribution"]["assetType"], "front_cover")
        self.assertEqual(payload["contribution"]["releaseId"], RELEASE_ID)
        self.assertEqual(self.jobs_mock.call_count, 1)
        self.assertEqual(self.created_rows[0]["submitted_by"], self.actor["id"])
        # The job carries the row id, not the user: `submitted_by` stays here.
        job_payload = self.jobs_mock.call_args.kwargs["payload"]
        self.assertEqual(job_payload["assetContributionId"], str(self.existing["id"]))

    def test_a_repeated_post_while_the_send_runs_queues_nothing_more(self):
        self._post()
        with patch.object(assets, "send_in_flight", return_value=True):
            resp = self._post()
        self.assertEqual(resp.status_code, 202)
        self.assertFalse(resp.get_json()["queued"])
        self.assertEqual(resp.get_json()["contribution"]["assetId"], ASSET_ID)
        self.assertEqual(self.jobs_mock.call_count, 1)
        self.assertEqual(len(self.created_rows), 1)

    def test_a_repeated_post_after_an_interruption_finishes_the_same_send(self):
        self.existing = _row(status="pending", contribution_id="contribution_1", job_id="job-0")
        resp = self._post()
        self.assertTrue(resp.get_json()["queued"])
        self.assertEqual(resp.get_json()["contribution"]["contributionId"], "contribution_1")
        self.assertEqual(self.created_rows, [])

    def test_a_finished_send_is_returned_not_repeated(self):
        for row in (_row(status="pending", uploaded=True, contribution_id="c1"), _row(status="rejected", contribution_id="c1")):
            self.existing = row
            resp = self._post()
            self.assertEqual(resp.status_code, 202)
            self.assertFalse(resp.get_json()["queued"])
        self.jobs_mock.assert_not_called()

    def test_refusals_carry_their_codes(self):
        cases = {
            "not_a_cover": 409,
            "contribution_disabled": 403,
            "release_unresolved": 409,
            "image_unavailable": 409,
            "image_too_small": 422,
            "image_aspect_invalid": 422,
        }
        for code, status in cases.items():
            self.offer["reason"] = code
            resp = self._post()
            self.assertEqual(resp.status_code, status, code)
            self.assertEqual(resp.get_json()["errorCode"], code)
        self.jobs_mock.assert_not_called()

    def test_a_new_send_past_the_hourly_bucket_is_rate_limited(self):
        with patch.object(assets, "recent_send_count", return_value=(20, 1234)):
            resp = self._post()
            self.assertEqual(resp.status_code, 429)
            self.assertEqual(resp.get_json()["errorCode"], "rate_limited")
            self.assertEqual(resp.headers.get("Retry-After"), "1234")
            # Finishing a send already recorded does not count against it.
            self.existing = _row(status="pending", contribution_id="c1")
            resp = self._post()
            self.assertEqual(resp.status_code, 202)

    def test_demo_library_films_are_refused(self):
        with patch("app.backend.next_app.movie_entity", return_value={"id": MOVIE_ID, "metadata": {"demoLibrary": True}}), \
                patch("app.backend.next_app.is_demo_metadata", return_value=True):
            resp = self._post()
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.get_json()["errorCode"], "demo_library")

    def test_get_describes_the_offer_without_sending(self):
        resp = self.client.get(_ROUTE)
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(payload["assetType"], "front_cover")
        self.assertEqual(payload["offer"], {"available": True, "reason": None})
        self.assertEqual(payload["release"]["releaseId"], RELEASE_ID)
        self.assertTrue(payload["check"]["passes"])
        self.assertIsNone(payload["contribution"])
        self.jobs_mock.assert_not_called()

    def test_get_reports_why_it_is_not_offered(self):
        self.offer.update(assetType=None, release=None, reason="not_a_cover")
        payload = self.client.get(_ROUTE).get_json()
        self.assertEqual(payload["offer"], {"available": False, "reason": "not_a_cover"})

    def test_box_sets_and_series_have_no_such_route(self):
        for segment in ("containers", "series"):
            resp = self.client.get(f"/api/next/{segment}/{MOVIE_ID}/images/{MEDIA_ID}/movievault-contribution")
            self.assertEqual(resp.status_code, 404, segment)


class SheetSourceTests(unittest.TestCase):
    """The PWA half, in the source-text idiom the other UI tests here use.

    The behaviour was driven in Chromium against a real server while it was
    built; these pin the decisions that a later edit could undo silently.
    """

    @classmethod
    def setUpClass(cls):
        path = os.path.join(os.path.dirname(__file__), "..", "next_views_ui.py")
        with open(path, encoding="utf-8") as handle:
            source = handle.read()
        start = source.index("---- Send an own cover scan to MovieVault, through this server")
        cls.sheet = source[start:source.index("    function openOwnImageLabelMenu(tile) {", start)]
        menu_start = source.index("function openOwnImageActionsMenu(tile)")
        cls.menu = source[menu_start:source.index("function openOwnImageLabelMenu(tile)", menu_start)]

    def test_the_action_is_offered_only_for_a_film_front_or_back_to_an_editor(self):
        self.assertIn('entity === "movie" && (labelValue === "front" || labelValue === "back")', self.menu)
        self.assertIn('hasAnyPermission(["collection.edit_all"])', self.menu)

    def test_the_confirmation_starts_off_and_gates_the_send(self):
        self.assertIn("confirmed: false", self.sheet)
        self.assertIn("&& state.confirmed", self.sheet)
        self.assertIn('role="switch" data-contribute-confirm', self.sheet)

    def test_the_post_sends_the_confirmation_and_nothing_else(self):
        self.assertIn("JSON.stringify({confirmedOriginal: true})", self.sheet)
        self.assertIn("/movievault-contribution", self.sheet)

    def test_the_preview_is_the_bare_scan_without_a_case(self):
        self.assertNotIn("framer", self.sheet)
        self.assertNotIn(".svg(", self.sheet)
        self.assertIn('<img src="${escapeHtml(state.url)}"', self.sheet)

    def test_the_sheet_says_cc0_and_what_happens_next_for_both_sides(self):
        for key in ("ownImages.contribute.licence", "ownImages.contribute.nextFront", "ownImages.contribute.nextBack",
                    "ownImages.contribute.confirm", "ownImages.contribute.check"):
            self.assertIn(f'tNext("{key}"', self.sheet)


if __name__ == "__main__":
    unittest.main()
