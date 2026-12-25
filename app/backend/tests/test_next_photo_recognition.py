import base64
import io
import json
import os
import shutil
import subprocess
import unittest
import uuid
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask
from PIL import Image
import psycopg
from psycopg.rows import dict_row

try:
    from app.backend import next_app
    from app.backend import next_photo_recognition as photo
except ModuleNotFoundError as exc:
    if exc.name != "app":
        raise
    import next_app
    import next_photo_recognition as photo


ADMIN = "/api/next/admin/photo-recognition"
RECOGNITION = "/api/next/photo-recognition"
NODE = shutil.which("node")
BARCODE_JS = Path(__file__).resolve().parents[1] / "next_views_import_barcodes.js"
DATABASE_URL = os.environ.get("DATABASE_URL")


def vision_reply(text):
    return {"choices": [{"message": {"content": text}}]}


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
                result = photo._recognize({"provider": provider, "model": "model"}, "test-key", "custom instructions", "base64")
                self.assertEqual(result, {"match": {"title": "Arrival", "year": 2016}})
                args, kwargs = send.call_args
                self.assertEqual(args, (endpoint,))
                self.assertIn("test-key", kwargs["headers"][key_header])
                self.assertFalse(kwargs["allow_redirects"])
                self.assertIn("custom instructions", json.dumps(kwargs["json"]))
                body = kwargs["json"]
                if provider in ("openrouter", "openai"):
                    self.assertEqual(body["messages"][1]["content"][1]["image_url"]["url"], "data:image/jpeg;base64,base64")
                    system = body["messages"][0]["content"]
                elif provider == "anthropic":
                    self.assertEqual(body["messages"][0]["content"][1]["source"]["data"], "base64")
                    system = body["system"]
                else:
                    self.assertEqual(body["contents"][0]["parts"][1]["inlineData"]["data"], "base64")
                    system = body["systemInstruction"]["parts"][0]["text"]
                self.assertEqual(system, photo.RESULT_INSTRUCTIONS)
                self.assertIn('"boxSet":null', system)

    def test_unidentified_and_malformed_results_are_distinct(self):
        self.assertEqual(
            photo._parse_result("openai", vision_reply('```json\n{"title":null,"year":null}\n```')),
            {"match": None},
        )
        for text in ('{"title":"Arrival","year":true}', '{"title":"Arrival\\u0000","year":null}', '{"title":"Arrival"}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                photo._parse_result("openai", vision_reply(text))

    def test_completion_limit_is_distinguished_from_invalid_json(self):
        partial = '{"title":"Arrival","year":2016,"discs":['
        chat_reply = {"choices": [{"finish_reason": "length", "message": {"content": partial}}]}
        cases = {
            "openrouter": chat_reply,
            "openai": chat_reply,
            "anthropic": {"stop_reason": "max_tokens", "content": [{"type": "text", "text": partial}]},
            "gemini": {"candidates": [{"finishReason": "MAX_TOKENS"}]},
        }
        for provider, payload in cases.items():
            with self.subTest(provider=provider), patch.object(photo.requests, "post") as send:
                reply = send.return_value.__enter__.return_value
                reply.status_code = 200
                reply.iter_content.return_value = [json.dumps(payload).encode()]
                with self.assertRaises(photo.ProviderFailure) as raised:
                    photo._recognize({"provider": provider, "model": "model"}, "test-key", "prompt", "base64")
                self.assertEqual(raised.exception.reason, "response_truncated")
                self.assertEqual(raised.exception.code, "photo_ai_answer")

    def test_anthropic_can_return_a_detailed_disc_breakdown(self):
        disc_specs = {
            "format": "uhd", "kind": "main",
            "specs": {"videoResolution": "2160p", "videoCodecs": ["hevc"], "hdr": ["hdr10", "dolby_vision"]},
            "audioTracks": [{"languageCode": code, "codec": "dolby_truehd", "channels": "7.1",
                             "immersiveFormat": "dolby_atmos"} for code in ("en", "nl", "de", "fr", "it", "es")],
            "subtitles": [{"languageCode": code, "subtitleType": "full"} for code in ("en", "nl", "de", "fr", "it", "es")],
        }
        text = json.dumps({"title": "Arrival", "year": 2016, "discs": [
            {"number": index, **disc_specs} for index in range(1, 13)
        ]}, separators=(",", ":"))

        def provider(_, **kwargs):
            # Simulate the provider truncating a response with too small a budget.
            complete = kwargs["json"]["max_tokens"] >= 4096
            payload = {"stop_reason": "end_turn" if complete else "max_tokens",
                       "content": [{"type": "text", "text": text if complete else text[:1024]}]}
            reply = Mock(status_code=200)
            reply.iter_content.return_value = [json.dumps(payload).encode()]
            return nullcontext(reply)

        with patch.object(photo.requests, "post", side_effect=provider):
            result = photo._recognize({"provider": "anthropic", "model": "model"}, "test-key", "prompt", "base64")
        self.assertEqual([disc["number"] for disc in result["evidence"]["discs"]], list(range(1, 13)))
        self.assertEqual(result["evidence"]["discs"][-1]["subtitles"], disc_specs["subtitles"])

    def parse_evidence(self, **fields):
        return photo._parse_result("openai", vision_reply(json.dumps({"title": None, "year": None, **fields})))

    def test_barcode_preserves_visible_digits_and_checks_the_checksum(self):
        for raw, digits in (("4 006381 333931", "4006381333931"), ("0 36000 29145 2", "036000291452")):
            with self.subTest(raw=raw):
                self.assertEqual(self.parse_evidence(barcode=raw)["evidence"]["barcode"], digits)
        for invalid in ("4006381333930", "Catalog 036000291452", "03600029145²", 4006381333931):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.parse_evidence(barcode=invalid), {"match": None})

    def test_same_film_in_two_formats_and_bonus_disc_is_not_a_box_set(self):
        result = self.parse_evidence(
            title="Arrival", year=2016,
            boxSet={"members": [{"title": "Arrival"}, {"title": " arrival "}]},
            discs=[
                {"number": 1, "format": "uhd", "kind": "main", "contents": ["Arrival"]},
                {"number": 2, "format": "blu-ray", "kind": "main", "contents": ["Arrival"]},
                {"number": 3, "format": "dvd", "kind": "bonus", "contents": ["Interviews"]},
            ],
        )
        self.assertEqual(result["match"], {"title": "Arrival", "year": 2016})
        self.assertIsNone(result["evidence"]["boxSet"])
        self.assertEqual(
            [(disc["number"], disc["format"], disc["kind"]) for disc in result["evidence"]["discs"]],
            [(1, "uhd", "main"), (2, "blu-ray", "main"), (3, "dvd", "bonus")],
        )

    def test_episodes_of_a_series_are_one_release_not_a_box_set(self):
        result = self.parse_evidence(
            title="Baantjer", mediaType="series", edition="Dossier 3 & 4",
            boxSet={"members": [{"title": "Dossier 3"}, {"title": "Dossier 4"}]},
        )
        self.assertEqual(result["match"], {"title": "Baantjer", "year": None})
        self.assertEqual(result["evidence"]["mediaType"], "series")
        self.assertIsNone(result["evidence"]["boxSet"])
        self.assertNotIn("mediaType", self.parse_evidence(title="Arrival", mediaType="film", edition="4K")["evidence"])

    def test_printed_disc_count_crew_cast_and_rating_are_returned(self):
        evidence = self.parse_evidence(
            title="Baantjer", discCount=7, directors=["Berend Boudewijn"],
            cast=[{"name": "Piet Romer", "role": "De Cock"}, {"name": "piet romer"}],
            contentRating={"country": "nl", "rating": "12"},
        )["evidence"]
        self.assertEqual(evidence["discCount"], 7)
        self.assertEqual(evidence["directors"], ["Berend Boudewijn"])
        self.assertEqual(evidence["cast"], [{"name": "Piet Romer", "role": "De Cock"}])
        self.assertEqual(evidence["contentRating"], {"country": "NL", "rating": "12"})

    def test_printed_running_time_is_returned(self):
        self.assertEqual(self.parse_evidence(title="Arrival", runtimeMinutes=116)["evidence"]["runtimeMinutes"], 116)
        self.assertNotIn("evidence", self.parse_evidence(title="Arrival", runtimeMinutes="116"))

    def test_box_set_keeps_distinct_members_and_explicit_disc_contents(self):
        members = [{"title": "Arrival", "year": 2016}, {"title": "Contact", "year": None}]
        disc = {"number": None, "format": "dvd", "kind": "multiple-films", "contents": ["Arrival", "Contact"]}
        box_set = {"title": "First Contact Collection", "filmCount": 3, "members": members}
        result = self.parse_evidence(title="Arrival", year=2016, boxSet=box_set, discs=[disc])
        self.assertEqual(result, {"match": None, "evidence": {"barcode": None, "boxSet": box_set, "discs": [disc]}})
        count_only = {"title": None, "filmCount": 3, "members": []}
        self.assertEqual(self.parse_evidence(boxSet=count_only)["evidence"]["boxSet"], count_only)

    def test_unreadable_or_unsupported_details_do_not_produce_evidence(self):
        self.assertEqual(
            self.parse_evidence(
                title="Arrival", year=2016,
                boxSet={"title": "Arrival", "filmCount": 1, "members": []},
                discs=[{}, {"number": True, "format": "VHS", "kind": "unknown", "contents": [" ", "\x00"]}],
            ),
            {"match": {"title": "Arrival", "year": 2016}},
        )

    def test_disc_audio_stays_with_its_printed_disc_and_invalid_tracks_are_ignored(self):
        english = {"languageCode": "EN", "codec": "dolby_truehd", "channels": "7.1", "immersiveFormat": "dolby_atmos"}
        result = self.parse_evidence(
            title="Arrival", year=2016, edition="Collector's Edition",
            discs=[
                {"number": 1, "format": "uhd", "audioTracks": [english, english, {"languageCode": "??"}]},
                {"number": 2, "format": "blu-ray", "audioTracks": [{"languageCode": "fr", "channels": "x" * 17}]},
                {"number": 3, "format": "blu-ray", "kind": "bonus"},
            ],
        )
        self.assertEqual(result["evidence"]["edition"], "Collector's Edition")
        first, second, bonus = result["evidence"]["discs"]
        self.assertEqual(first["audioTracks"], [{**english, "languageCode": "en"}])
        self.assertEqual(second["audioTracks"], [
            {"languageCode": "fr", "codec": "", "channels": None, "immersiveFormat": None}
        ])
        self.assertNotIn("audioTracks", bonus)

    def test_subtitles_keep_printed_scope_and_variants(self):
        english = {"languageCode": "EN"}
        sdh = {"languageCode": "en", "subtitleType": "sdh"}
        dutch = {"languageCode": "nl", "subtitleType": "full"}
        result = self.parse_evidence(
            title="Arrival", year=2016, subtitles=[dutch],
            discs=[
                {"number": 1, "subtitles": [english, english, sdh, {"languageCode": "??"},
                                           {"languageCode": "de", "subtitleType": "unknown"}]},
                {"number": 2},
            ],
        )
        self.assertEqual(result["evidence"]["subtitles"], [dutch])
        first, second = result["evidence"]["discs"]
        self.assertEqual(first["subtitles"], [{"languageCode": "en", "subtitleType": "full"}, sdh])
        self.assertNotIn("subtitles", second)
        self.assertEqual(self.parse_evidence(subtitles=[dutch])["evidence"]["subtitles"], [dutch])

    def test_technical_evidence_keeps_printed_disc_and_package_specs_separate(self):
        result = self.parse_evidence(
            discs=[
                {"number": 1, "format": "uhd"},
                {"number": 2, "format": "other", "discTypeOther": "Video CD-ROM",
                 "kind": "feature_and_bonus", "label": "Programme", "contents": ["Season 2, episode 3"],
                 "specs": {"videoResolution": "1080i", "videoCodecs": ["h264", "h264", "unsupported"],
                           "hdr": ["hlg", {}], "screenRatios": ["2.39:1", "unknown"], "regions": ["B", "?"],
                           "episodeIds": ["not a catalogue ID"]}},
                {"specs": {"videoResolution": "720p"}},
            ],
            packageSpecs={"regions": ["FREE"], "audioTracks": [{"languageCode": "nl"}]},
        )["evidence"]
        uhd, programme = result["discs"]
        self.assertNotIn("specs", uhd)
        self.assertEqual(programme["specs"], {
            "videoResolution": "1080i", "videoCodecs": ["h264"], "hdr": ["hlg"],
            "screenRatios": ["2.39:1"], "regions": ["B"],
        })
        self.assertEqual(programme["label"], "Programme")
        self.assertEqual(programme["discTypeOther"], "Video CD-ROM")
        self.assertEqual(programme["contents"], ["Season 2, episode 3"])
        self.assertEqual(result["packageSpecs"]["regions"], ["FREE"])
        self.assertEqual(result["packageSpecs"]["audioTracks"][0]["languageCode"], "nl")
        self.assertNotIn("audioTracks", programme)

    def test_box_set_preserves_member_tracks_and_hdr_without_changing_scope(self):
        english = {"languageCode": "en", "codec": "", "channels": None, "immersiveFormat": "dolby_atmos"}
        dutch = {"languageCode": "nl", "subtitleType": "full"}
        members = [
            {"title": "Arrival", "year": 2016, "audioTracks": [english], "subtitles": [dutch],
             "hdrFormats": ["Dolby Vision"], "discs": [
                 {"number": 1, "format": "uhd", "kind": None, "contents": [],
                  "specs": {"hdr": ["dolby_vision"]}},
             ]},
            {"title": "Contact", "year": 1997, "discs": [
                {"number": 1, "format": "blu-ray", "kind": None, "contents": [],
                 "audioTracks": [english], "subtitles": [dutch], "specs": {"hdr": ["hdr"]}},
            ]},
            {"title": "Interstellar", "year": 2014},
        ]
        result = self.parse_evidence(
            boxSet={"title": "Space", "filmCount": 3, "members": members},
            packageSpecs={"hdr": ["hdr10"], "audioTracks": [{"languageCode": "fr"}]},
            subtitles=[{"languageCode": "de", "subtitleType": "sdh"}],
            discs=[{"label": "Unassigned bonus", "specs": {"hdr": ["hlg"]}}],
        )["evidence"]
        self.assertEqual(result["boxSet"]["members"], members)
        self.assertEqual(result["packageSpecs"]["hdr"], ["hdr10"])
        self.assertEqual(result["packageSpecs"]["audioTracks"][0]["languageCode"], "fr")
        self.assertEqual(result["subtitles"], [{"languageCode": "de", "subtitleType": "sdh"}])
        self.assertEqual(len(result["discs"]), 1)
        self.assertEqual(result["discs"][0]["label"], "Unassigned bonus")
        self.assertNotIn("audioTracks", result["discs"][0])

    def test_release_extension_preserves_unassigned_audio_and_hdr_for_films_and_sets(self):
        for box_set in (None, {"filmCount": 2, "members": [{"title": "Arrival"}, {"title": "Contact"}]}):
            with self.subTest(box_set=box_set):
                result = self.parse_evidence(
                    title="Arrival", year=2016, boxSet=box_set,
                    audioTracks=[{"languageCode": "EN", "immersiveFormat": "dolby_atmos"}],
                    hdrFormats=["HDR", "HDR10", "HDR10+", "Dolby Vision", "HLG", "dolby_vision"],
                    packageSpecs={"hdr": ["hdr10"], "audioTracks": [{"languageCode": "fr"}]},
                    discs=[{"number": 1, "specs": {"hdr": ["dolby_vision"]}}],
                )
                evidence = result["evidence"]
                self.assertEqual(evidence["audioTracks"], [
                    {"languageCode": "en", "codec": "", "channels": None, "immersiveFormat": "dolby_atmos"}
                ])
                self.assertEqual(evidence["hdrFormats"], ["HDR", "HDR10", "HDR10+", "Dolby Vision", "HLG"])
                self.assertEqual(evidence["packageSpecs"]["hdr"], ["hdr10"])
                self.assertEqual(evidence["packageSpecs"]["audioTracks"][0]["languageCode"], "fr")
                self.assertEqual(evidence["discs"], [
                    {"number": 1, "format": None, "kind": None, "contents": [],
                     "specs": {"hdr": ["dolby_vision"]}}
                ])
                if box_set:
                    self.assertEqual(evidence["boxSet"]["members"], [
                        {"title": "Arrival", "year": None}, {"title": "Contact", "year": None}
                    ])
                else:
                    self.assertEqual(result["match"], {"title": "Arrival", "year": 2016})
        self.assertEqual(
            self.parse_evidence(hdrFormats=["Dolby Vision"])["evidence"]["hdrFormats"],
            ["Dolby Vision"],
        )
        self.assertEqual(self.parse_evidence(audioTracks=[{"languageCode": "nl"}])["evidence"]["discs"], [])

    def test_member_evidence_reuses_strict_validators_and_omits_invalid_optional_fields(self):
        invalid = [None, True, 1, "HDR", {}, [None, True, 1, {}, [], "unknown"]]
        for value in invalid:
            with self.subTest(value=value):
                members = [{"title": "Arrival", "year": 2016}, {"title": "Contact", "year": None}]
                result = self.parse_evidence(
                    boxSet={"filmCount": 2, "members": [
                        {**members[0], **dict.fromkeys(("audioTracks", "subtitles", "hdrFormats", "discs"), value)},
                        members[1],
                    ]},
                    audioTracks=value, hdrFormats=value,
                )["evidence"]
                self.assertEqual(result["boxSet"]["members"], members)
                self.assertNotIn("audioTracks", result)
                self.assertNotIn("hdrFormats", result)
        result = self.parse_evidence(boxSet={"filmCount": 2, "members": [
            {"title": "Arrival", "audioTracks": [
                {"languageCode": "??"}, {"languageCode": "NL", "codec": {}, "channels": "x" * 17},
            ], "subtitles": [{"languageCode": "en", "subtitleType": {}}, {"languageCode": "nl"}],
             "hdrFormats": ["dolby_vision", "HDR10+", "hdr", "Dolby Vision", {}],
             "discs": [{"specs": {"hdr": ["hdr10"]}}, {"label": "Film", "specs": {"hdr": ["dolby_vision", {}]}}]},
            {"title": "Contact"},
        ]})["evidence"]["boxSet"]["members"][0]
        self.assertEqual(result["audioTracks"], [
            {"languageCode": "nl", "codec": "", "channels": None, "immersiveFormat": None}
        ])
        self.assertEqual(result["subtitles"], [{"languageCode": "nl", "subtitleType": "full"}])
        self.assertEqual(result["hdrFormats"], ["Dolby Vision", "HDR10+", "HDR"])
        self.assertEqual(result["discs"], [
            {"number": None, "format": None, "kind": None, "contents": [],
             "label": "Film", "specs": {"hdr": ["dolby_vision"]}}
        ])

    def test_member_disc_and_track_limits_match_release_evidence_limits(self):
        tracks = [{"languageCode": f"a{chr(ord('a') + index)}"} for index in range(17)]
        discs = [{"number": index, "contents": [f"Part {part}" for part in range(7)],
                  "audioTracks": tracks, "subtitles": tracks} for index in range(1, 14)]
        member = {"title": "Arrival", "audioTracks": tracks, "subtitles": tracks, "discs": discs}
        result = self.parse_evidence(
            boxSet={"filmCount": 20, "members": [{**member, "title": f"Film {index}"} for index in range(13)]},
            discs=discs,
        )["evidence"]
        self.assertEqual(len(result["boxSet"]["members"]), 12)
        first = result["boxSet"]["members"][0]
        self.assertEqual(len(first["audioTracks"]), 16)
        self.assertEqual(len(first["subtitles"]), 16)
        self.assertEqual(first["discs"], result["discs"])
        self.assertEqual(len(first["discs"]), 12)
        self.assertEqual(len(first["discs"][0]["contents"]), 6)
        self.assertEqual(len(first["discs"][0]["audioTracks"]), 16)
        self.assertEqual(len(first["discs"][0]["subtitles"]), 16)


class PhotoDiscSupplementTests(unittest.TestCase):
    def test_fills_only_blank_fields_on_the_requested_disc(self):
        discs = [{"id": "first", "hdr": ["hdr10"], "label": "Feature"}, {"id": "second", "hdr": []}]
        result = next_app.photo_supplement_disc_specs({}, {"hdr": ["hdr10"]}, discs, [{
            "id": "second", "hdr": ["hlg"], "videoResolution": "1080i",
        }])
        self.assertEqual(result, [discs[0], {"id": "second", "hdr": ["hlg"], "videoResolution": "1080i"}])
        self.assertEqual(discs[1]["hdr"], [])

    def test_rejects_overwrites_locks_and_unassigned_legacy_specs(self):
        discs = [{"id": "first", "hdr": ["hdr10"]}]
        for existing, technical, patch in (
            ({}, {}, {"hdr": ["hlg"]}),
            ({"metadata": {"field_locks": ["notes"]}}, {}, {"notes": "Bonus"}),
            ({"metadata": {"field_locks": ["video_resolution"]}}, {}, {"videoResolution": "1080i"}),
            ({}, {"regions": ["FREE"]}, {"videoResolution": "1080i"}),
        ):
            with self.subTest(existing=existing, technical=technical, patch=patch):
                with self.assertRaises(next_app.NextApiError):
                    next_app.photo_supplement_disc_specs(existing, technical, discs, [{"id": "first", **patch}])


@unittest.skipUnless(NODE, "node is not available")
class PhotoRecognitionUiTests(unittest.TestCase):
    def test_import_barcodes_distinguish_single_scan_from_batch_separators(self):
        harness = r"""
const assert = require("node:assert/strict");
assert.equal(validateImportBarcode("0 36000-29145 2"), true);
assert.equal(validateImportBarcode("4006381333931"), true);
assert.equal(validateImportBarcode("4006381333932"), false);
assert.equal(validateImportBarcode("036000291453"), false);
assert.deepEqual(parseImportBatchBarcodes(null), {valid: [], invalid: []});
assert.deepEqual(parseImportBatchBarcodes("036000291452, 123-456\n4006381333931 123 036000291452"),
  {valid: ["036000291452", "4006381333931"], invalid: ["123", "456"]});
"""
        result = subprocess.run(
            [NODE], input=BARCODE_JS.read_text(encoding="utf-8") + "\n" + harness,
            encoding="utf-8", capture_output=True, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_review_cancel_and_explicit_choice_use_different_save_paths(self):
        source = (Path(__file__).parent.parent / "next_views_ui.py").read_text(encoding="utf-8")
        start = source.index("const PHOTO_REVIEW_TITLE_FIELDS")
        script = source[start:source.index("async function addLookupMovie", start)]
        for first, last in (
            ("const MOVIE_FORMAT_OPTIONS", "const MOVIE_FORMAT_DISC_TYPES"),
            ("function normalizedMovieFormatValue", "function renderMovieEditFormatOptions"),
            ("function movieFormatOptionsHtml", "function renderImportFormatOptions"),
        ):
            offset = source.index(first)
            script += "\n" + source[offset:source.index(last, offset)]
        harness = r"""
const assert = require("node:assert/strict");
const nodes = new Map(), requests = [], opened = [], noop = () => {};
const tNext = (_, value) => value, escapeHtml = String, physicalFormatLabel = String;
const collectorsModeEnabled = () => false;
const movieFormatIsFourKBlurayCombo = (value) => value === "4K UHD + Blu-ray";
const photoFilmLabel = ({title}) => title, photoEvidenceHtml = () => "";
const collectDiscRows = (rows) => rows;
function discRegionLabel(value) { return value; }
function videoCodecLabel(value) { return value; }
function hdrFormatLabel(value) { return value; }
function carrierTypeLabel(value) { return value; }
function outerPackagingLabel(value) { return value; }
function finishLabel(value) { return value; }
const photoAiMessage = noop, resetImportSingleSearch = noop, loadAppSnapshot = async () => {};
const openAppMovieDetail = (id) => opened.push(id);
let choice = "", preview;
const photoAiNode = (id) => {
  if (!nodes.has(id)) nodes.set(id, {
    open: false, firstElementChild: {}, innerHTML: "",
    replaceChildren() { this.innerHTML = ""; },
    showModal() { this.open = true; }, close() { this.open = false; },
    querySelectorAll() { return []; },
    querySelector(selector) { return selector.includes("photoEditionChoice") ? {value: choice} : null; }
  });
  return nodes.get(id);
};
async function authApiJson(url, options) {
  const body = JSON.parse(options.body);
  requests.push([url, options.method, body]);
  if (body.photoReviewMode === "preview") return preview;
  return {movie: {id: "saved"}};
}
const catalogue = {title: "Arrival", year: 2016, barcode: "4006381333931"};
const sdh = {languageCode: "en", subtitleType: "sdh"};
const dutch = {languageCode: "nl", subtitleType: "full"};
const evidence = {film: {title: "Arrival", year: 2016}, barcode: catalogue.barcode, discs: [
  {number: 1, format: "uhd", kind: "main", contents: [], audioTracks: [{languageCode: "en"}], subtitles: [sdh]},
  {number: 2, format: "blu-ray", kind: "main", contents: [], audioTracks: [{languageCode: "fr"}],
    subtitles: [sdh], specs: {videoResolution: "1080p", hdr: ["hlg"], screenRatios: ["2.39:1"]}},
  {number: 3, format: "blu-ray", kind: "bonus", contents: ["Interviews"]}
], subtitles: [dutch], packageSpecs: {videoCodecs: ["av1"]}};
const matches = [{...catalogue, id: "stored", barcodeMatch: true, canSupplement: true}];
async function run() {
  const suggestions = photoReviewSuggestions(catalogue, evidence);
  const pair = (first, second, secondFormat = "blu-ray") => ({discs: [
    {number: 1, format: "uhd", kind: first, contents: []},
    {number: 2, format: secondFormat, kind: second, contents: []}
  ]});
  for (const [uhdRole, blurayRole] of [[null, null], ["main", null], [null, "main"]]) {
    const value = photoReviewSuggestions(catalogue, pair(uhdRole, blurayRole)).format;
    assert.equal(value, "4K UHD + Blu-ray");
    assert.match(movieFormatOptionsHtml(value), /<option value="4K UHD \+ Blu-ray" selected>/);
  }
  assert.equal(photoReviewSuggestions(catalogue, pair("main", "bonus")).format, "4K UHD");
  assert.equal(photoReviewSuggestions(catalogue, pair(null, "bonus")).format, "");
  assert.equal(photoReviewSuggestions({...catalogue, format: "4K UHD"}, pair(null, null)).format, "4K UHD");
  assert.equal(photoReviewSuggestions({...catalogue, format: "4K UHD + Blu-ray"}, pair("main", "bonus")).format,
    "4K UHD + Blu-ray");
  assert.equal(photoReviewSuggestions(catalogue, pair("main", "bonus", "dvd")).format, "4K UHD");
  assert.equal(photoReviewSuggestions(catalogue, pair("multiple-films", "bonus")).format, "");
  assert.equal(photoReviewSuggestions(catalogue, {...pair("main", null), boxSet: {}}).format, "4K UHD");
  assert.deepEqual(suggestions.subtitles, [dutch]);
  assert.deepEqual(suggestions.discs.map(disc => disc.subtitles), [[sdh], [sdh], []]);
  assert.equal(suggestions.discs[0].videoResolution, undefined);
  assert.equal(suggestions.discs[1].videoResolution, "1080p");
  assert(suggestions.discs.every(disc => disc.videoCodecs === undefined));
  assert.deepEqual(suggestions.discs.map(disc => [disc.discType, disc.discRole, disc.audioTracks]), [
    ["uhd_bluray", "feature", [{languageCode: "en"}]],
    ["bluray", "feature", [{languageCode: "fr"}]],
    ["bluray", "bonus", []]
  ]);
  const partial = {discType: "bluray", discRole: "feature", audioTracks: [{languageCode: "it"}],
    subtitles: [dutch], hdr: ["hdr10"]};
  const merged = photoReviewSuggestions({...catalogue, barcode: "different", discs: [partial]}, evidence);
  assert.deepEqual(merged.discs[0].subtitles, [dutch]);
  assert.deepEqual(merged.discs[0].hdr, ["hdr10"]);
  assert.deepEqual(merged.discs[0].screenRatios, ["2.39:1"]);
  const explicitlyMatched = photoReviewSuggestions({...catalogue, discs: [{label: "Disc 2"}]}, evidence);
  assert.equal(explicitlyMatched.discs[0].videoResolution, "1080p");
  assert.equal(explicitlyMatched.discs[0].discType, "bluray");
  assert.equal(photoReviewSuggestions({...catalogue, discs: [{...partial, label: "Disc 9"}]}, evidence)
    .discs[0].videoResolution, undefined);
  const duplicate = {...evidence.discs[1], specs: {videoResolution: "720p"}};
  assert(!photoReviewSuggestions(catalogue, {...evidence, discs: [...evidence.discs, duplicate]})
    .discs.some((disc) => disc.printedNumber === 2));
  const patches = collectPhotoDiscSpecs({querySelectorAll: () => [{id: "stored", hdr: [], notes: "User edit"}]});
  assert.deepEqual(patches, [{id: "stored", notes: "User edit"}]);
  assert.deepEqual(photoReviewSuggestions({...catalogue, discs: [{...partial, subtitles: []}]}, evidence).discs[0].subtitles, [sdh]);
  assert.deepEqual(merged.discs.map(disc => [disc.discType, disc.discRole, disc.audioTracks]), [
    ["bluray", "feature", [{languageCode: "it"}]],
    ["uhd_bluray", "feature", [{languageCode: "en"}]],
    ["bluray", "bonus", []]
  ]);
  assert.equal(photoReviewSuggestions({...catalogue, barcode: "different"}, {...evidence, barcodeDecoded: true}).discs, undefined);
  const ambiguous = photoReviewSuggestions({...catalogue, discs: [{discType: "bluray"}]}, evidence);
  assert.deepEqual(ambiguous.discs.map(disc => disc.discRole), [undefined, "feature"]);
  const competing = photoReviewSuggestions({...catalogue, discs: [{discType: "uhd_bluray", discRole: "feature"}]},
    {...evidence, discs: [...evidence.discs, {...evidence.discs[1], number: 4}]});
  assert.deepEqual(competing.discs.map(disc => disc.discRole), ["feature", "bonus"]);
  let release;
  preview = new Promise((resolve) => { release = resolve; });
  const pending = openPhotoReview({title: "Arrival"}, evidence);
  closePhotoReview();
  release({draft: catalogue, editions: matches});
  await pending;
  await submitPhotoReview({preventDefault: noop});
  assert.equal(requests.length, 1);
  assert.equal(photoAiNode("Review").open, false);

  // Use a simulated editable form after choosing; the real request handlers
  // must still separate the preview click from the final write.
  renderPhotoReviewDraft = (review, mode, supplement) => Object.assign(review, {phase: "draft", mode, supplement, step: 2});
  collectPhotoReviewDraft = (review) => review.supplement
    ? {discAudio: [{id: "disc", audioTracks: [{languageCode: "en"}]}]}
    : {title: catalogue.title, discs: suggestions.discs};
  preview = {draft: catalogue, editions: matches, supplement: {available: ["discAudio"]}};
  await openPhotoReview({title: "Arrival"}, evidence);
  assert.match(photoAiNode("ReviewContent").innerHTML, /Fill missing details.*Add a different edition/s);
  choice = "stored";
  await submitPhotoReview({preventDefault: noop});
  assert.equal(requests.at(-1)[2].photoSupplementId, "stored");
  assert.equal(requests.at(-1)[2].photoReviewMode, "preview");
  await submitPhotoReview({preventDefault: noop});
  assert.deepEqual(requests.at(-1), ["/api/next/movies/stored", "PATCH", {
    photoSupplement: {discAudio: [{id: "disc", audioTracks: [{languageCode: "en"}]}]}
  }]);

  await openPhotoReview({title: "Arrival"}, evidence);
  choice = "alternate";
  const before = requests.length;
  await submitPhotoReview({preventDefault: noop});
  assert.equal(requests.length, before);
  await submitPhotoReview({preventDefault: noop});
  assert.equal(requests.at(-1)[2].photoReviewMode, "alternate");
  assert.equal(requests.at(-1)[2].photoDraft.discs[1].audioTracks[0].languageCode, "fr");
  assert.deepEqual(opened, ["saved", "saved"]);
}
run().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        outcome = subprocess.run(
            [NODE], input=script + harness, encoding="utf-8", capture_output=True, timeout=15, check=False,
        )
        self.assertEqual(outcome.returncode, 0, outcome.stderr)

    def test_successful_camera_or_file_recognition_opens_the_wizard_without_writing(self):
        source = (Path(__file__).parent.parent / "next_views_ui.py").read_text(encoding="utf-8")

        def segment(start, end):
            begin = source.index(start)
            return source[begin:source.index(end, begin)].replace(r"\\", "\\")

        script = "\n".join(
            segment(start, end) for start, end in (
                ("const photoAiProviders", "let photoAiSettings"),
                ("function photoAiMessage", "function photoAiOptions"),
                ("function createImportBarcodeDetector", "async function tryNativeImportBarcodeScanner"),
                ("function importBoxSetProposalKey", "function boxSetProposalProviderText"),
                ("function barcodeBoxSetProposals", "function selectedBoxSetProposal"),
                ("function normalizeLookupMovieCandidate", "function lookupMovieCandidates"),
                ("async function previewBarcodeImport", "const PHOTO_REVIEW_TITLE_FIELDS"),
                ("const PHOTO_REVIEW_TITLE_FIELDS", "async function addLookupMovie"),
            )
        )
        script += "\n" + BARCODE_JS.read_text(encoding="utf-8")
        script += "\n" + segment("function wirePhotoAi", 'photoAiNode("ModelSelect")?.addEventListener') + "}\n"
        harness = r"""
const assert = require("node:assert/strict");
const nodes = new Map(), requests = [], importCenter = {}, urls = [], revoked = [];
const URL = {
  createObjectURL(file) { const url = `blob:${file.name}-${urls.length}`; urls.push(url); return url; },
  revokeObjectURL(url) { revoked.push(url); }
};
const document = {getElementById(id) {
  if (!nodes.has(id)) nodes.set(id, {
    value: "", hidden: true, handlers: {}, classList: {toggle(_, hidden) { this.hidden = hidden; }}, reset() {},
    open: false, firstElementChild: {}, html: "",
    get innerHTML() { return this.html; },
    set innerHTML(value) { this.html = value; this.firstElementChild = {}; },
    showModal() { this.open = true; }, close() { this.open = false; },
    replaceChildren(child) { this.innerHTML = ""; this.firstElementChild = child || {}; },
    querySelector(selector) {
      if (selector === '[data-photo-field="discCount"]') return countInput;
      if (selector === '[data-photo-field="barcode"]') return barcodeInput;
      return selector.includes("photoCatalogueChoice") && choice !== null ? {value: choice, focus() {}} : null;
    },
    querySelectorAll(selector) {
      if (id === "photoAiReviewContent" && selector === "[data-photo-field]") return [titleInput, barcodeInput];
      return (id === "photoAiDiscRows" || id === "photoAiReviewContent") && selector === "[data-disc-row]" ? activePhotoReview.draft.discs.map((disc) =>
        ({disc, querySelector: () => ({textContent: ""})})) : [];
    },
    focus() {},
    setAttribute(name, value) { this[name] = value; }, removeAttribute(name) { delete this[name]; },
    addEventListener(event, callback) { this.handlers[event] = callback; }
  });
  return nodes.get(id);
}};
const tNext = (_, text) => text, formatNumber = String;
const localeState = {locale: "en-US"};
const usableImage = (value) => String(value || "").startsWith("https://") ? value : "";
const lookupCandidateImage = (_, candidate) => usableImage(candidate.posterUrl);
const lookupCandidateLooksLikeBoxSet = () => false, pluginDisplayName = (_, label) => label;
const SCAN_TITLE_NOISE_RE = /a^/, cleanScannedTitle = String;
const escapeHtml = (text) => String(text).replaceAll("<", "&lt;").replaceAll(">", "&gt;");
const setImportMethodTab = (name) => {
  assert.equal(name, "single");
  resetPhotoAiImport();
};
const noop = () => {};
const setImportCenterMessage = noop, resetReleaseFallback = () => { importCenter.releaseFallback = null; },
  setImportLookupActionMessage = noop, setImportLookupPreviewMessage = (message) => { importCenter.lookupPreviewMessage = message; },
  renderBarcodeLookup = noop, showImportOwnedMatch = noop;
const hasAnyPermission = () => true, APP_PERMISSION_GROUPS = {mediaAdd: []}, barcodeLookupHasMatch = () => true;
const photoCatalogueHasPressing = (barcode) => !!barcode && !releases.length;
const releaseFallbackCandidates = () => importCenter.releaseFallback?.releases || [];
const runReleaseDetailsFallback = async () => (importCenter.releaseFallback = {film: match, releases, barcodeConfirmed: false});
const lookupMovieCandidates = () => (importCenter.barcodeLookup?.metadata?.results || []).map((item, index) =>
  normalizeLookupMovieCandidate({pluginId: item.provider, movieUpdates: {edition: "Shared edition"}}, index, item, 0));
const sortBoxSetProposals = (proposals) => proposals;
const match = {title: "The Odyssey", year: 2026};
const evidence = {barcode: "4006381333931", boxSet: null,
  discs: [
    {number: 1, format: "uhd", kind: "main", contents: []},
    {number: 2, format: "blu-ray", kind: "main", contents: []},
    {number: 3, format: "blu-ray", kind: "bonus", contents: ["<Interviews>"]}
  ]};
const physicalFormatLabel = String, movieFormatOptionsHtml = String;
const discHeadingText = (disc) => disc.label;
const discTypeLabel = String, discRoleLabel = String;
const audioTracksText = (tracks) => tracks.map(({languageCode}) => languageCode).join(", ");
const subtitlesText = (tracks) => tracks.map(({languageCode, subtitleType}) => `${languageCode} ${subtitleType}`).join(", ");
function discRegionLabel(value) { return value; }
function videoCodecLabel(value) { return value; }
function hdrFormatLabel(value) { return value; }
function carrierTypeLabel(value) { return value; }
function outerPackagingLabel(value) { return value; }
function finishLabel(value) { return value; }
const wireDiscRows = noop, audioTrackRowHtml = noop, subtitleRowHtml = (track) => `<span>${subtitlesText([track])}</span>`;
const collectDiscRows = (rows) => rows.map(({disc}) => disc);
const countInput = {value: "", addEventListener: noop};
const barcodeInput = {value: "", dataset: {photoField: "barcode"}, focus: noop, addEventListener: noop};
const titleInput = {value: "The Odyssey", dataset: {photoField: "title"}};
const collectAudioTrackRows = () => [], collectSubtitleRows = (node) => node?.subtitles || [];
const resetImportSingleSearch = noop, openAppMovieDetail = noop, loadAppSnapshot = async () => {};
const discRowHtml = ({discType, discRole}) => `${discType}:${discRole};`;
let decoded = [], recognize, releases = [], movies = [], choice = null, lookupFailure = false, postponeLookup = false, finishLookup, catalogueBarcode, allowSave = false;
class BarcodeDetector { async detect() { return decoded.map(rawValue => ({rawValue})); } }
async function authApiJson(url, options) {
  requests.push([url, options]);
  if (url === photoAiUrl) return new Promise((resolve, reject) => { recognize = {resolve, reject}; });
  if (url === "/api/next/metadata/lookup") {
    assert.equal(photoAiNode("Review").open, true);
    if (lookupFailure) throw new Error("Catalogue unavailable");
    if (postponeLookup) await new Promise((resolve) => { finishLookup = resolve; });
    return {metadata: {results: movies}};
  }
  assert.equal(url, "/api/next/import/movie");
  const body = JSON.parse(options.body);
  if (allowSave && body.photoReviewMode === "new") return {movie: {id: "saved"}};
  assert.equal(body.photoReviewMode, "preview");
  assert.equal(body.photoSuggestedBarcode, undefined);
  return {draft: {...match, edition: body.releaseCandidate?.edition, barcode: catalogueBarcode ?? body.barcode}, editions: []};
}
async function run() {
  wirePhotoAi();
  for (const [kind, codes, barcode] of [
    ["Camera", ["036000291452"], "036000291452"],
    ["File", ["036000291453"], ""],
    ["File", [], ""]
  ]) {
    const file = {size: 55, name: "case.jpg"};
    photoAiImport.provider = "openai";
    decoded = codes;
    requests.length = 0;
    photoAiNode(kind).handlers.change({target: {files: [file]}});
    assert.equal(photoAiNode("Scan").hidden, true);
    const pending = photoAiNode("Form").handlers.submit({preventDefault: noop});
    assert.equal(photoAiNode("Scan").hidden, false);
    assert.equal(photoAiNode("Form")["aria-busy"], "true");
    const url = photoAiNode("ScanImage").src;
    assert.equal(photoAiNode("Message").textContent, "Examining the photo…");
    recognize.resolve({match, evidence});
    countInput.value = "";
    barcodeInput.value = "";
    await pending;
    assert.equal(photoAiNode("Scan").hidden, true);
    assert.equal(photoAiNode("ScanImage").src, undefined);
    assert.equal(photoAiNode("Form")["aria-busy"], "false");
    assert.equal(revoked.at(-1), url);
    assert.deepEqual(requests.map(([url]) => url), [photoAiUrl, "/api/next/metadata/lookup", "/api/next/import/movie"]);
    assert.equal(requests[0][1].body, file);
    assert.equal(photoAiNode("Review").open, true);
    assert.match(photoAiNode("ReviewContent").innerHTML, /Disc 3.*Blu-ray.*Bonus material.*&lt;Interviews&gt;/);
    assert.equal(photoAiNode("ReviewContent").innerHTML.includes("check the digits"), !barcode);
    assert.equal(photoAiNode("DiscRows").innerHTML, "uhd_bluray:feature;bluray:feature;bluray:bonus;");
    assert.equal(countInput.value, "3");
    assert.equal(photoAiNode("DiscBadge").textContent, "Discs: 3");
    assert.equal(photoAiNode("ReviewConfirm").textContent, "Next");
    await submitPhotoReview({preventDefault: noop});
    assert.equal(activePhotoReview.step, 1);
    assert.equal(requests.length, 3);
    const lookup = JSON.parse(requests[1][1].body);
    assert.equal(lookup.barcode, barcode);
    assert.equal(lookup.title, match.title);
    assert.equal(lookup.photoReview, true);
    assert.equal(lookup.year, "2026");
    assert.equal(lookup.previewMode, true);
    assert.equal(lookup.detectBoxSets, true);
    assert.equal(photoLookupEvidence.get(importCenter.barcodeLookup).discs.length, 3);
    assert.equal(activePhotoReview.draft.barcode, barcode);
    if (!barcode) {
      assert.match(photoAiNode("ReviewContent").innerHTML, /Suggested barcode[^<]*<bdi>4006381333931<\/bdi>.*id="photoAiApplyBarcode"/s);
      assert.equal(collectPhotoReviewDraft(activePhotoReview).barcode, "");
      photoAiNode("ApplyBarcode").handlers.click();
      assert.equal(collectPhotoReviewDraft(activePhotoReview).barcode, evidence.barcode);
      assert.equal(requests.length, 3);
    } else {
      assert.doesNotMatch(photoAiNode("ReviewContent").innerHTML, /id="photoAiApplyBarcode"/);
    }
    photoAiNode("ReviewCancel").handlers.click();
    assert.equal(photoAiNode("Review").open, false);
    assert.equal(photoAiNode("Resume").classList.hidden, false);
  }

  const photo = photoLookupEvidence.get(importCenter.barcodeLookup);
  const packageSubtitles = [{languageCode: "nl", subtitleType: "full"}];
  photoAiImport.provider = "openai";
  photoAiNode("File").handlers.change({target: {files: [{size: 55, name: "subtitles.jpg"}]}});
  const subtitleScan = photoAiNode("Form").handlers.submit({preventDefault: noop});
  recognize.resolve({match, evidence: {subtitles: packageSubtitles}});
  await subtitleScan;
  assert.deepEqual(activePhotoReview.draft.subtitles, packageSubtitles);
  assert.deepEqual(activePhotoReview.draft.discs, []);
  assert.match(photoAiNode("ReviewContent").innerHTML, /data-disc-tracks="subtitles" data-photo-derived>.*<span>nl full<\/span>/s);
  closePhotoReview();

  catalogueBarcode = "036000291452";
  await openPhotoLookupReview(photo);
  assert.match(photoAiNode("ReviewContent").innerHTML, /data-photo-field="barcode" value="036000291452".*Keep current details/s);
  assert.doesNotMatch(photoAiNode("ReviewContent").innerHTML, /id="photoAiApplyBarcode"/);
  closePhotoReview();
  catalogueBarcode = undefined;

  await openPhotoLookupReview({...photo, barcode: "4006381333930"});
  assert.doesNotMatch(photoAiNode("ReviewContent").innerHTML, /id="photoAiApplyBarcode"/);
  closePhotoReview();

  const searchBarcode = "036000291452";
  document.getElementById("importBarcodeInput").value = searchBarcode;
  releases = [
    {edition: "Edition A", format: "Blu-ray", source: "canonical", discCount: 1,
      posterUrl: "https://example.test/a.jpg", barcodes: [{scope: "package", value: "4006381333931"}]},
    {edition: "Edition B", format: "4K UHD", source: "external", discCount: 3,
      barcodes: [{scope: "package", value: searchBarcode}]}
  ];
  await openPhotoLookupReview(photo);
  assert.match(photoAiNode("ReviewContent").innerHTML, /Which pressing is this.*Edition A.*Edition B/s);
  assert.match(photoAiNode("ReviewContent").innerHTML, /a\.jpg.*Edition A[^<]*<\/span>\s*<span class="wishlist-search-meta"><bdi>4006381333931<\/bdi><\/span>\s*<span class="wishlist-search-meta">\(Discs: 1\).*tag blue">MovieVault.*No poster.*Edition B.*\(Discs: 3\)/s);
  assert.doesNotMatch(photoAiNode("ReviewContent").innerHTML.split("<details>")[0], /036000291452/);
  assert.equal((photoAiNode("ReviewContent").innerHTML.match(/tag blue">MovieVault/g) || []).length, 1);
  assert.doesNotMatch(photoAiNode("ReviewContent").innerHTML, /checked/);
  const before = requests.length;
  await submitPhotoReview({preventDefault: noop});
  assert.equal(requests.length, before);
  choice = "1";
  await submitPhotoReview({preventDefault: noop});
  assert.equal(JSON.parse(requests.at(-1)[1].body).releaseCandidate.edition, "Edition B");
  assert.equal(activePhotoReview.draft.edition, "Edition B");
  assert.equal(photoAiNode("ReviewBack").hidden, false);
  await submitPhotoReview({preventDefault: noop});
  await submitPhotoReview({preventDefault: noop});
  assert.equal(activePhotoReview.step, 2);
  const editor = photoAiNode("ReviewContent").firstElementChild;
  editor.userEdit = "untouched editor";
  for (let i = 0; i < 3; i++) photoAiNode("ReviewBack").handlers.click();
  assert.equal(activePhotoReview.phase, "catalogue");
  assert.match(photoAiNode("ReviewContent").innerHTML, /value="1" checked/);
  assert.equal(requests.length, before + 1);
  await submitPhotoReview({preventDefault: noop});
  assert.equal(requests.length, before + 1);
  assert.equal(photoAiNode("ReviewContent").firstElementChild, editor);
  photoAiNode("ReviewBack").handlers.click();
  choice = "0";
  await submitPhotoReview({preventDefault: noop});
  assert.equal(requests.length, before + 2);
  const selected = JSON.parse(requests.at(-1)[1].body);
  assert.equal(selected.releaseCandidate.edition, "Edition A");
  assert.equal(selected.photoDraft, undefined);
  assert.equal(activePhotoReview.draft.edition, "Edition A");
  assert.notEqual(photoAiNode("ReviewContent").firstElementChild, editor);
  closePhotoReview();

  barcodeInput.value = "";
  const printedSubtitle = {languageCode: "nl", subtitleType: "sdh"};
  const manualPhoto = {...photo, edition: "Printed edition", subtitles: [printedSubtitle], discs: [
    {...photo.discs[0], audioTracks: [{languageCode: "en"}], subtitles: [printedSubtitle]}, ...photo.discs.slice(1)
  ]};
  assert.match(photoEvidenceHtml(manualPhoto), /Release .* Subtitles:<\/strong> nl sdh/);
  assert.match(photoEvidenceHtml(manualPhoto), /Disc 1.*Subtitles: nl sdh/);
  document.getElementById("importBarcodeInput").value = "";
  await openPhotoLookupReview(manualPhoto);
  choice = "0";
  await submitPhotoReview({preventDefault: noop});
  assert.equal(activePhotoReview.draft.edition, "Edition A");
  photoAiNode("ReviewBack").handlers.click();
  choice = "2";
  await submitPhotoReview({preventDefault: noop});
  const manualPreview = JSON.parse(requests.at(-1)[1].body);
  assert.deepEqual(manualPreview.metadataPreview.proposal.movieUpdates, match);
  assert.equal(manualPreview.releaseCandidate, undefined);
  assert.equal(manualPreview.barcode, "");
  assert.equal(activePhotoReview.draft.edition, "Printed edition");
  assert.equal(activePhotoReview.draft.format, "4K UHD + Blu-ray");
  assert.equal(activePhotoReview.draft.discs.length, 3);
  photoAiNode("ApplyBarcode").handlers.click();
  allowSave = true;
  for (let i = 0; i < 3; i++) await submitPhotoReview({preventDefault: noop});
  const manualSave = JSON.parse(requests.at(-1)[1].body);
  assert.equal(manualSave.photoReviewMode, "new");
  assert.equal(manualSave.releaseCandidate, undefined);
  assert.equal(manualSave.photoDraft.barcode, evidence.barcode);
  assert.deepEqual(manualSave.photoDraft.discs[0].audioTracks, [{languageCode: "en"}]);
  assert.deepEqual(manualSave.photoDraft.discs[0].subtitles, [printedSubtitle]);
  assert.equal(manualSave.photoDraft.subtitles, undefined);
  assert.equal(manualSave.photoDraft.title, match.title);
  allowSave = false;

  document.getElementById("importBarcodeInput").value = "";
  releases = [];
  movies = [
    {...match, title: "The Odyssey (variant A)", provider: "movievault_v2", releaseId: "release-a",
      releaseBarcodes: ["4006381333931"], discCount: 2},
    {...match, title: "The Odyssey (variant B)", provider: "movievault_v2", filmId: "film-only"}
  ];
  await openPhotoLookupReview(photo);
  assert.match(photoAiNode("ReviewContent").innerHTML, /Matches.*variant A.*variant B/s);
  assert.doesNotMatch(photoAiNode("ReviewContent").innerHTML, /checked/);
  assert.match(photoAiNode("ReviewContent").innerHTML, /variant A.*<bdi>4006381333931<\/bdi>.*\(Discs: 2\).*tag blue">MovieVault.*variant B/s);
  assert.doesNotMatch(photoAiNode("ReviewContent").innerHTML.split("variant B")[1], /\(Discs:/);
  assert.equal((photoAiNode("ReviewContent").innerHTML.match(/tag blue">MovieVault/g) || []).length, 1);
  assert.doesNotMatch(photoAiNode("ReviewContent").innerHTML, /Shared edition/);
  choice = "1";
  await submitPhotoReview({preventDefault: noop});
  assert.equal(JSON.parse(requests.at(-1)[1].body).selectedMovieCandidate.title, "The Odyssey (variant B)");
  closePhotoReview();

  document.getElementById("importBarcodeInput").value = searchBarcode;
  movies[0].releaseBarcodes = ["4006381333931", "0036000291452"];
  const beforeMatch = requests.length;
  await openPhotoLookupReview({...photo, barcode: searchBarcode, barcodeDecoded: true});
  assert.equal(activePhotoReview.phase, "catalogue");
  assert.match(photoAiNode("ReviewContent").innerHTML, /value="0" checked/);
  assert.equal(requests.length, beforeMatch + 1);
  assert.equal(requests.at(-1)[0], "/api/next/metadata/lookup");
  choice = "1";
  await submitPhotoReview({preventDefault: noop});
  const override = JSON.parse(requests.at(-1)[1].body);
  assert.equal(override.selectedMovieCandidate.title, "The Odyssey (variant B)");
  assert.equal(override.barcode, "");
  photoAiNode("ReviewBack").handlers.click();
  assert.match(photoAiNode("ReviewContent").innerHTML, /value="1" checked/);
  closePhotoReview();

  movies[1].barcode = searchBarcode;
  await openPhotoLookupReview({...photo, barcode: searchBarcode, barcodeDecoded: true});
  assert.equal(activePhotoReview.phase, "catalogue");
  assert.doesNotMatch(photoAiNode("ReviewContent").innerHTML, /checked/);
  closePhotoReview();
  document.getElementById("importBarcodeInput").value = "";

  movies = [];
  postponeLookup = true;
  const stale = openPhotoLookupReview(photo);
  closePhotoReview();
  finishLookup();
  await stale;
  assert.equal(photoAiNode("Review").open, false);
  assert.equal(requests.at(-1)[0], "/api/next/metadata/lookup");
  postponeLookup = false;
  lookupFailure = true;
  await openPhotoLookupReview(photo);
  assert.equal(photoAiNode("ReviewStatus").textContent, "Catalogue unavailable");
  assert.match(photoAiNode("ReviewContent").innerHTML, /None of these/);
  closePhotoReview();
  lookupFailure = false;
  photoAiNode("Resume").handlers.click();
  await new Promise(setImmediate);
  assert.equal(activePhotoReview.phase, "draft");
  closePhotoReview();

  requests.length = 0;
  photoAiImport.evidence = {boxSet: {title: null, members: [{title: "Arrival"}, {title: "Contact"}]}};
  photoAiNode("Search").handlers.click();
  assert.equal(requests.length, 0);
  assert.deepEqual(barcodeBoxSetProposals().map(({title, members, source}) =>
    [title, members.map((member) => member.title), source]),
    [[null, ["Arrival", "Contact"], "photo_recognition"]]);
  assert.deepEqual(barcodeBoxSetProposals({includePhoto: false}), []);
  for (const transition of ["reject", "no-match", "navigation"]) {
    photoAiImport.provider = "openai";
    decoded = [];
    photoAiNode("File").handlers.change({target: {files: [{size: 55, name: "case.jpg"}]}});
    const pending = photoAiNode("Form").handlers.submit({preventDefault: noop});
    assert.equal(photoAiNode("Scan").hidden, false);
    const url = photoAiNode("ScanImage").src;
    if (transition === "reject") recognize.reject(new Error("network"));
    else if (transition === "no-match") recognize.resolve({match: null});
    else {
      resetPhotoAiImport();
      assert.equal(photoAiNode("Scan").hidden, true);
      recognize.resolve({match, evidence});
    }
    await pending;
    assert.equal(photoAiNode("Scan").hidden, true);
    assert.equal(photoAiNode("Form")["aria-busy"], "false");
    assert.equal(revoked.at(-1), url);
  }
}
run().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        outcome = subprocess.run(
            [NODE], input=script + harness, encoding="utf-8", capture_output=True, timeout=15, check=False,
        )
        self.assertEqual(outcome.returncode, 0, outcome.stderr)


@unittest.skipUnless(DATABASE_URL, "PostgreSQL test database is not configured")
class PhotoReviewPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.client = next_app.create_app().test_client()
        token = uuid.uuid4().hex
        self.title = f"The Odyssey (photo review {token})"
        self.barcode = str(int(token, 16))[:13]
        self.import_request = {
            "title": self.title,
            "year": "2026",
            "barcode": self.barcode,
            "importMode": "movie",
            "metadataPreview": {"proposal": {"movieUpdates": {"title": self.title, "edition": "Wrong pressing"}}},
            "releaseCandidate": {
                "format": "4K UHD + Blu-ray", "edition": "Reviewed pressing",
                "audioTracks": [{"languageCode": "de", "codec": "pcm"}],
            },
        }
        self.addCleanup(self.delete_movies)

    def delete_movies(self):
        with psycopg.connect(DATABASE_URL) as conn:
            conn.execute("DELETE FROM movies WHERE title = %s", (self.title,))

    def import_photo(self, mode, **fields):
        return self.client.post(
            "/api/next/import/movie", json={**self.import_request, "photoReviewMode": mode, **fields},
        )

    def stored_movies(self):
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            rows = conn.execute("SELECT id FROM movies WHERE title = %s ORDER BY created_at", (self.title,))
            return [next_app.movie_entity(conn, row["id"]) for row in rows.fetchall()]

    def test_review_persists_only_confirmed_fields_and_never_adopts_an_existing_release(self):
        preview = self.import_photo("preview")
        self.assertEqual(preview.status_code, 200, preview.get_data(as_text=True))
        draft = preview.json["draft"]
        self.assertEqual(draft["edition"], "Reviewed pressing")
        self.assertEqual(draft["audioTracks"][0]["languageCode"], "de")
        self.assertEqual(self.stored_movies(), [])

        english_sdh = {"languageCode": "en", "subtitleType": "sdh"}
        dutch_full = {"languageCode": "nl", "subtitleType": "full"}
        draft["discs"] = [
            {"discType": "uhd_bluray", "discRole": "feature", "audioTracks": [{"languageCode": "en"}],
             "subtitles": [english_sdh]},
            {"discType": "bluray", "discRole": "feature", "audioTracks": [{"languageCode": "fr"}]},
            {"discType": "bluray", "discRole": "bonus", "notes": "Interviews"},
        ]
        draft["discCount"] = 3
        created = self.import_photo("new", photoDraft=draft)
        self.assertEqual(created.status_code, 201, created.get_data(as_text=True))
        movie, = self.stored_movies()
        self.assertEqual(movie["disc_count"], 3)
        self.assertEqual(movie["edition"], "Reviewed pressing")
        self.assertEqual([disc["subtitles"] for disc in movie["discs"]], [[english_sdh], [], []])
        self.assertEqual(
            [[track["languageCode"] for track in disc["audioTracks"]] for disc in movie["discs"]],
            [["en"], ["fr"], []],
        )

        existing = self.import_photo("preview")
        self.assertEqual(existing.status_code, 200, existing.get_data(as_text=True))
        self.assertEqual([row["id"] for row in existing.json["editions"]], [str(movie["id"])])
        blocked = self.import_photo("new", photoDraft=draft)
        self.assertEqual(blocked.status_code, 409, blocked.get_data(as_text=True))
        self.assertEqual(len(self.stored_movies()), 1)

        bonus_id = movie["discs"][2]["id"]
        supplement = self.client.patch(f"/api/next/movies/{movie['id']}", json={
            "photoSupplement": {
                "discAudio": [{"id": bonus_id, "audioTracks": [{"languageCode": "es"}]}],
                "discSubtitles": [{"id": bonus_id, "subtitles": [dutch_full]}],
                "discSpecs": [{"id": bonus_id, "regions": ["B"], "screenRatios": "2.39:1", "label": "Behind the scenes"}],
            },
        })
        self.assertEqual(supplement.status_code, 200, supplement.get_data(as_text=True))
        augmented, = self.stored_movies()
        self.assertEqual(augmented["discs"][:2], movie["discs"][:2])
        self.assertEqual(augmented["discs"][2]["audioTracks"][0]["languageCode"], "es")
        self.assertEqual(augmented["discs"][2]["subtitles"], [dutch_full])
        self.assertEqual(augmented["discs"][2]["regions"], ["B"])
        self.assertEqual(augmented["discs"][2]["screenRatios"], ["2.39:1"])
        self.assertEqual(augmented["discs"][2]["label"], "Behind the scenes")
        self.assertEqual(augmented["discs"][2]["notes"], "Interviews")
        self.assertEqual(augmented["discs"][2]["id"], bonus_id)
        rejected = self.client.patch(f"/api/next/movies/{movie['id']}", json={
            "photoSupplement": {"discSpecs": [{"id": bonus_id, "regions": ["A"]}]},
        })
        self.assertEqual(rejected.status_code, 409, rejected.get_data(as_text=True))
        unchanged, = self.stored_movies()
        self.assertEqual(unchanged["updated_at"], augmented["updated_at"])

        alternate = self.import_photo("alternate", photoDraft={
            "title": self.title, "edition": "Another pressing", "subtitles": [dutch_full],
        })
        self.assertEqual(alternate.status_code, 201, alternate.get_data(as_text=True))
        first, second = self.stored_movies()
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            self.assertEqual(next_app.movie_technical_spec_entity(conn, second["id"])["subtitles"], [dutch_full])
        self.assertEqual(first["id"], movie["id"])
        self.assertEqual(second["edition"], "Another pressing")
        self.assertIsNone(second["barcode"])

    def test_supplement_creates_or_completes_the_reviewed_disc_breakdown(self):
        uhd = {"discType": "uhd_bluray", "discRole": "feature", "audioTracks": [{"languageCode": "en"}]}
        bluray = {"discType": "bluray", "discRole": "feature", "audioTracks": [{"languageCode": "it"}]}
        bonus = {"discType": "bluray", "discRole": "bonus", "audioTracks": [{"languageCode": "en"}]}
        cases = (
            ("new", {"barcode": self.barcode}, {"discCount": 3, "discs": [uhd, bluray, bonus]}),
            ("alternate", {"discCount": 3, "discs": [{**uhd, "audioTracks": []}]}, {
                "discAdditions": [bluray, bonus],
            }),
        )
        for mode, seed, supplement in cases:
            with self.subTest(mode=mode):
                result = self.import_photo(mode, photoDraft={"title": self.title, "year": 2026, **seed})
                self.assertEqual(result.status_code, 201, result.get_data(as_text=True))
                movie = self.stored_movies()[-1]
                path = f"/api/next/movies/{movie['id']}"
                if mode == "alternate":
                    supplement["discAudio"] = [{"id": movie["discs"][0]["id"], "audioTracks": uhd["audioTracks"]}]
                    ambiguous = self.client.patch(path, json={"photoSupplement": {"discAdditions": [uhd]}})
                    self.assertEqual(ambiguous.status_code, 409)
                    self.assertEqual(self.stored_movies()[-1]["discs"], movie["discs"])
                saved = self.client.patch(path, json={"photoSupplement": supplement})
                self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))
                reloaded = self.stored_movies()[-1]
                self.assertEqual(reloaded["disc_count"], 3)
                self.assertEqual(
                    [(disc["discType"], disc["discRole"], [track["languageCode"] for track in disc["audioTracks"]])
                     for disc in reloaded["discs"]],
                    [("uhd_bluray", "feature", ["en"]), ("bluray", "feature", ["it"]), ("bluray", "bonus", ["en"])],
                )
                if mode == "alternate":
                    self.assertEqual(reloaded["discs"][0]["id"], movie["discs"][0]["id"])

    def test_barcode_catalogue_discs_are_reviewable_and_removed_discs_do_not_reappear(self):
        body = {
            "releaseCandidate": None,
            "metadataPreview": {
                "proposal": {"movieUpdates": {"title": self.title}, "discs": [
                    {"discType": "dvd", "label": "unselected"}
                ]},
                "results": [{
                    "entrypoint": "search_barcode", "status": "hit", "namesRelease": True,
                    "catalogDiscs": [{"discType": "bluray", "audioTracks": [{"languageCode": "fr"}]}],
                }],
            },
        }
        preview = self.import_photo("preview", **body)
        self.assertEqual(preview.status_code, 200, preview.get_data(as_text=True))
        draft = preview.json["draft"]
        self.assertEqual(draft.pop("discs"), [{"discType": "bluray", "audioTracks": [{"languageCode": "fr"}]}])
        created = self.import_photo("new", photoDraft=draft, **body)
        self.assertEqual(created.status_code, 201, created.get_data(as_text=True))
        movie, = self.stored_movies()
        self.assertEqual(movie["discs"], [])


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
        with patch.object(photo, "_recognize", return_value={"match": None}) as recognize:
            self.assertEqual(self.send_photo().json, {"match": None})
            profile, key, prompt, _ = recognize.call_args.args
            self.assertEqual((profile["model"], key, prompt), ("vision-two", "second-test-key", "two"))
            self.assertEqual(self.send_photo().status_code, 429)
            recognize.assert_called_once()

        edited = self.client.put(ADMIN, json={**settings, "activePrompt": "", "defaultProfile": "first"})
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(self.client.put(ADMIN, json=settings).status_code, 409)
        with patch.object(photo.time, "time", return_value=self.values[photo.RATE_KEY] + 4):
            with patch.object(photo, "_recognize", return_value={"match": {"title": "Arrival", "year": 2016}}) as recognize:
                self.assertEqual(self.send_photo().json, {"match": {"title": "Arrival", "year": 2016}})
                self.assertEqual(recognize.call_args.args[1:3], ("test-key", photo.DEFAULT_PROMPT))

    def test_recognition_returns_release_evidence_without_catalog_writes(self):
        self.save_config()
        cursor = self.conn.cursor.return_value.__enter__()
        cursor.reset_mock()
        photo._set_setting.reset_mock()
        with patch.object(photo.requests, "post") as send:
            reply = send.return_value.__enter__.return_value
            reply.status_code = 200
            reply.iter_content.return_value = [json.dumps(vision_reply(json.dumps({
                "title": None, "year": None, "barcode": "4006381333931",
                "boxSet": {"title": "Film Collection", "filmCount": 2, "members": [
                    {"title": "Arrival", "audioTracks": [{"languageCode": "nl"}],
                     "hdrFormats": ["Dolby Vision"], "discs": [
                         {"number": 1, "specs": {"hdr": ["dolby_vision"]}},
                     ]},
                    {"title": "Contact"},
                ]},
                "audioTracks": [{"languageCode": "fr"}], "hdrFormats": ["HDR"],
                "discs": [{"kind": "bonus", "contents": ["Interviews"]}],
            }))).encode()]
            response = self.send_photo()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertIsNone(response.json["match"])
        self.assertEqual(response.json["evidence"]["barcode"], "4006381333931")
        self.assertEqual(response.json["evidence"]["discs"][0]["contents"], ["Interviews"])
        member, unspecified = response.json["evidence"]["boxSet"]["members"]
        self.assertEqual(member["audioTracks"][0]["languageCode"], "nl")
        self.assertEqual(member["hdrFormats"], ["Dolby Vision"])
        self.assertEqual(member["discs"][0]["specs"]["hdr"], ["dolby_vision"])
        self.assertEqual(unspecified, {"title": "Contact", "year": None})
        self.assertEqual(response.json["evidence"]["audioTracks"][0]["languageCode"], "fr")
        self.assertEqual(response.json["evidence"]["hdrFormats"], ["HDR"])
        self.assertEqual([call.args[1][0] for call in cursor.execute.call_args_list], [photo.SETTINGS_KEY, photo.RATE_KEY])
        photo._set_setting.assert_called_once()
        self.assertEqual(photo._set_setting.call_args.args[1], photo.RATE_KEY)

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

    def test_native_mobile_token_may_recognize_but_other_tokens_may_not(self):
        self.save_config()
        native = {"id": "user", "apiToken": {"id": "t", "permissionKeys": ["collection.add"], "clientKind": "ios"}}
        handmade = {"id": "user", "apiToken": {"id": "t", "permissionKeys": ["collection.add"], "clientKind": None}}
        self.denied_tokens.side_effect = lambda conn, actor, **kw: (
            None if not actor.get("apiToken") else (_ for _ in ()).throw(photo.NextApiError("No tokens", 403))
        )

        self.user.return_value = native
        self.assertEqual(self.client.get(RECOGNITION).json, {"provider": "openai"})
        with patch.object(photo, "_recognize", return_value={"match": None}):
            self.assertEqual(self.send_photo().status_code, 200)
        self.denied_tokens.assert_not_called()

        self.user.return_value = handmade
        self.assertEqual(self.client.get(RECOGNITION).status_code, 403)
        self.assertEqual(self.send_photo().status_code, 403)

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
            (200, b'{"choices":[{"finish_reason":"length","message":{"content":"untrusted-provider-message"}}]}',
             None, "response_truncated"),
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
