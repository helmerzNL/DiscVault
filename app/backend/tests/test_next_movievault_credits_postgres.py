"""MovieVault's cast and crew, against PostgreSQL. Only the HTTP request is replaced.

The CI database is shared with other modules, so the tables of this feature are
emptied before and after, and every other assertion is about this module's films.
"""

import json
import os
import unittest
import uuid
from unittest.mock import patch

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:  # pragma: no cover - minimal environments
    psycopg = None

try:
    try:
        from app.backend import next_app as na
        from app.backend import next_backup as backup
        from app.backend import next_metadata as metadata
        from app.backend import next_movie_credits as credits
        from app.backend import next_movievault_credits as feed
    except ModuleNotFoundError as exc:
        if exc.name != "app":
            raise
        import next_app as na
        import next_backup as backup
        import next_metadata as metadata
        import next_movie_credits as credits
        import next_movievault_credits as feed
except ModuleNotFoundError as exc:  # pragma: no cover - minimal environments
    if exc.name not in {"flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    na = None

DATABASE_URL = os.environ.get("DATABASE_URL")
HAVE_DATABASE = bool(DATABASE_URL and psycopg is not None and na is not None)


def _number():
    return str(10_000_000 + uuid.uuid4().int % 80_000_000)


def upsert(numbers, cast=(), crew=(), film_id=None):
    return {
        "contractVersion": "credits-1",
        "operation": "upsert",
        "revision": 1,
        "filmId": film_id or str(uuid.uuid4()),
        "providerIds": numbers,
        "cast": list(cast),
        "crew": list(crew),
    }


def delete(film_id):
    return {"contractVersion": "credits-1", "operation": "delete", "revision": 2, "filmId": film_id}


@unittest.skipUnless(HAVE_DATABASE, "PostgreSQL test database is not configured")
class MovieVaultCreditsPostgresTests(unittest.TestCase):
    def setUp(self):
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.prefix = f"mvcredits-{uuid.uuid4().hex[:8]}"
        self._cleanup()
        self.addCleanup(self._cleanup)
        self.requests = []

    def _cleanup(self):
        self.run_sql("DELETE FROM movies WHERE title LIKE %s", f"{self.prefix}%")
        self.run_sql("DELETE FROM people WHERE name LIKE %s", f"{self.prefix}%")
        self.run_sql("DELETE FROM movievault_credits")
        self.run_sql("DELETE FROM movievault_credits_state")

    def run_sql(self, sql, *params):
        with self.db.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else None

    def film(self, *, tmdb=None, imdb=None, **columns):
        numbers = {key: value for key, value in (("tmdb_id", tmdb), ("imdb_id", imdb)) if value}
        row = self.run_sql(
            "INSERT INTO movies (public_id, title, format, media_type, metadata) VALUES (%s, %s, 'DVD', %s, %s) RETURNING id",
            f"{self.prefix}-{uuid.uuid4().hex}",
            f"{self.prefix} film",
            columns.get("media_type", "MOVIE"),
            Jsonb(numbers),
        )
        return row[0]["id"]

    def person(self, name="Actor", person_id=None, numbers=None, **extra):
        return {
            "personId": person_id or str(uuid.uuid4()),
            "name": f"{self.prefix} {name}",
            "providerIds": numbers or {},
            **extra,
        }

    def sync(self, *lines, cursor="c1", status=200, attributions=(), manifest=None):
        body = "\n".join(json.dumps(line) for line in lines).encode()

        def request(url, **_options):
            self.requests.append(url)
            if url.endswith("/manifest"):
                answer = manifest or {
                    "contractVersion": "credits-1",
                    "maxAgeDays": 180,
                    "attributions": list(attributions),
                    "somethingNew": True,
                }
                return 200, json.dumps(answer).encode(), {}
            answered = status if "since=" in url else 200
            return answered, body if answered == 200 else b"", {"x-next-cursor": cursor}

        with patch.object(feed, "_request", request):
            return feed.sync(lambda: psycopg.connect(DATABASE_URL, row_factory=dict_row))

    def fill(self):
        """The worker's part, over this module's own films."""
        own = f"SELECT * FROM ({credits._FILMS_SQL}) every WHERE id IN (SELECT id FROM movies WHERE title LIKE '{self.prefix}%%')"
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn, patch.object(credits, "_FILMS_SQL", own):
            return credits.fill_from_movievault(conn)

    def tmdb_answers(self, movie_id, identity, *people):
        result = {
            "status": "hit" if people else "miss",
            "credits": [{"role": "actor", "name": name, "tmdbId": number, "sortOrder": 0} for number, name in people],
        }
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            credits.store_lookup(conn, movie_id, identity, result)

    def names(self, movie_id):
        return [
            (row["name"].removeprefix(f"{self.prefix} "), row["character"], row["job"])
            for row in self.run_sql(
                "SELECT p.name, mc.character, mc.job FROM movie_credits mc JOIN people p ON p.id=mc.person_id"
                " WHERE mc.movie_id=%s ORDER BY mc.sort_order",
                movie_id,
            )
        ]

    def sent(self, movie_id):
        return [
            row["payload"]["entity"]
            for row in self.run_sql(
                "SELECT payload FROM sync_changes WHERE entity_type='movie_credits' AND entity_id=%s ORDER BY revision",
                str(movie_id),
            )
        ]

    # -- filling ------------------------------------------------------------------

    def test_a_film_without_a_key_gets_the_whole_list_and_the_apps_hear_it(self):
        number = _number()
        film = self.film(tmdb=number)
        self.sync(
            upsert(
                {"tmdb": number},
                [self.person("Neo", character="Neo"), self.person("Heard", character="Robot", voice=True)],
                [self.person("Boss", job="director"), self.person("Odd", job="best_boy")],
            )
        )
        self.assertEqual(self.fill(), 1)
        self.assertEqual(
            self.names(film),
            [("Neo", "Neo", None), ("Heard", "Robot (voice)", None), ("Boss", None, "Director")],
        )
        (entity,) = self.sent(film)
        self.assertEqual([line["department"] for line in entity["credits"]], ["cast", "cast", "crew"])
        # Not `ready`: a phone with its own TMDB key keeps the list it has today.
        self.assertEqual(entity["state"], "unavailable")
        self.assertEqual(self.fill(), 0)
        self.assertEqual(len(self.sent(film)), 1)

    def test_a_film_does_not_wait_for_tmdb_and_ends_with_the_people_of_both(self):
        number, both, twin = _number(), _number(), _number()
        film = self.film(tmdb=number)
        self.sync(
            upsert(
                {"tmdb": number},
                [
                    self.person("Both", numbers={"tmdb": both}, character="Hero"),
                    self.person("No number"),
                    self.person("Twin", numbers={"tmdb": twin}),
                    self.person("Only MovieVault"),
                ],
                [self.person("Both", numbers={"tmdb": both}, job="director")],
            )
        )
        self.assertEqual(self.fill(), 1)
        self.assertEqual(len(self.names(film)), 5)
        # A person who already has a name keeps that spelling.
        # "Twin" is somebody else at TMDB: both have a number and the numbers differ.
        self.tmdb_answers(
            film,
            f"movie:tmdb:{number}",
            *((n, f"{self.prefix} {name}") for n, name in ((both, "Both"), (_number(), "no number"), (_number(), "Twin"))),
        )
        self.assertEqual(
            sorted((name, job or "") for name, _, job in self.names(film)),
            [("Both", ""), ("Both", "Director"), ("No number", ""), ("Only MovieVault", ""), ("Twin", ""), ("Twin", "")],
        )
        # One list for the apps, and nothing left to do.
        self.assertEqual([len(entity["credits"]) for entity in self.sent(film)], [5, 6])
        self.assertEqual(self.sent(film)[-1]["state"], "ready")
        self.assertEqual(self.fill(), 0)
        # What came from MovieVault goes with MovieVault; TMDB's cast stays.
        self.run_sql("DELETE FROM movievault_credits")
        self.assertEqual(self.fill(), 1)
        self.assertEqual({name for name, _, _ in self.names(film)}, {"Both", "No number", "Twin"})
        self.assertEqual(self.fill(), 0)

    def test_nobody_to_add_is_settled_and_a_new_name_still_arrives(self):
        number, actor, film_id = _number(), _number(), str(uuid.uuid4())
        film = self.film(tmdb=number)
        same = self.person("Same", numbers={"tmdb": actor})
        self.sync(upsert({"tmdb": number}, [same], film_id=film_id))
        self.tmdb_answers(film, f"movie:tmdb:{number}", (actor, f"{self.prefix} Same"))
        self.assertEqual(self.fill(), 0)
        self.sync(upsert({"tmdb": number}, [same, self.person("New")], film_id=film_id), cursor="c2")
        self.assertEqual(self.fill(), 1)
        self.assertEqual([name for name, _, _ in self.names(film)], ["Same", "New"])

    def test_a_corrected_number_does_not_mix_two_films(self):
        first, second = _number(), _number()
        film = self.film(tmdb=first)
        self.sync(upsert({"tmdb": second}, [self.person("Second")]))
        self.tmdb_answers(film, f"movie:tmdb:{first}", (_number(), f"{self.prefix} First"))
        self.run_sql("UPDATE movies SET metadata=%s WHERE id=%s", Jsonb({"tmdb_id": second}), film)
        self.fill()
        self.assertEqual([name for name, _, _ in self.names(film)], ["First"])
        self.tmdb_answers(film, f"movie:tmdb:{second}")
        self.assertEqual([name for name, _, _ in self.names(film)], ["Second"])

    def test_a_film_filled_without_a_key_is_looked_up_once_there_is_one(self):
        number = _number()
        film = self.film(tmdb=number)
        self.sync(upsert({"tmdb": number}, [self.person()]))
        self.fill()
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            credits.adopt_existing_credits(conn)
            due = credits.films_to_look_up(conn, limit=100_000)
        self.assertIn((film, f"movie:tmdb:{number}"), due)

    def test_a_cast_from_elsewhere_stays(self):
        number = _number()
        film = self.film(tmdb=number)
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            metadata.apply_credit_updates(
                conn, movie_id=film, credits=[{"role": "actor", "name": f"{self.prefix} Imported"}]
            )
        self.sync(upsert({"tmdb": number}, [self.person("Other")]))
        self.assertEqual(self.fill(), 0)
        self.assertEqual(self.names(film), [("Imported", None, None)])

    def test_the_same_person_from_tmdb_is_tmdbs_afterwards(self):
        number, actor = _number(), _number()
        film = self.film(tmdb=number)
        self.sync(upsert({"tmdb": number}, [self.person("Same", numbers={"tmdb": actor})]))
        self.fill()
        self.tmdb_answers(film, f"movie:tmdb:{number}", (actor, f"{self.prefix} Same"))
        self.sync(cursor="c2")
        self.run_sql("DELETE FROM movievault_credits")
        told = len(self.sent(film))
        self.fill()
        self.assertEqual(self.names(film), [("Same", None, None)])
        self.assertEqual(len(self.sent(film)), told)
        self.assertEqual(self.fill(), 0)
        self.assertEqual(len(self.run_sql("SELECT 1 FROM people WHERE name=%s", f"{self.prefix} Same")), 1)

    # -- recognising ----------------------------------------------------------------

    def test_a_film_is_found_by_imdb_and_a_contradicting_tmdb_number_wins(self):
        number, imdb = _number(), f"tt{_number()}"
        by_imdb = self.film(imdb=imdb)
        corrected = self.film(tmdb=_number(), imdb=imdb)
        self.sync(upsert({"tmdb": number, "imdb": imdb}, [self.person()]))
        self.fill()
        self.assertEqual(len(self.names(by_imdb)), 1)
        self.assertEqual(self.names(corrected), [])

    def test_a_show_is_not_matched_by_a_film_number(self):
        number = _number()
        show = self.film(tmdb=number, media_type="SHOW")
        self.sync(upsert({"tmdb": number}, [self.person()]), upsert({"tmdb_tv": number}, [self.person("Tv")]))
        self.fill()
        self.assertEqual(self.names(show), [])

    def test_a_film_is_found_by_its_release(self):
        film = self.film()
        film_id, release_id, generation = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        held = self.run_sql("SELECT active_generation FROM movievault_v2_sync_state WHERE plugin_id='movievault_v2'")
        if held and held[0]["active_generation"]:
            generation = str(held[0]["active_generation"])
        else:
            self.run_sql("DELETE FROM movievault_v2_sync_state WHERE plugin_id='movievault_v2'")
            self.run_sql(
                "INSERT INTO movievault_v2_sync_state (plugin_id, origin, active_generation)"
                " VALUES ('movievault_v2', 'https://example.test', %s)",
                generation,
            )
            self.addCleanup(self.run_sql, "DELETE FROM movievault_v2_sync_state WHERE plugin_id='movievault_v2'")
        self.addCleanup(self.run_sql, "DELETE FROM movievault_v2_releases WHERE release_id=%s", release_id)
        self.run_sql(
            "INSERT INTO movievault_v2_releases"
            " (generation, release_id, film_id, canonical_title, release_title, format, revision)"
            " VALUES (%s, %s, %s, 'x', 'x', 'dvd', 1)",
            generation, release_id, film_id,
        )
        self.run_sql(
            "INSERT INTO movie_identifiers (movie_id, provider_id, identifier_type, identifier)"
            " VALUES (%s, 'movievault_v2', 'movie_id', %s)",
            film, release_id,
        )
        self.sync(upsert({}, [self.person("By release")], film_id=film_id))
        self.fill()
        self.assertEqual(self.names(film), [("By release", None, None)])

    def test_people_are_told_apart_by_number_and_not_by_name(self):
        first, second, shared = _number(), _number(), _number()
        one, two = self.film(tmdb=first), self.film(tmdb=second)
        self.sync(
            upsert({"tmdb": first}, [self.person("Twin", numbers={"tmdb": shared}), self.person("Twin")]),
            # Another personId for the same number: the contract allows that.
            upsert({"tmdb": second}, [self.person("Twin", numbers={"tmdb": shared})]),
        )
        self.fill()
        people = {
            film: [r["person_id"] for r in self.run_sql(
                "SELECT person_id FROM movie_credits WHERE movie_id=%s ORDER BY sort_order", film
            )]
            for film in (one, two)
        }
        self.assertEqual(len(set(people[one])), 2)
        self.assertEqual(people[two], people[one][:1])

    # -- changes and removal ----------------------------------------------------------

    def test_a_changed_and_a_removed_title_follow(self):
        number, film_id = _number(), str(uuid.uuid4())
        film = self.film(tmdb=number)
        self.sync(upsert({"tmdb": number}, [self.person("Old")], film_id=film_id))
        self.fill()
        self.sync(upsert({"tmdb": number}, [self.person("New")], film_id=film_id), cursor="c2")
        self.assertIn("since=c1", self.requests[-1])
        self.fill()
        self.assertEqual(self.names(film), [("New", None, None)])
        self.sync(delete(film_id), cursor="c3")
        self.fill()
        self.assertEqual(self.names(film), [])
        self.assertEqual(self.sent(film)[-1]["credits"], [])
        self.assertEqual(self.run_sql("SELECT 1 FROM people WHERE name LIKE %s", f"{self.prefix}%"), [])

    def test_a_refused_cursor_means_a_full_download(self):
        gone = str(uuid.uuid4())
        self.sync(upsert({"tmdb": _number()}, [self.person()], film_id=gone))
        kept = str(uuid.uuid4())
        result = self.sync(upsert({"tmdb": _number()}, [self.person()], film_id=kept), status=409)
        self.assertTrue(result["full"])
        self.assertEqual([str(row["film_id"]) for row in self.run_sql("SELECT film_id FROM movievault_credits")], [kept])

    def test_nothing_new_counts_as_contact_and_silence_ends_after_the_maximum_age(self):
        number = _number()
        film = self.film(tmdb=number)
        self.sync(upsert({"tmdb": number}, [self.person()]))
        self.fill()
        self.run_sql("UPDATE movievault_credits_state SET last_success_at = now() - interval '181 days'")
        self.sync(status=204, cursor="")
        self.assertEqual(self.fill(), 0)
        self.run_sql("UPDATE movievault_credits_state SET last_success_at = now() - interval '181 days'")
        self.assertEqual(self.fill(), 1)
        self.assertEqual(self.names(film), [])
        self.assertEqual(self.run_sql("SELECT 1 FROM movievault_credits"), [])

    def test_a_feed_that_is_off_changes_nothing_and_fails_nothing(self):
        number = _number()
        self.sync(upsert({"tmdb": number}, [self.person()]))
        with patch.object(feed, "_request", side_effect=feed.MovieVaultV2Error("http_error")):
            result = feed.sync_quietly(lambda: psycopg.connect(DATABASE_URL, row_factory=dict_row))
        self.assertEqual(result, {"status": "error", "errorCode": "http_error"})
        self.assertEqual(len(self.run_sql("SELECT 1 FROM movievault_credits")), 1)

    def test_a_line_that_cannot_be_read_stores_nothing(self):
        self.sync(upsert({"tmdb": _number()}, [self.person()]))
        with self.assertRaises(feed.MovieVaultV2Error):
            self.sync(upsert({}, [self.person()]), {"contractVersion": "credits-2"}, cursor="c2")
        self.assertEqual(self.run_sql("SELECT cursor FROM movievault_credits_state")[0]["cursor"], "c1")
        # A new operation is not an error.
        self.sync({"contractVersion": "credits-1", "operation": "rename"}, cursor="c3")

    # -- around it ----------------------------------------------------------------------

    def test_the_sources_are_credited_once(self):
        self.sync(
            upsert({"tmdb": _number()}, [self.person()]),
            attributions=[
                {"name": "Wikidata", "url": "https://www.wikidata.org/", "text": f"{self.prefix} Wikidata"},
                {"name": "TMDB", "url": "javascript:alert(1)", "text": f"{self.prefix} TMDB"},
            ],
        )
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            cards = na.collection_attribution_entities(conn)
        shown = [card["statement"] for card in cards if card["statement"].startswith(self.prefix)]
        plugin = any(card["pluginId"] == "tmdb" for card in cards)
        self.assertEqual(shown, [f"{self.prefix} Wikidata"] + ([] if plugin else [f"{self.prefix} TMDB"]))
        self.assertFalse(any(card["url"].startswith("javascript") for card in cards))

    def test_a_backup_holds_no_cast_from_movievault(self):
        number = _number()
        film = self.film(tmdb=number)
        other = self.film()
        self.sync(upsert({"tmdb": number}, [self.person("Downloaded", numbers={"tmdb": _number()})]))
        self.fill()
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
            metadata.apply_credit_updates(
                conn, movie_id=other, credits=[{"role": "actor", "name": f"{self.prefix} Own"}]
            )
            conn.commit()
            rows = {
                spec.name: backup.fetch_table_rows(conn, spec)
                for spec in backup.BACKUP_TABLE_SPECS
                if spec.name in {"people", "person_identifiers", "movie_credits"}
            }
        names = [row["name"] for row in rows["people"] if row["name"].startswith(self.prefix)]
        self.assertEqual(names, [f"{self.prefix} Own"])
        self.assertEqual({row["movie_id"] for row in rows["movie_credits"]} & {film, other}, {other})
        self.assertFalse([row for row in rows["person_identifiers"] if row["provider_id"] == "movievault"])


if __name__ == "__main__":
    unittest.main()
