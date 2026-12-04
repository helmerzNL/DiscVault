import base64
import io
import json
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from flask import Flask
from PIL import Image

try:
    from app.backend import next_photo_recognition as photo
except ModuleNotFoundError as exc:
    if exc.name != "app":
        raise
    import next_photo_recognition as photo


ADMIN = "/api/next/admin/photo-recognition"
RECOGNITION = "/api/next/photo-recognition"


def image_bytes(width=20, height=10):
    with io.BytesIO() as data:
        image = Image.new("RGB", (width, height))
        exif = image.getexif()
        exif[274] = 6  # Rotate 90 degrees clockwise.
        exif[315] = "private metadata"
        image.save(data, format="JPEG", exif=exif)
        return data.getvalue()


class PhotoNormalizationTests(unittest.TestCase):
    def test_strips_metadata_and_applies_orientation_and_size(self):
        normalized = photo._normalize_photo(image_bytes(2000, 1000))
        with Image.open(io.BytesIO(base64.b64decode(normalized))) as result:
            self.assertEqual(result.format, "JPEG")
            self.assertEqual(result.size, (900, 1800))
            self.assertFalse(result.getexif())

    def test_rejects_invalid_and_oversized_images(self):
        with patch.object(photo, "MAX_PHOTO_PIXELS", 100):
            for data in (b"not an image", image_bytes()):
                with self.subTest(data=data[:16]), self.assertRaises(photo.NextApiError) as raised:
                    photo._normalize_photo(data)
                self.assertEqual(raised.exception.code, "photo_ai_image")


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.context = Flask(__name__).app_context()
        self.context.push()
        self.addCleanup(self.context.pop)

    def test_vision_request_and_response_for_each_provider(self):
        result = '{"title":"Arrival","year":2016}'
        chat_reply = {"choices": [{"message": {"content": result}}]}
        cases = {
            "openrouter": ("https://openrouter.ai/api/v1/chat/completions", "Authorization", chat_reply),
            "openai": ("https://api.openai.com/v1/chat/completions", "Authorization", chat_reply),
            "anthropic": (
                "https://api.anthropic.com/v1/messages", "x-api-key",
                {"content": [{"type": "thinking", "thinking": "ignored"}, {"type": "text", "text": result}]},
            ),
            "gemini": (
                "https://generativelanguage.googleapis.com/v1beta/models/model:generateContent", "x-goog-api-key",
                {"candidates": [{"content": {"parts": [{"text": "ignored", "thought": True}, {"text": result}]}}]},
            ),
        }
        for provider, (endpoint, key_header, payload) in cases.items():
            with self.subTest(provider=provider), patch.object(photo.requests, "post") as send:
                reply = send.return_value.__enter__.return_value
                reply.status_code = 200
                reply.iter_content.return_value = [json.dumps(payload).encode()]
                match = photo._recognize({"provider": provider, "model": "model"}, "test-key", "custom instructions", "base64")
                self.assertEqual(match, {"title": "Arrival", "year": 2016})
                args, kwargs = send.call_args
                self.assertEqual(args, (endpoint,))
                self.assertIn("test-key", kwargs["headers"][key_header])
                self.assertFalse(kwargs["allow_redirects"])
                self.assertIn("custom instructions", json.dumps(kwargs["json"]))
                body = kwargs["json"]
                if provider in ("openrouter", "openai"):
                    self.assertEqual(body["messages"][1]["content"][1]["image_url"]["url"], "data:image/jpeg;base64,base64")
                elif provider == "anthropic":
                    self.assertEqual(body["messages"][0]["content"][1]["source"]["data"], "base64")
                else:
                    self.assertEqual(body["contents"][0]["parts"][1]["inlineData"]["data"], "base64")

    def test_unidentified_and_malformed_results_are_distinct(self):
        def chat(text):
            return {"choices": [{"message": {"content": text}}]}

        self.assertIsNone(photo._parse_result("openai", chat('```json\n{"title":null,"year":null}\n```')))
        for text in ('{"title":"Arrival","year":true}', '{"title":"Arrival\\u0000","year":null}', '{"title":"Arrival"}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                photo._parse_result("openai", chat(text))


class PhotoRecognitionRoutesTests(unittest.TestCase):
    def setUp(self):
        self.values = {}
        self.admin = Mock(return_value={"id": "admin"})
        self.user = Mock(return_value={"id": "user"})
        self.denied_tokens = Mock()
        self.conn = Mock()
        self.conn.cursor.return_value = nullcontext(Mock())
        self.connect = Mock(side_effect=lambda: nullcontext(self.conn))
        app = Flask(__name__)
        app.testing = True
        app.register_error_handler(photo.NextApiError, lambda err: ({"errorCode": err.code}, err.status_code))
        photo.register_photo_recognition_routes(
            app, connect=self.connect, require_admin=self.admin,
            require_permission=self.user, deny_api_token=self.denied_tokens,
        )
        self.client = app.test_client()
        for name, effect in {
            "_setting_value": lambda conn, key, default=None, **kw: self.values.get(key, default),
            "_set_setting": lambda conn, key, value, **kw: self.values.__setitem__(key, value),
            "_delete_setting": lambda conn, key: self.values.pop(key, None),
        }.items():
            patcher = patch.object(photo, name, side_effect=effect)
            self.addCleanup(patcher.stop)
            patcher.start()
        settings_module = photo._encrypt_secret_value.__module__
        patcher = patch(f"{settings_module}.key_encryption_secret", return_value="ephemeral-test-value")
        self.addCleanup(patcher.stop)
        patcher.start()

    def save_config(self):
        body = {
            "revision": "", "profiles": [
                {"id": "first", "provider": "openai", "model": "vision-one", "apiKey": "test-key"},
                {"id": "second", "provider": "openai", "model": "vision-two", "apiKey": "second-test-key"},
            ], "defaultProfile": "second", "prompts": [
                {"id": "first", "name": "First prompt", "text": "one"},
                {"id": "second", "name": "Second prompt", "text": "two"},
            ], "activePrompt": "second",
        }
        response = self.client.put(ADMIN, json=body)
        self.assertEqual(response.status_code, 200)
        return response.json

    def send_photo(self, provider="openai", data=None):
        return self.client.post(
            RECOGNITION, data=image_bytes() if data is None else data,
            headers={"X-DiscVault-AI-Provider": provider},
        )

    def test_saves_multiple_models_and_prompts_without_returning_keys(self):
        settings = self.save_config()
        self.assertEqual(len(settings["profiles"]), 2)
        self.assertTrue(all(profile["hasKey"] for profile in settings["profiles"]))
        self.assertNotIn("test-key", json.dumps(self.values))
        self.assertNotIn("Second prompt", json.dumps(self.values))
        self.assertNotIn("test-key", json.dumps(self.client.get(ADMIN).json))
        self.assertEqual(self.client.get(RECOGNITION).json, {"provider": "openai"})
        with patch.object(photo, "_recognize", return_value=None) as recognize:
            self.assertEqual(self.send_photo().json, {"match": None})
            profile, key, prompt, _ = recognize.call_args.args
            self.assertEqual((profile["model"], key, prompt), ("vision-two", "second-test-key", "two"))
            self.assertEqual(self.send_photo().status_code, 429)
            recognize.assert_called_once()

        edited = self.client.put(ADMIN, json={**settings, "activePrompt": "", "defaultProfile": "first"})
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(self.client.put(ADMIN, json=settings).status_code, 409)
        with patch.object(photo.time, "time", return_value=self.values[photo.RATE_KEY] + 4):
            with patch.object(photo, "_recognize", return_value={"title": "Arrival", "year": 2016}) as recognize:
                self.assertEqual(self.send_photo().json, {"match": {"title": "Arrival", "year": 2016}})
                self.assertEqual(recognize.call_args.args[1:3], ("test-key", photo.DEFAULT_PROMPT))

    def test_requirements_fail_before_sending_photo_to_provider(self):
        with patch.object(photo, "_recognize") as recognize:
            self.assertEqual(self.send_photo().status_code, 409)
            self.save_config()
            self.assertEqual(self.send_photo("gemini").json["errorCode"], "photo_ai_provider_changed")
            self.assertEqual(self.send_photo(data=b"x").status_code, 400)
            self.assertEqual(self.send_photo(data=b"x" * (photo.MAX_PHOTO_BYTES + 1)).status_code, 413)
            self.user.return_value = {"id": None}
            self.assertEqual(self.send_photo().status_code, 401)
            self.user.assert_called_with(self.conn, photo.ADD_PERMISSIONS)
            recognize.assert_not_called()
        self.admin.side_effect = photo.NextApiError("Admin required", 403)
        self.assertEqual(self.client.get(ADMIN).status_code, 403)

    def test_provider_change_cannot_reuse_another_providers_key(self):
        config = self.save_config()
        config["profiles"][0]["provider"] = "gemini"
        self.assertEqual(self.client.put(ADMIN, json=config).status_code, 400)
        self.assertEqual(self.client.get(ADMIN).json["profiles"][0]["provider"], "openai")

    def test_provider_failures_are_audited_without_provider_body_or_user_inputs(self):
        self.save_config()
        for reply_status, content, exception, reason in (
            (401, b'{"error":"untrusted-provider-message"}', None, "authentication"),
            (429, b'{"error":"untrusted-provider-message"}', None, "rate_limit"),
            (200, b'{"choices":[{"message":{"content":"untrusted-provider-message"}}]}', None, "invalid_response"),
            (None, b"", photo.requests.Timeout("private exception message"), "timeout"),
        ):
            with self.subTest(reason=reason):
                self.values.pop(photo.RATE_KEY, None)
                audit_transaction = Mock()
                audit_context = Mock()
                audit_context.__enter__ = Mock(return_value=audit_transaction)
                audit_context.__exit__ = Mock(return_value=False)
                self.connect.side_effect = [nullcontext(self.conn), nullcontext(self.conn), audit_context]
                with patch.object(photo, "audit_event") as audit, patch.object(photo.requests, "post") as send:
                    reply = send.return_value.__enter__.return_value
                    reply.status_code = reply_status
                    reply.iter_content.return_value = [content]
                    send.side_effect = exception
                    self.assertEqual(self.send_photo().status_code, 502)
                    audit.assert_called_once()
                    self.assertIs(audit.call_args.args[0], audit_transaction)
                    audit_context.__exit__.assert_called_once_with(None, None, None)
                    details = audit.call_args.kwargs
                    self.assertEqual(details["event_type"], "metadata.photo_recognition_failed")
                    self.assertEqual(details["actor"]["id"], "user")
                    self.assertEqual(details["metadata"], {
                        "provider": "openai", "reason": reason,
                        "upstreamStatus": reply_status if reply_status and reply_status != 200 else None,
                    })
                    self.assertIn("OpenAI", details["summary"])
                    for absent in ("untrusted-provider-message", "private exception message", "test-key"):
                        self.assertNotIn(absent, repr(details))

    def test_openrouter_error_envelope_can_report_quota_even_with_http_200(self):
        config = self.save_config()
        config["profiles"][1].update(provider="openrouter", model="owner/vision", apiKey="test-router-key")
        self.assertEqual(self.client.put(ADMIN, json=config).status_code, 200)
        with patch.object(photo, "audit_event") as audit, patch.object(photo.requests, "post") as send:
            reply = send.return_value.__enter__.return_value
            reply.status_code = 200
            reply.iter_content.return_value = [b'{"error":{"code":429,"message":"provider internals"}}']
            self.assertEqual(self.send_photo(provider="openrouter").status_code, 502)
            self.assertEqual(audit.call_args.kwargs["metadata"]["reason"], "rate_limit")
            self.assertNotIn("provider internals", repr(audit.call_args))


if __name__ == "__main__":
    unittest.main()
