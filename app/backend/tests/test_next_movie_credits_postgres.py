"""Cast and crew for the linked apps, against PostgreSQL.

TMDB is replaced by a function; everything else is real. The CI database is shared
with other modules, so every assertion is about this module's own films.
"""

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
        from app.backend import next_metadata as metadata
        from app.backend import next_movie_credits as credits
    except ModuleNotFoundError as exc:
        if exc.name != "app":
            raise
        import next_app as na
        import next_metadata as metadata
        import next_movie_credits as credits
except ModuleNotFoundError as exc:  # pragma: no cover - minimal environments
    if exc.name not in {"flask", "psycopg", "cbor2", "argon2", "jwt", "segno", "PIL"}:
        raise
    na = None

DATABASE_URL = os.environ.get("DATABASE_URL")
HAVE_DATABASE = bool(DATABASE_URL and psycopg is not None and na is not None)
PAGE = "/api/next/sync/bootstrap/movie-credits"


def _number():
    return str(10_000_000 + uuid.uuid4().int % 80_000_000)


def hit(*people):
    """TMDB's answer in the shape of the plugin; people are (tmdb id, name, character)."""
    return {
        "status": "ok",
        "result": {
            "status": "hit",
            "credits": [
                {
                    "role": "actor" if character else "crew",
                    "name": name,
                    "character": character,
                    "job": "" if character else "Director",
                    "tmdbId": tmdb_id,
                    "sortOrder": index,
                    "profileUrl": f"https://image.tmdb.org/t/p/w500/{tmdb_id}.jpg",
                }
                for index, (tmdb_id, name, character) in enumerate(people)
            ],
        },
    }


MISS = {"status": "ok", "result": {"status": "miss"}}
FAILURE = {"status": "error", "state": "runtime_error", "error": "timed out"}
RATE_LIMIT = {"status": "error", "state": "runtime_error", "error": "429 Client Error: Too Many Requests"}


@unittest.skipUnless(HAVE_DATABASE, "PostgreSQL test database is not configured")
class MovieCreditsPostgresTests(unittest.TestCase):
    def setUp(self):
        self.client = na.app.test_client()
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True)
        self.addCleanup(self.db.close)
        self.prefix = f"credits-{uuid.uuid4().hex[:8]}"
        self.addCleanup(self._cleanup)
        self.asked = []

    def _cleanup(self):
        with self.db.cursor() as cur:
            cur.execute("DELETE FROM movies WHERE title LIKE %s", (f"{self.prefix}%",))
            cur.execute("DELETE FROM people WHERE name LIKE %s", (f"{self.prefix}%",))
            cur.execute("DELETE FROM users WHERE username LIKE %s", (f"{self.prefix}%",))

    def person(self, name="Actor"):
        return _number(), f"{self.prefix} {name}"

    def push(self, tmdb_id=None, *, entity_id=None, title="Film", mutation_id=None, **payload):
        """What a phone sends."""
        body = {"title": f"{self.prefix} {title}", "format": "4K UHD", **payload}
        if tmdb_id:
            body["metadata"] = {"tmdb_id": tmdb_id}
        mutation = {
            "clientMutationId": mutation_id or str(uuid.uuid4()),
            "entityType": "movie",
            "operation": "upsert",
            "payload": body,
        }
        if entity_id:
            mutation["entityId"] = entity_id
        else:
            mutation["clientEntityId"] = str(uuid.uuid4())
        with patch.object(na, "require_next_authenticated_user", return_value={"id": None, "role": "owner"}):
            answer = self.client.post(
                "/api/next/sync/mutations", json={"clientId": self.prefix, "mutations": [mutation]}
            )
        self.assertEqual(answer.status_code, 200, answer.data)
        result = answer.get_json()["results"][0]
        self.assertEqual(result["status"], "applied", result)
        return result["entityId"]

    def look_up(self, answers):
        """One worker pass over this module's own films."""
        mine = {str(row["id"]) for row in self.rows("SELECT id FROM movies WHERE title LIKE %s", f"{self.prefix}%")}
        every_film = credits.films_to_look_up

        def own_films(conn, *, limit):
            return [film for film in every_film(conn, limit=100_000) if str(film[0]) in mine][:limit]

        def fetch(identity):
            self.asked.append(identity)
            return answers[identity] if isinstance(answers, dict) and identity in answers else answers["*"]

        with patch.object(credits, "films_to_look_up", own_films):
            with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
                return credits.look_up_credits(conn, fetch)

    def rows(self, sql, *params):
        with self.db.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def changes(self, movie_id):
        return [
            row["payload"]["entity"]
            for row in self.rows(
                "SELECT payload FROM sync_changes WHERE entity_type='movie_credits' AND entity_id=%s ORDER BY revision",
                str(movie_id),
            )
        ]

    def page(self, **params):
        with patch.object(na, "require_next_authenticated_user", return_value={"id": None, "role": "owner"}):
            answer = self.client.get(PAGE, query_string=params)
        self.assertEqual(answer.status_code, 200, answer.data)
        return answer.get_json()

    # -- a film from the phone -------------------------------------------------

    def test_a_pushed_film_gets_its_cast_and_the_phone_receives_it(self):
        tmdb_id = _number()
        actor, director = self.person("Actor"), self.person("Director")
        movie_id = self.push(tmdb_id)
        before = self.rows("SELECT title, metadata, updated_at FROM movies WHERE id=%s", movie_id)

        self.look_up({"*": hit((*actor, "Neo"), (*director, ""))})

        self.assertEqual(self.asked, [f"movie:tmdb:{tmdb_id}"])
        [entity] = self.changes(movie_id)
        self.assertEqual(entity["movieId"], movie_id)
        self.assertEqual(entity["state"], "ready")
        first, second = entity["credits"]
        self.assertEqual(
            {key: first[key] for key in ("tmdbId", "name", "department", "character", "sortOrder", "profileUrl")},
            {
                "tmdbId": actor[0],
                "name": actor[1],
                "department": "cast",
                "character": "Neo",
                "sortOrder": 0,
                "profileUrl": f"https://image.tmdb.org/t/p/w500/{actor[0]}.jpg",
            },
        )
        self.assertNotIn("birthday", first)
        self.assertEqual((second["department"], second["job"]), ("crew", "Director"))
        # The film itself is as the phone sent it.
        self.assertEqual(self.rows("SELECT title, metadata, updated_at FROM movies WHERE id=%s", movie_id), before)

    def test_an_ordinary_edit_and_a_second_pass_ask_nothing(self):
        movie_id = self.push(_number())
        self.look_up({"*": hit((*self.person(), "Neo"))})
        self.push(entity_id=movie_id, notes="On the top shelf")
        self.look_up({"*": MISS})
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(len(self.changes(movie_id)), 1)

    def test_a_corrected_tmdb_id_replaces_the_cast(self):
        wrong, right = _number(), _number()
        old, new = self.person("Wrong"), self.person("Right")
        movie_id = self.push(wrong)
        self.look_up({"*": hit((*old, "Neo"))})
        self.push(right, entity_id=movie_id)
        self.look_up({f"movie:tmdb:{right}": hit((*new, "Trinity"))})
        self.assertEqual([credit["name"] for credit in self.changes(movie_id)[-1]["credits"]], [new[1]])

    def test_a_corrected_id_tmdb_does_not_know_clears_the_cast(self):
        movie_id = self.push(_number())
        self.look_up({"*": hit((*self.person(), "Neo"))})
        self.push(_number(), entity_id=movie_id)
        self.look_up({"*": MISS})
        last = self.changes(movie_id)[-1]
        self.assertEqual((last["state"], last["credits"]), ("unavailable", []))

    def test_a_film_without_an_id_is_unavailable_and_never_searched_by_title(self):
        movie_id = self.push()
        self.look_up({})
        self.assertEqual(self.asked, [])
        self.assertEqual(self.changes(movie_id), [{"movieId": movie_id, "state": "unavailable", "credits": []}])

    def test_an_imdb_id_is_enough(self):
        movie_id = self.push()
        with self.db.cursor() as cur:
            cur.execute("UPDATE movies SET metadata=%s WHERE id=%s", (Jsonb({"imdb_id": "tt0133093"}), movie_id))
        self.look_up({"movie:imdb:tt0133093": hit((*self.person(), "Neo"))})
        self.assertEqual(self.changes(movie_id)[0]["state"], "ready")

    def test_a_show_is_never_asked_for_in_the_film_namespace(self):
        self.push(_number(), media_type="SHOW")
        self.look_up({})
        self.assertEqual(self.asked, [])

    def test_the_plugin_is_asked_by_id_and_returns_the_cast(self):
        """The real plugin, with only the HTTP call replaced."""
        paths = []

        class Answer:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                people = {"cast": [{"id": 6384, "name": "Someone", "character": "Neo"}], "crew": []}
                return {"id": 603, "title": "A film", "name": "A show", "credits": people, "aggregate_credits": people}

        def get(_session, url, **_):
            paths.append(url.split("/3", 1)[1])
            return Answer()

        with (
            patch("requests.Session.get", get),
            patch.object(credits, "tmdb_context", return_value={"secrets": {"apiKey": "x"}, "settings": {}}),
        ):
            fetch = credits.tmdb_fetcher(None)
            film, show = fetch("movie:tmdb:603"), fetch("show:tmdb:1399")
        self.assertEqual(paths, ["/movie/603", "/tv/1399"])
        for execution in (film, show):
            self.assertEqual(execution["status"], "ok", execution)
            self.assertEqual(execution["result"]["credits"][0]["name"], "Someone")

    # -- when TMDB does not answer ----------------------------------------------

    def test_a_failure_is_retried_later_and_sends_nothing(self):
        movie_id = self.push(_number())
        self.assertEqual(self.look_up({"*": FAILURE})["failed"], 1)
        self.assertEqual(self.changes(movie_id), [])
        self.look_up({"*": MISS})
        self.assertEqual(len(self.asked), 1)
        with self.db.cursor() as cur:
            cur.execute("UPDATE movie_credit_lookups SET retry_after=now() WHERE movie_id=%s", (movie_id,))
        self.look_up({"*": hit((*self.person(), "Neo"))})
        self.assertEqual(self.changes(movie_id)[0]["state"], "ready")

    def test_a_rate_limit_stops_the_batch_and_marks_no_film(self):
        self.push(_number(), title="One")
        self.push(_number(), title="Two")
        self.assertTrue(self.look_up({"*": RATE_LIMIT})["pause"])
        self.assertEqual(len(self.asked), 1)
        self.look_up({"*": MISS})
        self.assertEqual(len(self.asked), 3)

    def test_the_newest_film_goes_before_the_backlog(self):
        with self.db.cursor() as cur:
            old = self.push(_number(), title="Old")
            cur.execute("UPDATE movies SET created_at=now() - interval '1 day' WHERE id=%s", (old,))
        newest = _number()
        self.push(newest, title="New")
        self.look_up({"*": MISS})
        self.assertEqual(self.asked[0], f"movie:tmdb:{newest}")

    # -- films that were there before --------------------------------------------

    def test_a_film_that_already_had_a_cast_is_not_asked_about(self):
        movie_id = self.push(_number())
        with self.db.cursor() as cur:
            cur.execute("INSERT INTO people (public_id, name) VALUES (%s, %s) RETURNING id", (self.prefix, self.prefix))
            cur.execute(
                "INSERT INTO movie_credits (movie_id, person_id, credit_type) VALUES (%s, %s, 'actor')",
                (movie_id, cur.fetchone()["id"]),
            )
        self.look_up({"*": MISS})
        self.assertEqual(self.asked, [])
        [entity] = [item for item in self.all_pages() if item["movieId"] == movie_id]
        self.assertEqual((entity["state"], len(entity["credits"])), ("ready", 1))

    def test_a_metadata_refresh_replaces_the_cast_and_sends_it_once(self):
        old, new = self.person("Old"), self.person("New")
        movie_id = self.push(_number())
        self.look_up({"*": hit((*old, "Neo"))})
        listed = metadata.plugin_credit_updates(
            hit((*new, "Neo"))["result"], {}, plugin_id="tmdb", source_label="TMDb", source_ref="x"
        )
        for _ in range(2):
            with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
                metadata.apply_metadata_proposal(conn, movie_id, {"credits": listed})
        sent = self.changes(movie_id)
        self.assertEqual(len(sent), 2)
        self.assertEqual([credit["name"] for credit in sent[-1]["credits"]], [new[1]])

    # -- people ------------------------------------------------------------------

    def test_two_actors_with_the_same_name_stay_two_people(self):
        one, two = self.person("Same Name"), self.person("Same Name")
        movie_id = self.push(_number())
        self.look_up({"*": hit((*one, "Neo"), (*two, "Trinity"))})
        entity = self.changes(movie_id)[0]
        self.assertEqual([credit["tmdbId"] for credit in entity["credits"]], [one[0], two[0]])
        self.assertEqual(len({credit["personId"] for credit in entity["credits"]}), 2)

    def test_a_person_known_only_by_name_is_still_recognised(self):
        actor = self.person("Known")
        with self.db.cursor() as cur:
            cur.execute("INSERT INTO people (public_id, name) VALUES (%s, %s) RETURNING id", (self.prefix, actor[1]))
            person_id = str(cur.fetchone()["id"])
        movie_id = self.push(_number())
        self.look_up({"*": hit((*actor, "Neo"))})
        self.assertEqual(self.changes(movie_id)[0]["credits"][0]["personId"], person_id)

    def test_the_first_visit_to_a_person_fetches_the_biography(self):
        self.push(_number())
        self.look_up({"*": hit((*self.person(), "Neo"))})
        person_id = str(self.rows("SELECT id FROM people WHERE name LIKE %s", f"{self.prefix}%")[0]["id"])

        def fetched(conn, person_uuid, **_):
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE people SET metadata = metadata || %s WHERE id=%s",
                    (Jsonb({"person_metadata_fetched_at": "2026-12-23T00:00:00Z"}), person_uuid),
                )

        with (
            patch.object(na, "require_any_next_permission", return_value={"id": None, "role": "owner"}),
            patch.object(na, "actor_can_view_person", return_value=True),
            patch.object(na, "refresh_person_metadata", side_effect=na.NextApiError("No key", 409)) as refresh,
        ):
            self.assertEqual(self.client.get(f"/api/next/people/{person_id}").status_code, 200)
            refresh.side_effect = fetched
            self.assertEqual(self.client.get(f"/api/next/people/{person_id}").status_code, 200)
            self.assertEqual(self.client.get(f"/api/next/people/{person_id}").status_code, 200)
            self.assertEqual(refresh.call_count, 2)

    # -- reading everything --------------------------------------------------------

    def all_pages(self, limit=2):
        entities, after = [], None
        while True:
            page = self.page(limit=limit, **({"after": after} if after else {}))
            self.assertLessEqual(len(page["movieCredits"]), limit)
            entities += page["movieCredits"]
            after = page["nextAfter"]
            if page["done"]:
                self.assertIsNone(after)
                return entities

    def test_the_pages_hold_every_film_once_with_its_whole_list(self):
        movies = [self.push(_number(), title=f"Film {index}") for index in range(5)]
        self.look_up({"*": hit((*self.person("A"), "Neo"), (*self.person("B"), "Trinity"))})
        waiting = self.push(_number(), title="Waiting")
        with patch.object(credits, "tmdb_context", return_value={}):
            entities = self.all_pages()
        ids = [entity["movieId"] for entity in entities]
        self.assertEqual(ids, sorted(set(ids)))
        found = {entity["movieId"]: entity for entity in entities}
        self.assertEqual([len(found[movie_id]["credits"]) for movie_id in movies], [2] * 5)
        self.assertEqual(found[waiting]["state"], "pending")
        # Without a TMDB key nothing is coming.
        with patch.object(credits, "tmdb_context", return_value=None):
            found = {entity["movieId"]: entity for entity in self.all_pages()}
        self.assertEqual(found[waiting]["state"], "unavailable")

    def test_the_delta_serves_the_change(self):
        movie_id = self.push(_number())
        since = self.rows("SELECT revision FROM sync_state WHERE id='global'")[0]["revision"]
        self.look_up({"*": hit((*self.person(), "Neo"))})
        with patch.object(na, "require_next_authenticated_user", return_value={"id": None, "role": "owner"}):
            answer = self.client.get("/api/next/sync/delta", query_string={"since": since}).get_json()
            state = self.client.get("/api/next/sync/state").get_json()
        [change] = [item for item in answer["changes"] if item["entity_id"] == movie_id]
        self.assertEqual((change["entity_type"], change["operation"]), ("movie_credits", "upsert"))
        self.assertIn("movie_credits", state["supportedEntityTypes"])


if __name__ == "__main__":
    unittest.main()
