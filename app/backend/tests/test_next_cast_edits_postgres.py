"""Cast and crew a user changed, against PostgreSQL (sync-contract §4g.6)."""

import unittest
import uuid
from unittest.mock import patch

try:
    from tests import test_next_movie_credits_postgres as base
except ModuleNotFoundError:  # pragma: no cover - run from the repository root
    from app.backend.tests import test_next_movie_credits_postgres as base

if base.na is not None:
    try:
        from app.backend import next_cast_edits as edits
    except ModuleNotFoundError as exc:
        if exc.name != "app":
            raise
        import next_cast_edits as edits

OWNER = {"id": None, "role": "owner"}


def line(name, job="actor", character=None, **person):
    value = {"person": {"name": name, **person}, "job": job}
    if character:
        value["character"] = character
    return value


@unittest.skipUnless(base.HAVE_DATABASE, "PostgreSQL test database is not configured")
class CastEditPostgresTests(base.MovieCreditsPostgresTests):
    def film(self, *people):
        tmdb = base._number()
        movie_id = self.push(tmdb)
        self.look_up({"*": base.hit(*people)})
        return movie_id, tmdb

    def call(self, method, movie_id, edit_id, body=None):
        with patch.object(base.na, "require_next_authenticated_user", return_value=OWNER), patch.object(
            base.na, "actor_can_edit_visible_movie", return_value=True
        ):
            answer = self.client.open(
                f"/api/next/movies/{movie_id}/cast-edits/{edit_id}", method=method, json=body
            )
        return answer

    def put(self, movie_id, before, after, edit_id=None, status=200):
        edit_id = edit_id or str(uuid.uuid4())
        answer = self.call("PUT", movie_id, edit_id, {"from": before, "to": after})
        self.assertEqual(answer.status_code, status, answer.data)
        return edit_id, answer.get_json()

    def cast(self, movie_id):
        entity = self.changes(movie_id)[-1]
        return [(credit["name"], credit["character"] or credit["job"]) for credit in entity["credits"]]

    def test_add_change_remove_and_restore(self):
        keanu, lana = self.person("Keanu"), self.person("Lana")
        movie_id, _ = self.film((*keanu, "Neo"), (*lana, ""))
        extra = f"{self.prefix} Extra"

        add, answer = self.put(movie_id, None, line(extra, character="Smith"))
        self.assertEqual(answer["movieCredits"]["edits"][0]["status"], "local")
        self.assertIn((extra, "Smith"), self.cast(movie_id))

        change, _ = self.put(movie_id, line(keanu[1], character="Neo"), line(keanu[1], character="Thomas"))
        self.assertIn((keanu[1], "Thomas"), self.cast(movie_id))
        self.assertNotIn((keanu[1], "Neo"), self.cast(movie_id))

        removal, _ = self.put(movie_id, line(lana[1], "director"), None)
        self.assertNotIn((lana[1], "Director"), self.cast(movie_id))

        for edit_id in (add, change, removal):
            self.assertEqual(self.call("DELETE", movie_id, edit_id).status_code, 200)
        self.assertEqual(sorted(self.cast(movie_id)), sorted([(keanu[1], "Neo"), (lana[1], "Director")]))
        self.assertNotIn("edits", self.changes(movie_id)[-1])
        self.assertEqual(self.rows("SELECT 1 FROM people WHERE name=%s", extra), [])

    def test_the_same_put_twice_changes_nothing_and_a_second_change_keeps_the_source_line(self):
        keanu = self.person("Keanu")
        movie_id, _ = self.film((*keanu, "Neo"))
        first = line(keanu[1], character="Neo")
        edit_id, _ = self.put(movie_id, first, line(keanu[1], character="Thomas"))
        sent = len(self.changes(movie_id))
        self.put(movie_id, first, line(keanu[1], character="Thomas"), edit_id)
        self.assertEqual(len(self.changes(movie_id)), sent)

        self.put(movie_id, first, line(keanu[1], character="The One"), edit_id)
        self.assertEqual(self.cast(movie_id), [(keanu[1], "The One")])
        self.call("DELETE", movie_id, edit_id)
        self.assertEqual(self.cast(movie_id), [(keanu[1], "Neo")])

    def test_a_new_answer_from_tmdb_keeps_the_changes(self):
        keanu, carrie = self.person("Keanu"), self.person("Carrie")
        movie_id, tmdb = self.film((*keanu, "Neo"))
        self.put(movie_id, line(keanu[1], character="Neo"), None)
        extra = f"{self.prefix} Extra"
        self.put(movie_id, None, line(extra, character="Smith"))

        with self.db.cursor() as cur:
            cur.execute("UPDATE movie_credit_lookups SET retry_after=now() WHERE movie_id=%s", (movie_id,))
        self.look_up({"*": base.hit((*keanu, "Neo"), (*carrie, "Trinity"))})

        self.assertEqual(sorted(self.cast(movie_id)), sorted([(carrie[1], "Trinity"), (extra, "Smith")]))

    def test_a_person_is_never_taken_by_name_alone(self):
        keanu = self.person("Keanu")
        first, _ = self.film((*keanu, "Neo"))
        second, _ = self.film((*self.person("Other"), "Morpheus"))
        self.put(second, None, line(keanu[1], character="John"))
        self.assertEqual(len(self.rows("SELECT id FROM people WHERE name=%s", keanu[1])), 2)

        third, _ = self.film((*self.person("Third"), "Tank"))
        person_id = self.rows("SELECT person_id FROM movie_credits WHERE movie_id=%s", first)[0]["person_id"]
        self.put(third, None, line(keanu[1], character="Ted", personId=str(person_id)))
        self.assertEqual(
            len(self.rows("SELECT 1 FROM movie_credits WHERE person_id=%s", person_id)), 2
        )

    def test_one_of_two_namesakes_is_changed_by_id(self):
        keanu = self.person("Keanu")
        namesake = (base._number(), keanu[1])
        movie_id, _ = self.film((*keanu, "Neo"), (*namesake, "Neo"))
        first, second = self.rows(
            "SELECT person_id FROM movie_credits WHERE movie_id=%s ORDER BY sort_order", movie_id
        )
        self.assertNotEqual(first["person_id"], second["person_id"])
        self.put(movie_id, line(keanu[1], character="Neo", personId=str(first["person_id"])), None)
        left = self.rows("SELECT person_id FROM movie_credits WHERE movie_id=%s", movie_id)
        self.assertEqual([row["person_id"] for row in left], [second["person_id"]])

    def test_search_stays_inside_the_films_somebody_may_see(self):
        keanu = self.person("Keanu")
        self.film((*keanu, "Neo"))

        def names(role):
            actor = {"id": str(uuid.uuid4()), "role": role, "permissions": ["collection.view_own"]}
            with patch.object(base.na, "require_next_authenticated_user", return_value=actor), patch.object(
                base.na, "require_any_next_permission", return_value=actor
            ):
                answer = self.client.get("/api/next/people/search", query_string={"q": keanu[1]})
            self.assertEqual(answer.status_code, 200, answer.data)
            return [person["name"] for person in answer.get_json()["people"]]

        self.assertEqual(names("owner"), [keanu[1]])
        self.assertEqual(names("viewer"), [])

    def test_a_refused_line(self):
        movie_id, _ = self.film((*self.person(), "Neo"))
        self.put(movie_id, None, None, status=422)
        self.put(movie_id, None, {"person": {"name": "X"}, "job": "stunts"}, status=422)

    def test_a_changed_name_keeps_the_place_in_this_film_only(self):
        first, second = self.person("First"), self.person("Second")
        movie_id, _ = self.film((*first, "Lead"), (*second, "Side"))
        other_id, _ = self.film((*first, "Lead"))
        edit_id = str(uuid.uuid4())
        before = line(first[1], character="Lead")
        self.put(movie_id, before, line("Renamed Person", character="Lead"), edit_id=edit_id)
        self.assertEqual([name for name, _ in self.cast(movie_id)], ["Renamed Person", second[1]])
        self.assertEqual([name for name, _ in self.cast(other_id)], [first[1]])
        self.call("delete", movie_id, edit_id)
        self.assertEqual([name for name, _ in self.cast(movie_id)], [first[1], second[1]])

    def test_what_movievault_gets(self):
        keanu = self.person("Keanu")
        movie_id, _ = self.film((*keanu, "Neo"))
        # Other modules count what is in the log, so nothing of this stays behind.
        self.addCleanup(
            lambda: self.db.execute("DELETE FROM movievault_v2_contributions WHERE entity_type='film_credits'")
        )
        self.addCleanup(
            lambda: self.db.execute(
                "DELETE FROM background_jobs WHERE payload->>'reason'='cast_edit'"
            )
        )
        film_id, theirs = str(uuid.uuid4()), str(uuid.uuid4())
        imdb = f"tt{base._number()}"
        record = [{"personId": theirs, "name": keanu[1], "providerIds": {}, "character": "Neo"}]
        with self.db.cursor() as cur:
            cur.execute(
                "INSERT INTO movie_identifiers (movie_id, provider_id, identifier_type, identifier)"
                " VALUES (%s, 'imdb', 'movie_id', %s)",
                (movie_id, imdb),
            )
            cur.execute(
                "INSERT INTO movievault_credits (film_id, imdb, record, record_hash) VALUES (%s, %s, %s, 'x')",
                (film_id, imdb, base.Jsonb(record)),
            )
        self.addCleanup(lambda: self.db.execute("DELETE FROM movievault_credits WHERE film_id=%s", (film_id,)))

        change = edits.correction_for(
            self.db, movie_id, line(keanu[1], character="Neo"), line(keanu[1], character="Thomas")
        )
        self.assertEqual(change["target"], {"entityType": "film_credits", "entityId": film_id, "baseRevision": 1})
        [item] = change["changes"]
        self.assertEqual(item["expected"]["person"]["personId"], theirs)
        self.assertEqual(item["proposed"]["person"], item["expected"]["person"])
        self.assertEqual(item["proposed"]["character"], "Thomas")

        # A changed name is their line removed and a new one added.
        removal, addition = edits.correction_for(
            self.db, movie_id, line(keanu[1], character="Neo"), line("Somebody New", character="Neo")
        )["changes"]
        self.assertEqual((removal["field"], addition["field"]), ("credit:1", "credit:2"))
        self.assertNotIn("proposed", removal)
        self.assertNotIn("expected", addition)
        self.assertEqual(addition["proposed"]["person"]["name"], "Somebody New")

        # A line only another source has: sent as new when changed, not at all when removed.
        other = line("Somebody Else", "voice", "Robot (voice)")
        self.assertIsNone(edits.correction_for(self.db, movie_id, other, None))
        [item] = edits.correction_for(self.db, movie_id, other, line("Somebody Else", "voice", "Android"))["changes"]
        self.assertNotIn("expected", item)
        self.assertEqual((item["proposed"]["job"], item["proposed"]["character"]), ("voice", "Android"))

        # Somebody they already list in this job is a change of their line, not
        # a second one; without a new role there is nothing to send.
        [item] = edits.correction_for(self.db, movie_id, None, line(keanu[1], character="Thomas"))["changes"]
        self.assertEqual(item["expected"]["person"]["personId"], theirs)
        self.assertEqual(item["proposed"]["person"], item["expected"]["person"])
        self.assertEqual(item["proposed"]["character"], "Thomas")
        self.assertIsNone(edits.correction_for(self.db, movie_id, None, line(keanu[1])))
        self.assertIsNone(edits.correction_for(self.db, movie_id, None, line(keanu[1], character="Neo")))

        # Consent off: it waits. On: it is queued once and logged.
        with patch.object(base.na, "field_correction_enabled", return_value=False):
            self.put(movie_id, line(keanu[1], character="Neo"), line(keanu[1], character="Thomas"))
        self.assertEqual(self.rows("SELECT job_id FROM movie_credit_edits WHERE movie_id=%s", movie_id)[0]["job_id"], None)
        with patch.object(base.na, "field_correction_enabled", return_value=True), base.psycopg.connect(
            base.DATABASE_URL, row_factory=base.dict_row
        ) as conn:
            self.assertEqual(edits.send_edits(conn, base.na, movie_id=movie_id), 1)
            self.assertEqual(edits.send_edits(conn, base.na, movie_id=movie_id), 0)
            [edit] = edits.edits_for(conn, [movie_id])[str(movie_id)]
        self.assertEqual(edit["status"], "pending")


for _name in [name for name in dir(base.MovieCreditsPostgresTests) if name.startswith("test_")]:
    if _name not in CastEditPostgresTests.__dict__:
        setattr(CastEditPostgresTests, _name, None)

if __name__ == "__main__":
    unittest.main()
