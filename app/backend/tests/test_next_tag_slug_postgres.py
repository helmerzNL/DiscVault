"""Tag names in any script get a tag of their own.

The slug is the upsert key (`UNIQUE (user_id, slug)`), so two names that share one
are one tag, and the second renames the first. A slug built from a-z and 0-9 only
gave every Cyrillic or Chinese name the same `tag`.

Point `DATABASE_URL` at a database with every migration applied; without it these
skip.
"""

import os
import sys

repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from .sync_wizard_support import WizardCase, needs_database


@needs_database
class TagSlugTests(WizardCase):
    def create(self, name, color=None):
        with self.actor(permissions=("watchlist.manage",)):
            resp = self.client.post("/api/next/tags", json={"name": name, "color": color})
        self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
        return resp.get_json()["tag"]

    def stored(self):
        with self.db.cursor() as cur:
            cur.execute("SELECT name, slug FROM tags WHERE user_id=%s ORDER BY created_at", (self.owner_id,))
            return [(row["name"], row["slug"]) for row in cur.fetchall()]

    def legacy_row(self, name, slug):
        """A row as the a-z-only slug stored it."""
        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO tags (user_id, name, slug) VALUES (%s, %s, %s) RETURNING id",
                (self.owner_id, name, slug),
            )
            return str(cur.fetchone()["id"])

    def test_non_latin_names_are_separate_tags(self):
        ids = {self.create(name)["id"] for name in ("Фантастика", "Комедия", "科幻", "喜剧")}
        self.assertEqual(len(ids), 4)
        self.assertEqual([slug for _, slug in self.stored()], ["фантастика", "комедия", "科幻", "喜剧"])

    def test_vowel_signs_keep_names_apart(self):
        self.assertNotEqual(self.create("की")["id"], self.create("कू")["id"])

    def test_names_without_letters_or_digits_are_separate_tags(self):
        first, second = self.create("🎬"), self.create("❤️")
        self.assertNotEqual(first["id"], second["id"])
        self.assertRegex(first["slug"], r"^tag-[0-9a-f]{12}$")
        self.assertEqual(self.create("🎬")["id"], first["id"])

    def test_ascii_slugs_are_unchanged(self):
        for name, slug in (("Sci Fi", "sci-fi"), ("  4K_UHD! ", "4k-uhd"), ("Tag", "tag")):
            self.assertEqual(self.create(name)["slug"], slug)

    def test_same_name_again_is_the_same_tag(self):
        for first, second in (("Sci Fi", "sci-fi"), ("Ужасы", "УЖАСЫ"), ("Caf\u00e9", "Cafe\u0301")):
            tag = self.create(first, color="#111111")
            again = self.create(second)
            self.assertEqual((again["id"], again["slug"], again["color"]), (tag["id"], tag["slug"], "#111111"))

    def test_row_stored_as_tag_is_not_overwritten_and_is_found_by_name(self):
        legacy = self.legacy_row("Фантастика", "tag")
        self.assertNotEqual(self.create("Комедия")["id"], legacy)
        literal = self.create("Tag")
        self.assertNotEqual(literal["id"], legacy)
        self.assertEqual(literal["slug"], "tag-2")
        self.assertEqual(self.create("Tag")["id"], literal["id"])
        again = self.create("фантастика")
        self.assertEqual((again["id"], again["slug"]), (legacy, "tag"))

    def test_row_with_a_lossy_slug_is_not_overwritten(self):
        legacy = self.legacy_row("Amélie", "am-lie")
        other = self.create("Am lie")
        self.assertNotEqual(other["id"], legacy)
        self.assertEqual(other["slug"], "am-lie-2")
        self.assertEqual(self.create("am-lie")["id"], other["id"])
        self.assertEqual(self.create("Amélie")["id"], legacy)
