"""The rules of series suggestions and edition Vaults, without a database.

App-Guidance ``containers-box-sets-vaults-collections.md`` §5 and §6.
"""

import unittest

try:
    from app.backend import next_film_grouping as rules
except ModuleNotFoundError as exc:  # pragma: no cover - run from app/backend
    if exc.name not in {"app", "app.backend"}:
        raise
    import next_film_grouping as rules

ALIEN = ("8091", "Alien Collection")


def disc(movie_id, film_id, *, fmt="Blu-ray", title=None, added="2026-01-01", year="1979"):
    return {
        "id": movie_id,
        "film_id": film_id,
        "title": title or f"Film {film_id}",
        "year": year,
        "format": fmt,
        "format_key": fmt,
        "edition": "",
        "barcode": "",
        "created_at": added,
    }


def container(container_id, container_type, *, title="", movies=(), items=(), identifiers=None, added="2026-01-01"):
    return {
        "id": container_id,
        "container_type": container_type,
        "title": title,
        "movie_ids": list(movies),
        "items": list(items),
        "identifiers": identifiers or {},
        "created_at": added,
    }


def films(discs):
    return {item["id"]: item["film_id"] for item in discs}


def series(*film_ids):
    return {film_id: ALIEN for film_id in film_ids}


class SeriesSuggestionTests(unittest.TestCase):
    def plan(self, discs, containers=(), answers=(), by_film=None):
        return rules.plan_series_suggestions(
            discs, list(containers), films(discs), by_film or series("348", "679", "8077"), set(answers)
        )

    def test_one_film_suggests_nothing(self):
        self.assertEqual(self.plan([disc("a", "348"), disc("a4k", "348", fmt="4K UHD")]), [])

    def test_two_films_suggest_creating_the_collection(self):
        [suggestion] = self.plan([disc("a", "348"), disc("b", "679", year="1986")])
        self.assertEqual(suggestion["kind"], "create")
        self.assertEqual(suggestion["seriesName"], "Alien Collection")
        self.assertEqual([entry["filmId"] for entry in suggestion["films"]], ["348", "679"])
        self.assertEqual(suggestion["units"], [("movie", "a"), ("movie", "b")])

    def test_a_dismissed_create_does_not_come_back(self):
        discs = [disc("a", "348"), disc("b", "679"), disc("c", "8077")]
        self.assertEqual(self.plan(discs, answers={("8091", "")}), [])

    def test_one_box_set_holding_them_all_leaves_nothing_to_bring_together(self):
        discs = [disc("a", "348"), disc("b", "679")]
        box = container("box", "box_set", movies=["a", "b"])
        self.assertEqual(self.plan(discs, [box]), [])

    def test_a_collection_is_found_by_identifier_and_gets_the_missing_film(self):
        discs = [disc("a", "348"), disc("b", "679")]
        collection = container(
            "col", "collection", title="Xenomorphs", items=[("movie", "a")], identifiers={"collection_id": "8091"}
        )
        [suggestion] = self.plan(discs, [collection])
        self.assertEqual(suggestion["kind"], "add")
        self.assertEqual(suggestion["collectionId"], "col")
        self.assertEqual([entry["filmId"] for entry in suggestion["films"]], ["679"])

    def test_a_single_film_is_enough_for_an_existing_collection(self):
        collection = container("col", "collection", title="Alien")
        [suggestion] = self.plan([disc("a", "348")], [collection])
        self.assertEqual(suggestion["kind"], "add")

    def test_the_name_match_drops_the_word_collection(self):
        for title in ("Alien", "The Alien Collection", "Alien (Collectie)", "alien - Saga"):
            with self.subTest(title=title):
                collection = container("col", "collection", title=title)
                [suggestion] = self.plan([disc("a", "348")], [collection])
                self.assertEqual(suggestion["collectionId"], "col")

    def test_holding_a_film_of_the_series_does_not_make_it_the_series_collection(self):
        favourites = container("col", "collection", title="Favourites", items=[("movie", "a")])
        self.assertEqual(self.plan([disc("a", "348")], [favourites]), [])

    def test_a_collection_of_another_series_is_not_matched_by_name(self):
        other = container("col", "collection", title="Alien", identifiers={"collection_id": "1"})
        self.assertEqual(self.plan([disc("a", "348")], [other]), [])

    def test_a_film_is_in_the_collection_through_any_disc_and_any_depth(self):
        discs = [disc("a", "348"), disc("a4k", "348", fmt="4K UHD"), disc("b", "679")]
        containers = [
            container("col", "collection", title="Alien", items=[("collection", "inner")]),
            container("inner", "collection", items=[("box_set", "box"), ("collection", "col")]),
            container("box", "box_set", movies=["a", "b"]),
        ]
        self.assertEqual(self.plan(discs, containers), [])

    def test_a_dismissed_film_stays_dismissed_while_a_new_one_is_suggested(self):
        discs = [disc("a", "348"), disc("b", "679")]
        collection = container("col", "collection", title="Alien")
        [suggestion] = self.plan(discs, [collection], answers={("8091", "348")})
        self.assertEqual([entry["filmId"] for entry in suggestion["films"]], ["679"])

    def test_an_edition_vault_stands_for_its_discs(self):
        discs = [disc("a", "348"), disc("a4k", "348", fmt="4K UHD"), disc("b", "679")]
        vault = container("vault", "vault", movies=["a", "a4k"])
        [suggestion] = self.plan(discs, [vault])
        self.assertEqual(suggestion["units"], [("vault", "vault"), ("movie", "b")])

    def test_a_vault_of_different_films_is_not_dragged_in(self):
        discs = [disc("a", "348"), disc("b", "679"), disc("x", "11")]
        vault = container("vault", "vault", movies=["a", "x"])
        [suggestion] = self.plan(discs, [vault])
        self.assertEqual(suggestion["units"], [("movie", "a"), ("movie", "b")])

    def test_a_box_set_comes_along_only_when_all_of_it_is_the_series(self):
        discs = [disc("a", "348"), disc("b", "679"), disc("c", "8077"), disc("x", "11")]
        whole = container("trilogy", "box_set", movies=["a", "b"])
        mixed = container("mixed", "box_set", movies=["c", "x"])
        [suggestion] = self.plan(discs, [whole, mixed])
        self.assertEqual(sorted(suggestion["units"]), [("box_set", "trilogy"), ("movie", "c")])


def tmdb_film(film_id, released):
    return {"filmId": film_id, "title": f"Film {film_id}", "releaseDate": released, "posterUrl": ""}


ALIEN_FILMS = [
    tmdb_film("348", "1979-05-25"),
    tmdb_film("679", "1986-07-18"),
    tmdb_film("8077", "1992-05-22"),
    tmdb_film("999", "2099-01-01"),
    tmdb_film("1000", ""),
]


class MissingFilmTests(unittest.TestCase):
    def test_only_released_films_are_missing(self):
        progress = rules.series_progress(ALIEN_FILMS, {"348", "1"}, "2026-12-22")
        self.assertEqual((progress["ownedCount"], progress["totalCount"]), (1, 3))
        self.assertEqual([film["filmId"] for film in progress["missing"]], ["679", "8077"])

    def test_an_owned_film_counts_whatever_its_date(self):
        progress = rules.series_progress(ALIEN_FILMS, {"348", "679", "8077", "1000"}, "2026-12-22")
        self.assertEqual((progress["ownedCount"], progress["totalCount"], progress["missing"]), (4, 4, []))

    def test_a_missing_film_follows_the_item_with_the_film_before_it(self):
        items = [("box", {"679", "8077"}), ("disc", {"348"})]
        self.assertEqual(rules.anchor_missing_films(ALIEN_FILMS, {"999"}, items), {"999": "box"})
        self.assertEqual(
            rules.anchor_missing_films(ALIEN_FILMS, {"348", "8077"}, [("disc", {"679"})]),
            {"348": "", "8077": "disc"},
        )

    def test_a_box_set_film_without_a_tmdb_id_is_recognised_by_its_title(self):
        def found(title, year="", original=""):
            movie = {"id": "m", "title": title, "original_title": original, "year": year}
            return rules.match_untagged_films(ALIEN_FILMS, [movie]).get("m")

        [alien, aliens] = ALIEN_FILMS[:2]
        self.assertEqual(found(aliens["title"]), aliens["filmId"])
        self.assertEqual(found("Alien, de film", original=alien["title"]), alien["filmId"])
        # The year of a later disc says nothing; an earlier one is another film.
        self.assertEqual(found(alien["title"], "2010"), alien["filmId"])
        self.assertIsNone(found(alien["title"], "1950"))
        self.assertIsNone(found("Something else"))

    def test_a_series_is_shown_film_by_film_in_its_own_order(self):
        library = [
            disc("boxed-dvd", "679", fmt="DVD"),
            disc("boxed-uhd", "679", fmt="4K UHD"),
            disc("loose", "679"),
            disc("elsewhere", "8077"),
        ]
        extra = disc("extra", "11")
        inside = [extra, *library[:3]]
        arranged, others = rules.arrange_series(
            ALIEN_FILMS, {"348"}, inside, library, films([*library, extra]), {"boxed-dvd": "box", "boxed-uhd": "box"}
        )
        self.assertEqual(
            [(entry["film"]["filmId"], [movie["id"] for movie in entry["copies"]]) for entry in arranged],
            [("348", []), ("679", ["boxed-uhd", "loose"]), ("8077", ["elsewhere"])],
        )
        self.assertEqual(others, [extra])

    def test_the_series_of_a_collection(self):
        discs = [disc("a", "348")]
        marked = container("c", "collection", title="Mine", identifiers={"collection_id": "8091"})
        named = container("n", "collection", title="Alien", items=[("movie", "a")])
        other = container("f", "collection", title="Favourites", items=[("movie", "a")])

        def found(collection, *containers):
            return rules.series_of_collection(collection, list(containers), films(discs), series("348"))

        self.assertEqual(found(marked, marked), ALIEN)
        self.assertEqual(found(named, named), ALIEN)
        self.assertIsNone(found(other, other))
        # The marked one is the series' Collection, so the namesake is not.
        self.assertIsNone(found(named, named, marked))


class EditionGroupTests(unittest.TestCase):
    def plan(self, discs, containers=(), **kwargs):
        return rules.plan_edition_groups(discs, list(containers), films(discs), **kwargs)

    def test_two_discs_of_one_film_become_a_vault_4k_first(self):
        discs = [
            disc("dvd", "348", fmt="DVD", title="Alien", added="2026-01-01"),
            disc("uhd", "348", fmt="4K UHD", title="Alien 4K", added="2026-02-01"),
        ]
        [group] = self.plan(discs)
        self.assertEqual(group["action"], "create")
        self.assertEqual(group["title"], "Alien")
        self.assertEqual([item["movieId"] for item in group["discs"]], ["uhd", "dvd"])

    def test_one_disc_is_not_a_group(self):
        self.assertEqual(self.plan([disc("a", "348")]), [])

    def test_two_cuts_with_their_own_tmdb_id_are_two_films(self):
        self.assertEqual(self.plan([disc("iii", "242"), disc("coda", "719534")]), [])

    def test_discs_in_a_box_set_or_vault_stay_where_they_are(self):
        discs = [disc("a", "348"), disc("b", "348"), disc("c", "348")]
        for container_type in ("box_set", "vault"):
            with self.subTest(container_type=container_type):
                mixed = container("other", container_type, movies=["a", "elsewhere"])
                [group] = self.plan(discs, [mixed])
                self.assertEqual({item["movieId"] for item in group["discs"]}, {"b", "c"})

    def test_a_collection_member_is_still_loose(self):
        collection = container("col", "collection", items=[("movie", "a")])
        [group] = self.plan([disc("a", "348"), disc("b", "348")], [collection])
        self.assertEqual(len(group["discs"]), 2)

    def test_a_loose_disc_joins_the_edition_vault(self):
        discs = [disc("a", "348"), disc("b", "348"), disc("c", "348", fmt="4K UHD")]
        vault = container("vault", "vault", title="Alien", movies=["a", "b"])
        [group] = self.plan(discs, [vault])
        self.assertEqual((group["action"], group["vaultId"]), ("add", "vault"))
        self.assertEqual([item["movieId"] for item in group["discs"]], ["c"])

    def test_a_vault_of_mixed_films_is_the_users_own_shelf(self):
        discs = [disc("a", "348"), disc("c", "348"), disc("x", "11")]
        shelf = container("shelf", "vault", movies=["a", "x"], identifiers={"edition_film": "348"})
        self.assertEqual(self.plan(discs, [shelf]), [])


class AutomaticGroupingTests(unittest.TestCase):
    discs = [disc("old1", "348"), disc("old2", "348"), disc("new", "679")]

    def plan(self, discs, containers=(), **kwargs):
        return rules.plan_edition_groups(discs, list(containers), films(discs), **kwargs)

    def test_existing_duplicates_are_left_alone(self):
        self.assertEqual(self.plan(self.discs, new_disc_ids={"new"}), [])

    def test_a_new_disc_groups_the_loose_discs_of_that_film(self):
        discs = self.discs + [disc("new4k", "348", fmt="4K UHD")]
        [group] = self.plan(discs, new_disc_ids={"new4k"})
        self.assertEqual({item["movieId"] for item in group["discs"]}, {"old1", "old2", "new4k"})

    def test_a_disc_taken_out_of_the_vault_is_not_put_back(self):
        discs = [disc("removed", "348"), disc("new", "348")]
        self.assertEqual(self.plan(discs, new_disc_ids={"new"}, placed={"removed"}), [])

    def test_the_preview_may_offer_a_disc_taken_out_before(self):
        discs = [disc("removed", "348"), disc("other", "348")]
        [group] = self.plan(discs, placed={"removed"})
        self.assertEqual(len(group["discs"]), 2)


class DiscFormatTests(unittest.TestCase):
    def test_a_digital_copy_is_not_a_disc(self):
        self.assertFalse(rules.is_disc_format("Digital", ""))
        self.assertTrue(rules.is_disc_format("", ""))
        self.assertTrue(rules.is_disc_format("DVD", "DVD"))

    def test_the_series_name_keeps_other_scripts(self):
        self.assertEqual(rules.series_title_key("Чужой (коллекция)"), rules.title_key("Чужой коллекция"))
        self.assertEqual(rules.series_title_key("Чужий колекція"), rules.title_key("Чужий"))


if __name__ == "__main__":
    unittest.main()
