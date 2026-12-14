"""The demo library without a database: the gate, the data and the lookup refusals."""

import os
import unittest
from unittest.mock import patch

try:
    from app.backend import next_demo_library as demo
    from app.backend import next_metadata
except ModuleNotFoundError as exc:  # pragma: no cover - minimal environments
    if exc.name not in {"app", "flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    try:
        import next_demo_library as demo
        import next_metadata
    except ModuleNotFoundError as inner:
        if inner.name not in {"flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
            raise
        demo = None
        next_metadata = None


@unittest.skipIf(demo is None, "server dependencies are not installed")
class DemoLibraryGateTests(unittest.TestCase):
    def test_only_the_value_true_offers_the_demo_library(self):
        for value, expected in (
            ("True", True),
            ("true", True),
            (" TRUE ", True),
            ("", False),
            ("1", False),
            ("yes", False),
            ("False", False),
        ):
            with self.subTest(value=value), patch.dict(os.environ, {"MobileAppReview": value}):
                self.assertIs(demo.offered(), expected)

    def test_the_demo_library_is_not_offered_without_the_variable(self):
        with patch.dict(os.environ):
            os.environ.pop("MobileAppReview", None)
            self.assertFalse(demo.offered())


@unittest.skipIf(demo is None, "server dependencies are not installed")
class DemoLibraryDataTests(unittest.TestCase):
    def setUp(self):
        self.data = demo.load_data()

    def test_titles_and_box_set_names_are_unique(self):
        titles = [film["title"] for film in self.data["films"]]
        self.assertEqual(len(titles), len(set(titles)))
        names = [box["name"] for box in self.data["boxSets"]]
        self.assertEqual(len(names), len(set(names)))

    def test_every_picture_named_in_the_data_is_shipped_and_servable(self):
        names = set()
        for film in self.data["films"]:
            names.update((film.get("poster"), film.get("backdrop")))
        for entry in (*self.data["wishlist"], *self.data["boxSets"]):
            names.add(entry.get("poster"))
        names.discard(None)
        self.assertGreater(len(names), 0)
        for name in sorted(names):
            with self.subTest(name=name):
                self.assertRegex(f"{name}.jpg", demo._COVER_NAME)
                self.assertTrue((demo.COVERS_DIR / f"{name}.jpg").is_file())

    def test_references_inside_the_data_resolve(self):
        titles = {film["title"] for film in self.data["films"]}
        boxes = {box["name"] for box in self.data["boxSets"]}
        tags = {tag["name"] for tag in self.data["tags"]}
        for film in self.data["films"]:
            if film.get("boxSet"):
                self.assertIn(film["boxSet"], boxes)
            self.assertLessEqual(set(film.get("tags") or []), tags)
        for loan in self.data["loans"]:
            self.assertIn(loan["film"], titles)


class _Cursor:
    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, *_args):
        return None

    def fetchone(self):
        return self.row


class _Connection:
    """Answers one question: what is the metadata of the record asked for."""

    def __init__(self, metadata):
        self.metadata = metadata

    def cursor(self):
        return _Cursor({"metadata": self.metadata})


@unittest.skipIf(demo is None, "server dependencies are not installed")
class DemoLibraryLookupTests(unittest.TestCase):
    MOVIE_ID = "00000000-0000-0000-0000-000000000001"

    def test_a_demo_record_is_recognised_by_its_marker_only(self):
        self.assertTrue(demo.is_demo_movie(_Connection({"demo_library": True}), self.MOVIE_ID))
        self.assertFalse(demo.is_demo_movie(_Connection({}), self.MOVIE_ID))
        self.assertFalse(demo.is_demo_movie(_Connection({"demo_library": "true"}), self.MOVIE_ID))
        self.assertFalse(demo.is_demo_movie(_Connection({"demo_library": True}), "not-an-id"))

    def test_a_receiver_payload_of_a_demo_record_is_recognised(self):
        conn = _Connection({"demo_library": True})
        self.assertTrue(demo.is_demo_payload(conn, {"movieId": self.MOVIE_ID}))
        self.assertTrue(demo.is_demo_payload(conn, {"containerId": self.MOVIE_ID}))
        self.assertFalse(demo.is_demo_payload(conn, {}))

    def test_a_metadata_refresh_of_a_demo_film_asks_no_source(self):
        context = {"movie": {"metadata": {"demo_library": True}}, "technicalSpecs": {}}
        with patch.object(next_metadata, "movie_lookup_context", return_value=context), patch.object(
            next_metadata, "run_plugin_entrypoint"
        ) as plugin:
            result = next_metadata.refresh_movie_metadata(object(), self.MOVIE_ID, dry_run=False)
        plugin.assert_not_called()
        self.assertEqual(result["skipped"], "demo_library")
        self.assertFalse(result["applied"]["changed"])


if __name__ == "__main__":
    unittest.main()
